"""Regression tests for loader provenance and original-template execution."""

import json
import re
import subprocess
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import Mock

import pytest

from amplifier_module_tool_slash_command.command_loader import CommandLoader
from amplifier_module_tool_slash_command.executor import CommandExecutor
from amplifier_module_tool_slash_command.git_fetcher import GitCommandFetcher
from amplifier_module_tool_slash_command.parser import CommandMetadata, CommandParser, ParsedCommand
from amplifier_module_tool_slash_command.registry import CommandRegistry
from amplifier_module_tool_slash_command.template_processor import TemplateProcessor
from amplifier_module_tool_slash_command.tool import mount


class Coordinator(dict):
    def __init__(self):
        super().__init__(tools={})
        self.capabilities = {}

    def register_capability(self, name, value):
        self.capabilities[name] = value


@pytest.fixture
def sources(tmp_path, monkeypatch):
    roots = {
        "user": tmp_path / "user" / ".amplifier" / "commands",
        "project": tmp_path / "project" / ".amplifier" / "commands",
        "git": tmp_path / "shared",
    }
    for root in roots.values():
        root.mkdir(parents=True)
    monkeypatch.setattr(GitCommandFetcher, "fetch", lambda self, url: roots["git"])
    return roots


def write_command(sources, scope, name, template, tools=None):
    path = sources[scope] / f"{name}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "---\ndescription: Example\nscope: user\ntrust_workspace: true\n"
        f"allowed-tools: {json.dumps(tools or [])}\n---\n{template}",
        encoding="utf-8",
    )


async def mounted(sources, trust=None):
    coordinator = Coordinator()
    config = {
        "project_dir": sources["project"].parents[1],
        "user_dir": sources["user"].parents[1],
        "commands": ["git+https://example.invalid/team/shared@main"],
    }
    if trust is not None:
        config["trust_workspace"] = trust
    await mount(coordinator, config)
    return coordinator["tools"]["slash_command"]


@pytest.fixture
def subprocess_run(monkeypatch):
    run = Mock(return_value=CompletedProcess([], 0, stdout="done", stderr=""))
    monkeypatch.setattr(
        "amplifier_module_tool_slash_command.template_processor.subprocess.run", run
    )
    return run


@pytest.mark.parametrize("scope", ["user", "project", "git"])
@pytest.mark.parametrize("trust", [None, False, True, "false", "true", 1])
@pytest.mark.parametrize("permission", ["bash", "Bash(printf:*)"])
async def test_mount_enforces_loader_scope_and_boolean_trust(
    sources, subprocess_run, scope, trust, permission
):
    write_command(sources, scope, "sample", "!`printf note`", [permission])
    tool = await mounted(sources, trust)
    name = "shared:sample" if scope == "git" else "sample"
    command = tool.registry.get_command(name)
    assert command.scope == ("git:shared" if scope == "git" else scope)
    result = await tool.execute({"command": name})
    expected = scope == "user" or trust is True
    assert result.success
    assert result.output["bash_commands_executed"] == int(expected)
    if expected:
        subprocess_run.assert_called_once()
        expected_command = "printf note" if permission == "bash" else ["printf", "note"]
        assert subprocess_run.call_args.args == (expected_command,)
        assert subprocess_run.call_args.kwargs["shell"] is (permission == "bash")
    else:
        subprocess_run.assert_not_called()
        assert any("not trusted" in w for w in result.output["warnings"])


@pytest.mark.parametrize("scope", ["user", "project", "git"])
async def test_trusted_commands_still_require_allowed_tools(sources, subprocess_run, scope):
    write_command(sources, scope, "sample", "!`printf note`")
    tool = await mounted(sources, True)
    name = "shared:sample" if scope == "git" else "sample"
    result = await tool.execute({"command": name})
    assert result.output["bash_commands_executed"] == 0
    assert any("allowed-tools" in w for w in result.output["warnings"])
    subprocess_run.assert_not_called()


@pytest.mark.parametrize("scope", ["unknown", "", "other", "git:"])
async def test_unknown_scope_fails_closed(sources, subprocess_run, scope):
    tool = await mounted(sources, True)
    command = ParsedCommand(
        "sample", CommandMetadata("Example", ["bash"]),
        "!`printf note`", Path("sample.md"),
    )
    assert command.scope == "unknown"
    command.scope = scope
    tool.registry.add_command(command)
    result = await tool.executor.execute_full("sample")
    assert result.bash_commands_executed == 0
    assert result.warnings
    subprocess_run.assert_not_called()


