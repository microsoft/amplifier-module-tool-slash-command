"""Execute custom slash commands with template substitution."""

import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .parser import CommandParser, ParsedCommand
from .registry import CommandRegistry
from .template_processor import ProcessedTemplate, TemplateProcessor

logger = logging.getLogger(__name__)

# Maximum recursion depth for command composition
MAX_COMPOSITION_DEPTH = 5


@dataclass
class ExecutionResult:
    """Result of command execution."""

    prompt: str
    warnings: list[str] | None = None
    bash_commands_executed: int = 0
    files_included: int = 0
    requires_approval: bool = False
    approval_message: str | None = None
    # Phase 4: Model override
    model_override: str | None = None


class CommandExecutor:
    """Executes custom slash commands.

    Supports command composition - commands can invoke other commands using
    /command syntax in their templates.
    """

    # Pattern to detect /command invocations in templates
    # Matches: /command, /command args, /namespace:command args
    # Does not match: //escaped, URLs like http://
    COMMAND_PATTERN = re.compile(
        r"(?<![:/])/"  # Not preceded by : or / (avoid URLs and escapes)
        r"([\w-]+(?::[\w-]+)*)"  # Literal command name and optional namespace
        r"(?:[ \t]+([^\r\n]*))?$",  # Arguments only, never the next line
        re.MULTILINE,
    )

    def __init__(
        self,
        registry: CommandRegistry,
        coordinator: Any,
        working_dir: Path | None = None,
        trust_workspace: bool = False,
    ):
        """Initialize executor.

        Args:
            registry: CommandRegistry instance
            coordinator: Amplifier coordinator
            working_dir: Working directory for file refs and bash
        """
        self.registry = registry
        self.coordinator = coordinator
        self.parser = CommandParser()
        self.working_dir = working_dir or Path.cwd()
        self.trust_workspace = trust_workspace is True
        self.template_processor = TemplateProcessor(
            coordinator=coordinator,
            working_dir=self.working_dir,
        )

    async def execute(
        self,
        command_name: str,
        args: str = "",
        namespace: str | None = None,
        process_advanced: bool = True,
    ) -> str:
        """Execute a custom command.

        Args:
            command_name: Command name (without leading /)
            args: Command arguments
            namespace: Optional namespace for disambiguation
            process_advanced: Whether to process bash/file refs (Phase 2)

        Returns:
            Command output (the substituted prompt)

        Raises:
            ValueError: If command not found or execution fails
        """
        result = await self.execute_full(
            command_name, args, namespace, process_advanced
        )
        return result.prompt

    async def execute_full(
        self,
        command_name: str,
        args: str = "",
        namespace: str | None = None,
        process_advanced: bool = True,
        _depth: int = 0,
        _bash_trusted: bool = True,
    ) -> ExecutionResult:
        """Execute a custom command with full result details.

        Args:
            command_name: Command name (without leading /)
            args: Command arguments
            namespace: Optional namespace for disambiguation
            process_advanced: Whether to process bash/file refs
            _depth: Internal recursion depth counter (for composition)

        Returns:
            ExecutionResult with prompt and metadata

        Raises:
            ValueError: If command not found or execution fails
        """
        # Check recursion depth for command composition
        if _depth > MAX_COMPOSITION_DEPTH:
            raise ValueError(
                f"Maximum command composition depth ({MAX_COMPOSITION_DEPTH}) exceeded. "
                "Check for circular command references."
            )
        # Look up command
        command = self.registry.get_command(command_name, namespace)
        if not command:
            available = self.registry.get_command_names()
            raise ValueError(
                f"Command '/{command_name}' not found. "
                f"Available commands: {', '.join(available)}"
            )

        logger.info(
            f"Executing command: /{command_name} "
            f"(namespace: {namespace or 'none'}, args: {args[:50]}{'...' if len(args) > 50 else ''})"
        )

        scope = command.scope
        source_trusted = scope == "user" or (
            self.trust_workspace
            and isinstance(scope, str)
            and (scope == "project" or (scope.startswith("git:") and len(scope) > 4))
        )
        bash_trusted = _bash_trusted is True and source_trusted
        warnings: list[str] = []
        bash_count = 0
        files_count = 0

        if process_advanced:
            processed = await self._process_template(
                command, args, _depth, bash_trusted
            )
            substituted = processed.content
            bash_count = processed.bash_commands_executed
            files_count = processed.files_included
            if processed.warnings:
                warnings.extend(processed.warnings)
        else:
            substituted = self.parser.substitute_variables(command.template, args)

        # Step 4: Validate tool restrictions if specified
        if command.metadata.allowed_tools:
            self._validate_tool_restrictions(command)

        # Step 5: Check approval requirements
        requires_approval = getattr(command.metadata, "requires_approval", False)
        approval_message = getattr(command.metadata, "approval_message", None)

        # Step 6: Apply character budget if specified
        if command.metadata.max_chars and len(substituted) > command.metadata.max_chars:
            original_len = len(substituted)
            substituted = self._apply_char_budget(
                substituted, command.metadata.max_chars
            )
            warnings.append(
                f"Content truncated from {original_len} to {len(substituted)} chars "
                f"(max-chars: {command.metadata.max_chars})"
            )

        logger.debug(
            f"Substituted prompt ({len(substituted)} chars, "
            f"{bash_count} bash, {files_count} files)"
        )

        # Step 7: Get model override if specified
        model_override = command.metadata.model

        return ExecutionResult(
            prompt=substituted,
            warnings=warnings if warnings else None,
            bash_commands_executed=bash_count,
            files_included=files_count,
            requires_approval=requires_approval,
            approval_message=approval_message,
            model_override=model_override,
        )

    def _apply_char_budget(self, content: str, max_chars: int) -> str:
        """Truncate content to fit character budget.

        Tries to truncate at a sensible boundary (paragraph, sentence).

        Args:
            content: Content to truncate
            max_chars: Maximum characters allowed

        Returns:
            Truncated content with indicator
        """
        if len(content) <= max_chars:
            return content

        # Reserve space for truncation indicator
        truncation_msg = "\n\n[...truncated due to character limit...]"
        available = max_chars - len(truncation_msg)

        if available <= 0:
            return content[:max_chars]

        truncated = content[:available]

        # Try to find a good break point (paragraph > sentence > word)
        for sep in ["\n\n", "\n", ". ", " "]:
            last_sep = truncated.rfind(sep)
            if last_sep > available * 0.7:  # Don't cut too much
                truncated = truncated[: last_sep + len(sep)]
                break

        return truncated.rstrip() + truncation_msg

    async def _process_template(
        self, command: ParsedCommand, args: str, depth: int, bash_trusted: bool
    ) -> ProcessedTemplate:
        """Compose original spans only; no substituted output is executable."""
        content = command.template
        warnings: list[str] = []
        parts: list[str] = []
        bash_count = 0
        files_count = 0
        cursor = 0
        bash_spans = list(self.template_processor.BASH_PATTERN.finditer(content))
        spans = [(match.start(), "bash", match) for match in bash_spans]
        for match in self.COMMAND_PATTERN.finditer(content):
            # Slash syntax inside a Bash span belongs to that original span.
            if not any(span.start() <= match.start() < span.end() for span in bash_spans):
                spec = match.group(1).rsplit(":", 1)
                name = spec[-1]
                namespace = spec[0] if len(spec) == 2 else None
                if self.registry.get_command(name, namespace):
                    spans.append((match.start(), "composition", match))

        async def process_fragment(fragment: str, *, process_bash: bool = False) -> None:
            nonlocal bash_count, files_count
            processed = await self.template_processor.process(
                fragment, command.metadata.allowed_tools,
                args=args, bash_trusted=bash_trusted,
                process_bash=process_bash,
            )
            parts.append(processed.content)
            bash_count += processed.bash_commands_executed
            files_count += processed.files_included
            warnings.extend(processed.warnings or [])

        for start, kind, match in sorted(spans, key=lambda span: span[0]):
            # A composition argument field is data, even if it contains the
            # beginning of a Bash span. Never rediscover spans in the remainder.
            if start < cursor:
                continue
            await process_fragment(content[cursor:start])
            cursor = match.end()
            if kind == "bash":
                await process_fragment(match.group(0), process_bash=True)
                continue
            command_spec = match.group(1)
            if ":" in command_spec:
                namespace, command_name = command_spec.rsplit(":", 1)
            else:
                namespace = None
                command_name = command_spec

            try:
                nested_result = await self.execute_full(
                    command_name,
                    self.parser.substitute_variables(match.group(2) or "", args),
                    namespace,
                    process_advanced=True,
                    _depth=depth + 1,
                    _bash_trusted=bash_trusted,
                )
                parts.append(nested_result.prompt)
                bash_count += nested_result.bash_commands_executed
                files_count += nested_result.files_included
                warnings.extend(
                    f"[/{command_spec}] {w}" for w in nested_result.warnings or []
                )
            except ValueError as e:
                warnings.append(f"Failed to execute /{command_spec}: {e}")
                parts.append(self.parser.substitute_variables(match.group(0), args))
        await process_fragment(content[cursor:])
        return ProcessedTemplate(
            "".join(parts), bash_count, files_count, warnings or None
        )

    def _validate_tool_restrictions(self, command: ParsedCommand) -> None:
        """Validate that command's tool restrictions are compatible with session.

        This is informational only - actual tool filtering happens at execution time
        through Amplifier's existing tool permission system.

        Args:
            command: Command with allowed_tools metadata

        Note:
            We log warnings but don't block execution. The session's tool permissions
            are the authoritative source.
        """
        if not command.metadata.allowed_tools:
            return

        # Get available tools from coordinator
        tools = self.coordinator.get("tools") or {}
        available_tool_names = set(tools.keys())

        # Check if requested tools are available
        requested_tools = set(command.metadata.allowed_tools)
        missing_tools = requested_tools - available_tool_names

        if missing_tools:
            logger.warning(
                f"Command '/{command.name}' requests tools not available in session: "
                f"{', '.join(missing_tools)}"
            )

    def get_command_info(
        self, command_name: str, namespace: str | None = None
    ) -> dict[str, Any] | None:
        """Get information about a command.

        Args:
            command_name: Command name (without leading /)
            namespace: Optional namespace

        Returns:
            Dict with command info, or None if not found
        """
        command = self.registry.get_command(command_name, namespace)
        if not command:
            return None

        return {
            "name": command.name,
            "namespace": command.namespace,
            "description": command.metadata.description,
            "allowed_tools": command.metadata.allowed_tools,
            "argument_hint": command.metadata.argument_hint,
            "model": command.metadata.model,
            "source_file": str(command.source_file),
            "scope": getattr(command, "scope", "unknown"),
        }
