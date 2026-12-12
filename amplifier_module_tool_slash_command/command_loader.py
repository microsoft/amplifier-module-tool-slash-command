"""Discover and load command files from filesystem."""

from __future__ import annotations

import logging
from pathlib import Path

from .parser import CommandParser, ParsedCommand

logger = logging.getLogger(__name__)


class CommandLoader:
    """Loads custom slash commands from filesystem."""

    def __init__(self, parser: CommandParser | None = None):
        """Initialize loader.

        Args:
            parser: CommandParser instance (creates default if not provided)
        """
        self.parser = parser or CommandParser()

    def discover_commands(
        self, project_dir: Path | None = None, user_dir: Path | None = None
    ) -> list[ParsedCommand]:
        """Discover all commands from standard locations.

        Searches:
        1. Project commands: <project>/.amplifier/commands/
        2. User commands: ~/.amplifier/commands/

        User commands take precedence over project commands.

        Args:
            project_dir: Project root (uses cwd if None)
            user_dir: User home (uses Path.home() if None)

        Returns:
            List of ParsedCommand instances
        """
        commands = []

        # Determine search paths
        if project_dir is None:
            project_dir = Path.cwd()
        if user_dir is None:
            user_dir = Path.home()

        project_commands_dir = project_dir / ".amplifier" / "commands"
        user_commands_dir = user_dir / ".amplifier" / "commands"

        # Track command names to handle precedence
        seen_commands: set[tuple[str, str | None]] = set()

        # First discovered (name, namespace) wins.
        for directory, scope in (
            (user_commands_dir, "user"),
            (project_commands_dir, "project"),
        ):
            loaded = 0
            for cmd in self._load_from_directory(directory, scope=scope):
                key = (cmd.name, cmd.namespace)
                if key not in seen_commands:
                    commands.append(cmd)
                    seen_commands.add(key)
                    loaded += 1
            logger.info(f"Loaded {loaded} {scope} command(s) from {directory}")

        return commands

    def _load_from_directory(
        self, directory: Path, scope: str, namespace: str | None = None
    ) -> list[ParsedCommand]:
        """Load commands recursively from a directory.

        Args:
            directory: Directory to scan
            scope: "project" or "user"
            namespace: Current namespace (from parent directories)

        Returns:
            List of ParsedCommand instances
        """
        commands = []

        if not directory.is_dir():
            return commands

        for item in directory.iterdir():
            if item.is_file() and item.suffix == ".md":
                # Load command file
                try:
                    parsed = self.parser.parse_file(item, namespace=namespace)
                    # Provenance comes from discovery, never command frontmatter.
                    parsed.scope = scope
                    commands.append(parsed)
                    logger.debug(
                        f"Loaded command: /{parsed.name} ({scope}"
                        f"{':' + namespace if namespace else ''})"
                    )
                except Exception as e:
                    logger.warning(f"Failed to load command from {item}: {e}")

            elif item.is_dir() and not item.name.startswith("."):
                # Recurse into subdirectory (creates namespace)
                subnamespace = f"{namespace}:{item.name}" if namespace else item.name
                subcommands = self._load_from_directory(item, scope, subnamespace)
                commands.extend(subcommands)

        return commands

    def load_single_command(
        self, file_path: Path, namespace: str | None = None
    ) -> ParsedCommand:
        """Load a single command file.

        Args:
            file_path: Path to .md file
            namespace: Optional namespace

        Returns:
            ParsedCommand instance

        Raises:
            ValueError: If file is invalid
        """
        return self.parser.parse_file(file_path, namespace=namespace)

    def load_from_git_urls(
        self,
        urls: list[str],
        seen_commands: set[tuple[str, str | None]] | None = None,
    ) -> list[ParsedCommand]:
        """Load commands from git repository URLs.

        Implements lazy acquisition: fetches and caches repos as needed.
        Repos must have a .amplifier-commands marker file.

        Args:
            urls: List of git URLs like "git+https://github.com/org/repo@v1"
            seen_commands: Set of (name, namespace) tuples to skip (for precedence)

        Returns:
            List of ParsedCommand instances from the repos
        """
        from .git_fetcher import GitCommandFetcher

        if seen_commands is None:
            seen_commands = set()

        commands = []
        fetcher = GitCommandFetcher()

        for url in urls:
            # Fetch (or get from cache) the repo
            repo_path = fetcher.fetch(url)
            if repo_path is None:
                logger.warning(f"Failed to fetch command repo: {url}")
                continue

            # Derive namespace from repo name (or subpath if specified)
            # e.g., "git+https://github.com/org/repo@v1:commands" -> "commands"
            # e.g., "git+https://github.com/org/shared-commands@v1" -> "shared-commands"
            git_url, _, subpath = fetcher.parse_git_url(url)
            if subpath:
                # Use the subpath name as namespace
                namespace = subpath.rstrip("/").split("/")[-1]
            else:
                # Use repo name as namespace
                namespace = git_url.rstrip("/").split("/")[-1]

            # Load commands from the repo
            repo_commands = self._load_from_directory(
                repo_path, scope=f"git:{namespace}", namespace=namespace
            )

            for cmd in repo_commands:
                key = (cmd.name, cmd.namespace)
                if key not in seen_commands:
                    commands.append(cmd)
                    seen_commands.add(key)
                else:
                    logger.debug(
                        f"Skipping git command '{cmd.name}' (namespace: {namespace}) - "
                        f"overridden by higher-precedence command"
                    )

            logger.info(f"Loaded {len(repo_commands)} command(s) from {url}")

        return commands