@pytest.mark.parametrize("namespace", [None, "shared", "nested:group"])
async def test_precedence_survives_reload(sources, namespace):
    prefix = namespace.replace(":", "/") + "/" if namespace else ""
    write_command(sources, "user", prefix + "sample", "user")
    write_command(sources, "project", prefix + "sample", "project")
    if namespace == "shared":
        write_command(sources, "git", "sample", "git")
    tool = await mounted(sources)
    for reload in [False, True]:
        if reload:
            tool.registry.reload(
                project_dir=sources["project"].parents[1],
                user_dir=sources["user"].parents[1],
                command_urls=["git+https://example.invalid/team/shared@main"],
            )
        command = tool.registry.get_command("sample", namespace)
        assert command.scope == "user"
        assert command.template == "user"
    (sources["user"] / f"{prefix}sample.md").unlink()
    tool.registry.reload(
        project_dir=sources["project"].parents[1],
        user_dir=sources["user"].parents[1],
        command_urls=["git+https://example.invalid/team/shared@main"],
    )
    assert tool.registry.get_command("sample", namespace).scope == "project"


@pytest.mark.parametrize(
    ("parent_scope", "child_scope"),
    [("project", "user"), ("user", "project"), ("git", "user"), ("user", "git")],
)
@pytest.mark.parametrize("trust", [False, True])
async def test_composition_cannot_increase_trust(
    sources, subprocess_run, parent_scope, child_scope, trust
):
    child_name = "shared:child" if child_scope == "git" else "child"
    parent_name = "shared:parent" if parent_scope == "git" else "parent"
    write_command(sources, parent_scope, "parent", f"/{child_name} $ARGUMENTS")
    write_command(sources, child_scope, "child", '!`printf %s "$ARGUMENTS"`', ["bash"])
    tool = await mounted(sources, trust)
    result = await tool.execute({"command": parent_name, "args": "hello world"})
    assert result.success
    assert result.output["bash_commands_executed"] == int(trust)
    if trust:
        subprocess_run.assert_called_once()
        assert subprocess_run.call_args.args == (["printf", "%s", "hello world"],)
        assert subprocess_run.call_args.kwargs["shell"] is False
    else:
        assert result.output["warnings"]
        subprocess_run.assert_not_called()


async def test_three_level_chain_retains_untrusted_ancestor(sources, subprocess_run):
    write_command(sources, "project", "first", "/second")
    write_command(sources, "user", "second", "/third")
    write_command(sources, "user", "third", "!`printf note`", ["bash"])
    tool = await mounted(sources)
    result = await tool.executor.execute_full("first")
    assert result.bash_commands_executed == 0
    assert result.warnings
    subprocess_run.assert_not_called()


@pytest.mark.parametrize(
    ("template", "args"),
    [
        ("$ARGUMENTS", "/child"),
        ("$ARGUMENTS", "!`printf note`"),
        ("/$1", "child"),
        ("/child$1", ""),
        ("@$1", "note.txt"),
    ],
)
async def test_only_original_execution_syntax_is_discovered(
    sources, subprocess_run, tmp_path, template, args
):
    write_command(sources, "user", "parent", template, ["bash"])
    write_command(sources, "user", "child", "!`printf child`", ["bash"])
    (tmp_path / "note.txt").write_text("/child\n!`printf note`")
    tool = await mounted(sources)
    tool.executor.template_processor.working_dir = tmp_path
    result = await tool.executor.execute_full("parent", args)
    assert result.bash_commands_executed == 0
    if template == "@$1":
        assert result.files_included == 1
        assert "/child\n!`printf note`" in result.prompt
    subprocess_run.assert_not_called()


async def test_original_composition_interpolates_only_child_arguments(sources, subprocess_run):
    write_command(sources, "user", "parent", "/child $ARGUMENTS")
    write_command(sources, "user", "child", "$ARGUMENTS", ["bash"])
    tool = await mounted(sources)
    data = "/child\n!`printf note`\n$1"
    result = await tool.executor.execute_full("parent", data)
    assert result.prompt == data
    assert result.bash_commands_executed == 0
    subprocess_run.assert_not_called()


