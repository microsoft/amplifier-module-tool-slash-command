"""Tests for template processor (bash execution, file references)."""

import asyncio
import tempfile
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import Mock

import pytest

from amplifier_module_tool_slash_command.template_processor import ProcessedTemplate, TemplateProcessor


class TestBashExecution:
    """Tests for bash command execution."""

    @pytest.fixture
    def processor(self, tmp_path: Path) -> TemplateProcessor:
        """Create processor with temp working directory."""
        return TemplateProcessor(working_dir=tmp_path, timeout=5)

    @pytest.mark.asyncio
    async def test_inline_bash_with_permission(self, processor: TemplateProcessor):
        """Inline bash executes when allowed."""
        template = "Current date: !`date +%Y`"
        result = await processor.process(template, allowed_tools=["bash"])

        assert result.bash_commands_executed == 1
        assert "202" in result.content  # Year starts with 202x
        assert "!`" not in result.content

    @pytest.mark.asyncio
    async def test_inline_bash_without_permission(self, processor: TemplateProcessor):
        """Inline bash not executed without permission."""
        template = "Current date: !`date +%Y`"
        result = await processor.process(template, allowed_tools=None)

        assert result.bash_commands_executed == 0
        assert "!`date" in result.content  # Left unchanged
        assert result.warnings is not None
        assert any("bash" in w.lower() for w in result.warnings)

    @pytest.mark.asyncio
    async def test_multiple_inline_bash(self, processor: TemplateProcessor):
        """Multiple inline bash commands execute."""
        template = "User: !`whoami` Home: !`echo $HOME`"
        result = await processor.process(template, allowed_tools=["bash"])

        assert result.bash_commands_executed == 2
        assert "!`" not in result.content

    @pytest.mark.asyncio
    async def test_bash_block(self, processor: TemplateProcessor):
        """Bash block executes."""
        template = """Before
!```
echo "hello"
echo "world"
```
After"""
        result = await processor.process(template, allowed_tools=["bash"])

        assert result.bash_commands_executed == 1
        assert "hello" in result.content
        assert "world" in result.content
        assert "!```" not in result.content

    @pytest.mark.asyncio
    async def test_bash_command_failure(self, processor: TemplateProcessor):
        """Failed bash command includes error info."""
        template = "Result: !`exit 1`"
        result = await processor.process(template, allowed_tools=["bash"])

        assert result.bash_commands_executed == 1
        assert "exit" in result.content.lower() or "code" in result.content.lower()

    @pytest.mark.asyncio
    async def test_bash_timeout(self, tmp_path: Path):
        """Bash command timeout is handled."""
        processor = TemplateProcessor(working_dir=tmp_path, timeout=1)
        template = "Result: !`sleep 10`"
        result = await processor.process(template, allowed_tools=["bash"])

        assert result.bash_commands_executed == 1
        assert "timed out" in result.content.lower()


class TestFileReferences:
    """Tests for @file references."""

    @pytest.fixture
    def processor(self, tmp_path: Path) -> TemplateProcessor:
        """Create processor with temp working directory."""
        return TemplateProcessor(working_dir=tmp_path)

    @pytest.mark.asyncio
    async def test_file_reference(self, processor: TemplateProcessor, tmp_path: Path):
        """File reference includes content."""
        # Create test file
        test_file = tmp_path / "test.py"
        test_file.write_text("def hello():\n    print('hi')")

        template = "Review this:\n@test.py"
        result = await processor.process(template)

        assert result.files_included == 1
        assert "def hello" in result.content
        assert "```" in result.content  # Wrapped in code block

    @pytest.mark.asyncio
    async def test_multiple_file_references(
        self, processor: TemplateProcessor, tmp_path: Path
    ):
        """Multiple file references work."""
        (tmp_path / "a.py").write_text("# file a")
        (tmp_path / "b.py").write_text("# file b")

        template = "Files:\n@a.py\n@b.py"
        result = await processor.process(template)

        assert result.files_included == 2
        assert "file a" in result.content
        assert "file b" in result.content

    @pytest.mark.asyncio
    async def test_missing_file_reference(
        self, processor: TemplateProcessor, tmp_path: Path
    ):
        """Missing file reference produces warning."""
        template = "Review:\n@nonexistent.py"
        result = await processor.process(template)

        assert result.files_included == 0
        assert result.warnings is not None
        assert any("not found" in w.lower() for w in result.warnings)
        assert "@nonexistent.py" in result.content  # Left unchanged

    @pytest.mark.asyncio
    async def test_nested_file_reference(
        self, processor: TemplateProcessor, tmp_path: Path
    ):
        """Nested directory file references work."""
        subdir = tmp_path / "src"
        subdir.mkdir()
        (subdir / "main.py").write_text("# main code")

        template = "Review:\n@src/main.py"
        result = await processor.process(template)

        assert result.files_included == 1
        assert "main code" in result.content


