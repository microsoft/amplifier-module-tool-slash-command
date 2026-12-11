"""Regression tests for loader provenance and original-template execution."""

import json
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import Mock

import pytest

from amplifier_module_tool_slash_command.git_fetcher import GitCommandFetcher
from amplifier_module_tool_slash_command.parser import CommandMetadata, ParsedCommand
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