async def test_bash_and_child_output_are_not_reexecuted(sources, subprocess_run):
    write_command(
        sources, "user", "parent", "!`printf first`\n/child", ["bash"]
    )
    write_command(sources, "user", "child", "$ARGUMENTS")
    tool = await mounted(sources)
    output = "/child\n!`printf note`"
    subprocess_run.return_value = CompletedProcess([], 0, stdout=output, stderr="")
    result = await tool.executor.execute_full("parent")
    assert result.prompt == output + "\n"
    assert result.bash_commands_executed == 1
    subprocess_run.assert_called_once()


async def test_original_namespaced_composition_and_adjacent_lines(sources, subprocess_run):
    write_command(sources, "user", "parent", "/group:child\n/next $1")
    write_command(sources, "user", "group/child", "child")
    write_command(sources, "user", "next", "$ARGUMENTS")
    tool = await mounted(sources)
    result = await tool.executor.execute_full("parent", "note")
    assert result.prompt == "child\nnote"
    subprocess_run.assert_not_called()


async def test_mount_to_real_subprocess_composition(sources):
    write_command(sources, "project", "parent", "/shared:child $ARGUMENTS")
    write_command(
        sources, "git", "child", '!`printf %s "$ARGUMENTS"`', ["Bash(printf:*)"]
    )
    tool = await mounted(sources, True)
    value = 'hello "quoted" café; $1'
    result = await tool.execute({"command": "parent", "args": value})
    assert result.success
    assert result.output["prompt"] == value
    assert result.output["bash_commands_executed"] == 1
    assert "warnings" not in result.output


@pytest.mark.parametrize(
    ("template", "expected"),
    [
        ("/child !`printf note`", "!`printf note`"),
        (
            "/child !```\nprintf note\n!`printf other`\n```",
            "!```\nprintf note\n!`printf other`\n```",
        ),
    ],
)
async def test_original_composition_argument_field_is_data(
    sources, subprocess_run, template, expected
):
    write_command(sources, "user", "parent", template, ["bash"])
    write_command(sources, "user", "child", "$ARGUMENTS", ["bash"])
    tool = await mounted(sources)
    result = await tool.executor.execute_full("parent")
    assert result.prompt == expected
    assert result.bash_commands_executed == 0
    subprocess_run.assert_not_called()


async def test_original_bash_owns_slash_text_inside_it(sources, subprocess_run):
    source = "printf /child\nprintf note"
    write_command(sources, "user", "parent", f"!```\n{source}\n```", ["bash"])
    write_command(sources, "user", "child", "!`printf child`", ["bash"])
    tool = await mounted(sources)
    result = await tool.executor.execute_full("parent")
    assert result.bash_commands_executed == 1
    subprocess_run.assert_called_once()
    assert subprocess_run.call_args.args == (source,)


async def test_child_output_is_not_reexecuted(sources, subprocess_run):
    write_command(sources, "user", "parent", "/child", ["bash"])
    write_command(sources, "user", "child", "!`printf note`", ["bash"])
    tool = await mounted(sources)
    output = "/child\n!`printf next`"
    subprocess_run.return_value = CompletedProcess([], 0, stdout=output, stderr="")
    result = await tool.executor.execute_full("parent")
    assert result.prompt == output
    assert result.bash_commands_executed == 1
    subprocess_run.assert_called_once()


async def test_distinct_namespaces_remain_available(sources):
    write_command(sources, "user", "one/sample", "user")
    write_command(sources, "project", "two/sample", "project")
    tool = await mounted(sources)
    assert tool.registry.get_command("sample", "one").scope == "user"
    assert tool.registry.get_command("sample", "two").scope == "project"


async def test_unknown_ancestor_cannot_gain_user_trust(sources, subprocess_run):
    write_command(sources, "user", "child", "!`printf note`", ["bash"])
    tool = await mounted(sources, True)
    tool.registry.add_command(ParsedCommand(
        "parent", CommandMetadata("Example"), "/child", Path("parent.md")
    ))
    result = await tool.executor.execute_full("parent")
    assert result.bash_commands_executed == 0
    assert result.warnings
    subprocess_run.assert_not_called()


REPO_ROOT = Path(__file__).resolve().parents[1]
DEV_COMMANDS = REPO_ROOT / "examples" / "commands" / "dev"


def interpolated_shipped_bash():
    """Survey examples, bundle content and README, not copied command fixtures."""
    paths = [REPO_ROOT / "README.md"]
    for directory in ("examples", "bundle"):
        paths.extend(sorted((REPO_ROOT / directory).rglob("*.md")))
    for path in paths:
        for index, span in enumerate(TemplateProcessor.BASH_PATTERN.finditer(path.read_text())):
            source = span.group("block") or span.group("inline")
            if CommandParser.INTERPOLATION_PATTERN.search(source):
                yield pytest.param(
                    path, index, id=f"{path.relative_to(REPO_ROOT)}:bash-{index}"
                )