class TestCombinedProcessing:
    """Tests for combined bash + file processing."""

    @pytest.mark.asyncio
    async def test_bash_and_files_together(self, tmp_path: Path):
        """Both bash and file refs process together."""
        processor = TemplateProcessor(working_dir=tmp_path)

        (tmp_path / "config.txt").write_text("setting=value")

        template = """Config: @config.txt

Status: !`echo "OK"`"""

        result = await processor.process(template, allowed_tools=["bash"])

        assert result.bash_commands_executed == 1
        assert result.files_included == 1
        assert "setting=value" in result.content
        assert "OK" in result.content

    @pytest.mark.asyncio
    async def test_no_processing_when_disabled(self, tmp_path: Path):
        """Processing can be disabled."""
        processor = TemplateProcessor(working_dir=tmp_path)

        template = "Test: !`echo hi` @file.txt"
        result = await processor.process(
            template, allowed_tools=["bash"], include_files=False
        )

        # Bash should process
        assert result.bash_commands_executed == 1
        # File refs left alone
        assert "@file.txt" in result.content


class TestProcessedTemplateResult:
    """Tests for ProcessedTemplate dataclass."""

    def test_default_values(self):
        """Default values are sensible."""
        result = ProcessedTemplate(content="test")
        assert result.content == "test"
        assert result.bash_commands_executed == 0
        assert result.files_included == 0
        assert result.warnings is None

    def test_with_values(self):
        """All values can be set."""
        result = ProcessedTemplate(
            content="processed",
            bash_commands_executed=3,
            files_included=2,
            warnings=["warning1"],
        )
        assert result.bash_commands_executed == 3
        assert result.files_included == 2
        assert len(result.warnings) == 1


@pytest.fixture
def subprocess_run(monkeypatch):
    run = Mock(return_value=CompletedProcess([], 0, stdout="done", stderr=""))
    monkeypatch.setattr(
        "amplifier_module_tool_slash_command.template_processor.subprocess.run", run
    )
    return run


@pytest.mark.parametrize("permission", ["bash", "Bash(printf:*)"])
@pytest.mark.parametrize(
    ("source", "args", "expected"),
    [
        ("printf %s $ARGUMENTS", "hello world", ["printf", "%s", "hello world"]),
        ("printf %s '$ARGUMENTS'", "one ' two", ["printf", "%s", "one ' two"]),
        ('printf %s "$ARGUMENTS"', 'one " two', ["printf", "%s", 'one " two']),
        ("printf %s $ARGUMENTS", "", ["printf", "%s", ""]),
        ("printf %s $1", "café 京都", ["printf", "%s", "café"]),
        ("printf %s $10", "a b c d e f g h i 京都", ["printf", "%s", "京都"]),
        ('printf %s {{$1 or "hello world"}}', "", ["printf", "%s", "hello world"]),
        ('printf %s \'{{$1 or ""}}\'', "", ["printf", "%s", ""]),
        ('printf %s "pre-$1/$2-post"', "one two", ["printf", "%s", "pre-one/two-post"]),
        ("printf %s $ARGUMENTS", "$1 $ARGUMENTS", ["printf", "%s", "$1 $ARGUMENTS"]),
        ("printf %s $1", '"two words"', ["printf", "%s", '"two']),
        ("printf %s $ARGUMENTS", "a; | $(printf note)\n'\"`", [
            "printf", "%s", "a; | $(printf note)\n'\"`",
        ]),
        ("printf %s $2", "", ["printf", "%s", "$2"]),
        ('printf %s {{$1 or "$ARGUMENTS"}}', "", ["printf", "%s", "$ARGUMENTS"]),
        ("printf %s SLASH'ARG0END' $1", "note", [
            "printf", "%s", "SLASHARG0END", "note",
        ]),
    ],
)
async def test_bash_interpolation_uses_exact_argv(
    tmp_path, subprocess_run, permission, source, args, expected
):
    processor = TemplateProcessor(working_dir=tmp_path)
    result = await processor.process(f"!`{source}`", [permission], args=args)
    assert result.bash_commands_executed == 1
    assert result.warnings is None
    subprocess_run.assert_called_once_with(
        expected, shell=False, capture_output=True, text=True,
        timeout=30, cwd=str(tmp_path),
    )


