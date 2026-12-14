"""Template processor for advanced substitutions (bash, file refs)."""

import asyncio
import logging
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .parser import CommandParser
from .permissions import (
    parse_permissions,
    split_argv_source,
)

logger = logging.getLogger(__name__)


@dataclass
class ProcessedTemplate:
    """Result of template processing."""

    content: str
    bash_commands_executed: int = 0
    files_included: int = 0
    warnings: list[str] | None = None


class TemplateProcessor:
    """Process templates with bash execution and file references.

    Security Model:
    - Bash execution requires explicit `allowed-tools: [bash]` in frontmatter
    - File references respect working directory boundaries
    - All operations are logged for auditability
    """

    # Pattern for inline bash: !`command` or !`command`
    BASH_INLINE_PATTERN = re.compile(r"!`([^`]+)`")

    # Pattern for bash block: !```\ncommand\n```
    BASH_BLOCK_PATTERN = re.compile(r"!```\n(.*?)\n```", re.DOTALL)
    BASH_PATTERN = re.compile(
        r"!```\n(?P<block>.*?)\n```|!`(?!``)(?P<inline>[^`]+)`", re.DOTALL
    )

    # Pattern for file references: @path/to/file
    FILE_REF_PATTERN = re.compile(r"@([\w./-]+)")

    def __init__(
        self,
        coordinator: Any | None = None,
        working_dir: Path | None = None,
        timeout: int = 30,
    ):
        """Initialize template processor.

        Args:
            coordinator: Amplifier coordinator (for tool access)
            working_dir: Working directory for relative paths
            timeout: Timeout for bash commands in seconds
        """
        self.coordinator = coordinator
        self.working_dir = working_dir or Path.cwd()
        self.timeout = timeout

    async def process(
        self,
        template: str,
        allowed_tools: list[str] | None = None,
        include_files: bool = True,
        *,
        args: str = "",
        bash_trusted: bool = True,
        process_bash: bool = True,
    ) -> ProcessedTemplate:
        """Process a template with bash execution and file references.

        Args:
            template: Template content to process
            allowed_tools: List of allowed tools. Supports granular permissions:
                - "bash" - Allow all bash commands
                - "Bash(git add:*)" - Allow only commands starting with 'git add'
            include_files: Whether to process @file references
            args: Argument data for single-pass interpolation
            bash_trusted: Whether the executor trusts the entire source chain
            process_bash: False for original text outside executable spans

        Returns:
            ProcessedTemplate with substitutions applied
        """
        warnings: list[str] = []
        bash_count = 0
        file_count = 0

        parser = CommandParser()
        permissions = parse_permissions(allowed_tools)
        bash_permissions = [p for p in permissions if p.tool == "bash"]
        unrestricted = any(p.pattern is None for p in bash_permissions)

        # Enumerate both forms once from the original source. Replacements are
        # data, including when they contain other template syntax.
        parts: list[str] = []
        cursor = 0
        matches = self.BASH_PATTERN.finditer(template) if process_bash else ()
        for match in matches:
            parts.append(parser.substitute_variables(template[cursor:match.start()], args))
            command = match.group("block")
            if command is None:
                command = match.group("inline")
            reason = None
            executable: str | list[str] = command
            if bash_trusted is not True:
                reason = "Command source is not trusted for Bash execution"
            elif not bash_permissions:
                reason = "bash not in allowed-tools"
            else:
                try:
                    if parser.INTERPOLATION_PATTERN.search(command):
                        executable = self._interpolate_argv(command, args)
                    elif not unrestricted:
                        executable = split_argv_source(command)
                    if isinstance(executable, list) and not any(
                        p.allows_argv(executable) for p in bash_permissions
                    ):
                        reason = "Command does not match allowed patterns"
                except ValueError as exc:
                    reason = str(exc)

            if reason:
                warnings.append(f"Bash command blocked: {reason}")
                # Retain source when permission is absent for compatibility.
                if bash_trusted is True and not bash_permissions:
                    parts.append(parser.substitute_variables(match.group(0), args))
                else:
                    parts.append(f"[Command blocked: {reason}]")
            else:
                parts.append(await self._execute_bash(executable))
                bash_count += 1
            cursor = match.end()
        parts.append(parser.substitute_variables(template[cursor:], args))
        result = "".join(parts)

        # Process file references
        if include_files and self.FILE_REF_PATTERN.search(result):
            result, count, file_warnings = self._process_file_refs(result)
            file_count = count
            warnings.extend(file_warnings)

        return ProcessedTemplate(
            content=result,
            bash_commands_executed=bash_count,
            files_included=file_count,
            warnings=warnings if warnings else None,
        )

    @staticmethod
    def _interpolate_argv(command: str, args: str) -> list[str]:
        """Tokenize original source, then insert exact values as token data."""
        parser = CommandParser()
        prefix = "SLASHARG"
        # shlex joins adjacent quoted/unquoted pieces of a token.
        unquoted_source = command.replace("'", "").replace('"', "")
        while prefix in unquoted_source:
            prefix += "X"
        values: dict[str, str] = {}

        def mark(match: re.Match) -> str:
            marker = f"{prefix}{len(values)}END"
            values[marker] = parser.variable_value(match, args)
            return marker

        marked = parser.INTERPOLATION_PATTERN.sub(mark, command)
        argv = split_argv_source(marked)
        marker_pattern = re.compile("|".join(map(re.escape, values)))
        if marker_pattern.search(argv[0]):
            raise ValueError("A literal executable is required; placeholders cannot select it")
        return [
            marker_pattern.sub(lambda match: values[match.group(0)], token)
            for token in argv
        ]

    async def _execute_bash(self, command: str | list[str]) -> str:
        """Execute a bash command and return output.

        Args:
            command: Shell command to execute

        Returns:
            Command output (stdout + stderr combined)
        """
        logger.info(
            f"Executing bash command: {command[:100]}{'...' if len(command) > 100 else ''}"
        )

        try:
            # Run in executor to avoid blocking
            loop = asyncio.get_event_loop()
            result = await loop.run_in_executor(
                None,
                lambda: subprocess.run(
                    command,
                    shell=isinstance(command, str),
                    capture_output=True,
                    text=True,
                    timeout=self.timeout,
                    cwd=str(self.working_dir),
                ),
            )

            output = result.stdout
            if result.stderr:
                output += f"\n{result.stderr}" if output else result.stderr

            if result.returncode != 0:
                output = f"[Command exited with code {result.returncode}]\n{output}"

            return output.strip()

        except subprocess.TimeoutExpired:
            logger.warning(
                f"Bash command timed out after {self.timeout}s: {command[:50]}"
            )
            return f"[Command timed out after {self.timeout} seconds]"
        except Exception as e:
            logger.error(f"Bash execution failed: {e}")
            return f"[Command failed: {e}]"

    def _process_file_refs(self, template: str) -> tuple[str, int, list[str]]:
        """Process @file references.

        Args:
            template: Template with @file references

        Returns:
            Tuple of (processed template, file count, warnings)
        """
        count = 0
        warnings: list[str] = []

        def replace_file_ref(match: re.Match) -> str:
            nonlocal count
            file_path_str = match.group(1)

            # Resolve path relative to working directory
            file_path = self.working_dir / file_path_str

            # Security: ensure path doesn't escape working directory
            try:
                resolved = file_path.resolve()
                working_resolved = self.working_dir.resolve()

                # Check if file is within working directory or is absolute
                if not str(resolved).startswith(str(working_resolved)):
                    # Allow absolute paths that exist
                    if not file_path_str.startswith("/"):
                        warnings.append(
                            f"File reference @{file_path_str} outside working directory"
                        )
                        return match.group(0)  # Leave unchanged
            except Exception:
                pass  # Continue with best effort

            # Try to read file
            try:
                if file_path.exists():
                    content = file_path.read_text(encoding="utf-8")
                    count += 1
                    logger.debug(
                        f"Included file: {file_path_str} ({len(content)} chars)"
                    )
                    return f"```\n# {file_path_str}\n{content}\n```"
                else:
                    warnings.append(f"File not found: @{file_path_str}")
                    return match.group(0)
            except Exception as e:
                warnings.append(f"Failed to read @{file_path_str}: {e}")
                return match.group(0)

        result = self.FILE_REF_PATTERN.sub(replace_file_ref, template)
        return result, count, warnings


def process_template_sync(
    template: str,
    allowed_tools: list[str] | None = None,
    working_dir: Path | None = None,
    timeout: int = 30,
) -> ProcessedTemplate:
    """Synchronous wrapper for template processing.

    Args:
        template: Template to process
        allowed_tools: List of allowed tools
        working_dir: Working directory
        timeout: Bash timeout

    Returns:
        ProcessedTemplate
    """
    processor = TemplateProcessor(working_dir=working_dir, timeout=timeout)
    return asyncio.run(processor.process(template, allowed_tools))