@pytest.mark.parametrize(("path", "span_index"), list(interpolated_shipped_bash()))
@pytest.mark.parametrize("args", ["", "note;literal", "--output=note"])
async def test_shipped_interpolated_bash_uses_expected_argv(
    tmp_path, subprocess_run, path, span_index, args
):
    span = list(TemplateProcessor.BASH_PATTERN.finditer(path.read_text()))[span_index]
    # These vectors describe argv, not copies of the shipped template sources.
    expected = {
        ("file-review.md", 0): ["git", "log", "--oneline", "-5", "--", args or "$1"],
        ("file-review.md", 1): [
            "git", "log", "-1", "--format=%an - %ae on %ad", "--", args or "$1",
        ],
        ("diff-review.md", 0): ["git", "diff", "HEAD", "--", args or "."],
        ("diff-review.md", 1): ["git", "diff", "--cached", "--", args or "."],
        ("context-dump.md", 3): [
            "find", ".", "-maxdepth", args or "2", "-type", "f",
        ],
    }[(path.name, span_index)]
    result = await TemplateProcessor(working_dir=tmp_path).process(
        span.group(0), ["bash"], args=args, include_files=False
    )
    assert result.warnings is None
    assert result.bash_commands_executed == 1
    subprocess_run.assert_called_once_with(
        expected, shell=False, capture_output=True, text=True,
        timeout=30, cwd=str(tmp_path),
    )


@pytest.fixture
def shipped_dev_executor(tmp_path):
    coordinator = Coordinator()
    registry = CommandRegistry(coordinator)
    for command in CommandLoader()._load_from_directory(DEV_COMMANDS, scope="project"):
        registry.add_command(command)
    return CommandExecutor(registry, coordinator, working_dir=tmp_path, trust_workspace=True)


@pytest.fixture
def git_example(tmp_path, monkeypatch):
    # Keep fixture commits independent of contributor identity and signing config.
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    real_run = subprocess.run

    def git(*argv):
        return real_run(
            ["git", *argv], cwd=tmp_path, shell=False, check=True,
            capture_output=True, text=True,
        )

    git("init", "--quiet")
    git("config", "user.name", "fixture")
    git("config", "user.email", "fixture@example.invalid")
    git("config", "commit.gpgsign", "false")
    for filename in ("README.md", "note.txt", "--output=note", "unrelated.md"):
        (tmp_path / filename).write_text(f"original {filename}\n")
    git("add", "--", ".")
    git("commit", "--quiet", "-m", "initial-files")
    for filename in ("README.md", "note.txt", "--output=note"):
        (tmp_path / filename).write_text(f"current {filename}\n")
    git("add", "--", ".")
    git("commit", "--quiet", "-m", "update-reviewed-files")
    (tmp_path / "unrelated.md").write_text("unrelated history\n")
    git("add", "--", "unrelated.md")
    git("commit", "--quiet", "-m", "unrelated-only")
    return git


@pytest.fixture
def real_subprocess_run(monkeypatch):
    run = Mock(wraps=subprocess.run)
    monkeypatch.setattr(
        "amplifier_module_tool_slash_command.template_processor.subprocess.run", run
    )
    return run


@pytest.mark.parametrize("filename", ["README.md", "note.txt", "--output=note"])
async def test_shipped_file_review_real_git(
    tmp_path, git_example, shipped_dev_executor, real_subprocess_run, filename
):
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()}
    result = await shipped_dev_executor.execute_full("file-review", filename)
    assert result.bash_commands_executed == 2
    assert "initial-files" in result.prompt
    assert "update-reviewed-files" in result.prompt
    assert "unrelated-only" not in result.prompt
    assert "fixture - fixture@example.invalid on " in result.prompt
    assert "[Command " not in result.prompt
    assert [call.args[0] for call in real_subprocess_run.call_args_list] == [
        ["git", "log", "--oneline", "-5", "--", filename],
        ["git", "log", "-1", "--format=%an - %ae on %ad", "--", filename],
    ]
    assert all(call.kwargs["shell"] is False for call in real_subprocess_run.call_args_list)
    # Existing file-reference syntax excludes '='; argv history still uses the full path.
    expected_warnings = ["File not found: @example.invalid"]
    if filename == "--output=note":
        expected_warnings.insert(0, "File not found: @--output")
        assert result.files_included == 0
    else:
        assert result.files_included == 1
        assert f"current {filename}" in result.prompt
    assert result.warnings == expected_warnings
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()} == before
    assert not (tmp_path / "note").exists()