@pytest.mark.parametrize("permission", ["bash", "Bash(printf:*)"])
@pytest.mark.parametrize(
    "source",
    [
        "$1 note", "pre$1 note", '"$ARGUMENTS" note',
        '{{$1 or "printf"}} note', "printf $1; printf note",
        "printf $1 && printf note", "printf $1 | printf note",
        "printf $1 > note", "printf $1\nprintf note", "printf $1 $HOME",
        "printf $1 $(printf note)", "printf $1 `printf note`",
        "printf $1 *", "printf $1 ~", "printf $1 ${VALUE}",
        "printf $1 # note", "printf $1\\\n", "printf '$1",
        "VALUE=one printf $1", "if printf $1", "printf $1 {a,b}",
    ],
)
async def test_interpolated_unsupported_source_never_executes(
    tmp_path, subprocess_run, permission, source
):
    result = await TemplateProcessor(working_dir=tmp_path).process(
        f"!```\n{source}\n```", [permission], args="note"
    )
    assert result.bash_commands_executed == 0
    assert result.warnings
    assert "[Command blocked:" in result.content
    subprocess_run.assert_not_called()


@pytest.mark.parametrize(
    ("source", "allowed"),
    [
        ("printf note", True), ('printf "hello world"', True),
        ("printf-other note", False), ("printf note; printf other", False),
        ("printf note\nprintf other", False), ("printf $HOME", False),
        ("printf $(printf note)", False), ("printf note | printf other", False),
        ("printf note > other", False), ("printf note\n", False),
    ],
)
async def test_patterned_static_bash_is_argv_only(
    tmp_path, subprocess_run, source, allowed
):
    result = await TemplateProcessor(working_dir=tmp_path).process(
        f"!```\n{source}\n```", ["Bash(printf:*)"]
    )
    assert result.bash_commands_executed == int(allowed)
    if allowed:
        assert subprocess_run.call_args.kwargs["shell"] is False
        assert subprocess_run.call_args.args[0] in (
            ["printf", "note"], ["printf", "hello world"],
        )
    else:
        assert result.warnings
        subprocess_run.assert_not_called()


async def test_original_bash_offsets_and_output_are_not_rescanned(tmp_path, subprocess_run):
    processor = TemplateProcessor(working_dir=tmp_path)
    later = "!`printf note`"
    subprocess_run.side_effect = [
        CompletedProcess([], 0, stdout=later, stderr=""),
        CompletedProcess([], 0, stdout=later, stderr=""),
        CompletedProcess([], 0, stdout="last", stderr=""),
    ]
    result = await processor.process(
        f"!```\nprintf first\n``` / {later} / {later}", ["bash"]
    )
    assert result.content == f"{later} / {later} / last"
    assert result.bash_commands_executed == 3
    assert [call.args[0] for call in subprocess_run.call_args_list] == [
        "printf first", "printf note", "printf note",
    ]
    assert all(call.kwargs["shell"] is True for call in subprocess_run.call_args_list)


async def test_arguments_do_not_supply_bash_spans(tmp_path, subprocess_run):
    result = await TemplateProcessor(working_dir=tmp_path).process(
        "$ARGUMENTS", ["bash"], args="!`printf note`"
    )
    assert result.content == "!`printf note`"
    assert result.bash_commands_executed == 0
    subprocess_run.assert_not_called()


async def test_unrestricted_static_multiline_retains_shell(tmp_path, subprocess_run):
    source = "printf first\nprintf second"
    result = await TemplateProcessor(working_dir=tmp_path).process(
        f"!```\n{source}\n```", ["bash"]
    )
    assert result.bash_commands_executed == 1
    assert subprocess_run.call_args.args == (source,)
    assert subprocess_run.call_args.kwargs["shell"] is True


async def test_interpolation_real_argv_roundtrip(tmp_path):
    value = 'hello "quoted" café; $1'
    result = await TemplateProcessor(working_dir=tmp_path).process(
        '!`printf %s "$ARGUMENTS"`', ["Bash(printf:*)"], args=value
    )
    assert result.content == value
    assert result.bash_commands_executed == 1
    assert result.warnings is None