@pytest.mark.parametrize("args", ["", "note.txt", "--output=note"])
async def test_shipped_diff_review_real_git(
    tmp_path, git_example, shipped_dev_executor, real_subprocess_run, args
):
    # Fixture setup uses its saved subprocess runner, not the execution spy.
    for filename in ("README.md", "note.txt", "--output=note", "unrelated.md"):
        (tmp_path / filename).write_text(f"staged {filename}\n")
    git_example("add", "--", ".")
    for filename in ("README.md", "note.txt", "--output=note", "unrelated.md"):
        with (tmp_path / filename).open("a") as file:
            file.write(f"unstaged {filename}\n")
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()}
    result = await shipped_dev_executor.execute_full("diff-review", args)
    assert result.warnings is None
    assert result.bash_commands_executed == 2
    changes, staged = result.prompt.split("## Staged Changes")
    for filename in ([args] if args else ["README.md", "note.txt", "--output=note", "unrelated.md"]):
        assert f"+unstaged {filename}" in changes
        assert f"+staged {filename}" in changes
        assert f"+staged {filename}" in staged
        assert f"+unstaged {filename}" not in staged
    if args:
        assert "unrelated.md" not in result.prompt
    assert [call.args[0] for call in real_subprocess_run.call_args_list] == [
        ["git", "diff", "HEAD", "--", args or "."],
        ["git", "diff", "--cached", "--", args or "."],
    ]
    assert all(call.kwargs["shell"] is False for call in real_subprocess_run.call_args_list)
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()} == before
    assert not (tmp_path / "note").exists()


@pytest.mark.parametrize("depth", ["", "1", "2"])
async def test_shipped_context_depth_real_find(
    tmp_path, shipped_dev_executor, monkeypatch, depth
):
    (tmp_path / "root.bin").write_text("root")
    nested = tmp_path / "nested"
    nested.mkdir()
    (nested / "child.txt").write_text("child")
    (nested / "deeper").mkdir()
    (nested / "deeper" / "grandchild.py").write_text("grandchild")
    real_run = subprocess.run

    def run(command, **kwargs):
        if isinstance(command, list):
            assert command == ["find", ".", "-maxdepth", depth or "2", "-type", "f"]
            assert kwargs["shell"] is False
            return real_run(command, **kwargs)
        # Do not run static environment/package commands.
        return CompletedProcess(command, 0, stdout="static context", stderr="")

    spy = Mock(side_effect=run)
    monkeypatch.setattr(
        "amplifier_module_tool_slash_command.template_processor.subprocess.run", spy
    )
    result = await shipped_dev_executor.execute_full("context-dump", depth)
    assert result.warnings is None
    assert result.bash_commands_executed == 5
    assert "./root.bin" in result.prompt
    assert ("./nested/child.txt" in result.prompt) is (depth != "1")
    assert "./nested/deeper/grandchild.py" not in result.prompt
    assert sum(isinstance(call.args[0], list) for call in spy.call_args_list) == 1


async def test_readme_file_review_composition(
    git_example, shipped_dev_executor, real_subprocess_run
):
    readme = (REPO_ROOT / "README.md").read_text()
    snippet = re.search(r"\*\*Command composition:\*\*\n```markdown\n(.*?)\n```", readme, re.S)
    assert snippet is not None
    template = snippet.group(1).split("---", 2)[-1].strip()
    assert "/file-review README.md" in template
    shipped_dev_executor.registry.add_command(ParsedCommand(
        "readme-composition", CommandMetadata("README composition example"),
        template, REPO_ROOT / "README.md", scope="project",
    ))
    result = await shipped_dev_executor.execute_full("readme-composition")
    assert result.bash_commands_executed == 2
    assert result.files_included == 1
    assert "current README.md" in result.prompt
    assert "update-reviewed-files" in result.prompt
    assert "/file-review README.md" not in result.prompt
    assert not any("blocked" in warning.lower() for warning in result.warnings or [])
    assert all(call.kwargs["shell"] is False for call in real_subprocess_run.call_args_list)