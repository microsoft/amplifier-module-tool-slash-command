# amplifier-module-tool-slash-command

Extensible slash command system for Amplifier, enabling custom commands defined as Markdown files.

## Overview

This module provides:
- **Custom slash commands** as Markdown files with YAML frontmatter
- **Project-scoped** commands (`.amplifier/commands/`)
- **User-scoped** commands (`~/.amplifier/commands/`)
- **Template substitution** for arguments (`$ARGUMENTS`, `$1`, `$2`, etc.)
- **Bash execution** in templates (`!`command`` syntax)
- **File references** (`@path/to/file` includes file content)
- **Granular permissions** (`Bash(git add:*)` restricts which commands can run)
- **Command composition** (commands can invoke other commands)
- **Model override** (per-command model selection)
- **LLM discovery** (AI can list and invoke commands programmatically)

Inspired by Claude Code's extensible slash command system, adapted for Amplifier's modular architecture.

## Installation

### As an Amplifier Module

Add to your bundle:

```yaml
tools:
  - module: tool-slash-command
    source: git+https://github.com/microsoft/amplifier-module-tool-slash-command@main
```

Or install directly:

```bash
amplifier module add tool-slash-command \
  --source git+https://github.com/microsoft/amplifier-module-tool-slash-command@main
```

## Usage

### Creating Custom Commands

Create a Markdown file in `.amplifier/commands/` (project) or `~/.amplifier/commands/` (personal):

**Example: `.amplifier/commands/review.md`**

```markdown
---
description: Request comprehensive code review
allowed-tools: [read_file, grep, task]
argument-hint: [file-or-directory]
---

Please review {{$1 or "recent changes"}} with focus on:
- Code quality and readability
- Potential bugs or edge cases
- Security vulnerabilities
- Performance considerations
- Best practices compliance
```

### Using Commands

In the Amplifier REPL:

```bash
> /review src/auth.py
# Executes command with file argument

> /review
# Executes command with default (recent changes)
```

### Command Discovery

The module automatically discovers commands from:
1. `.amplifier/commands/` (project-scoped, version controlled)
2. `~/.amplifier/commands/` (user-scoped, personal)
3. **Git URL sources** (shared command repos, configured in bundle)

Commands are registered when the session starts.

### Git URL Command Sources

Share commands across projects by referencing git repositories in your bundle:

```yaml
tools:
  - module: tool-slash-command
    source: git+https://github.com/microsoft/amplifier-module-tool-slash-command@main
    config:
      commands:
        - git+https://github.com/org/shared-commands@v1
        - git+https://github.com/team/review-tools@main
```

**With subpath** (commands in a subdirectory):

```yaml
config:
  commands:
    - git+https://github.com/org/monorepo@main:amplifier-commands
```

Commands are **lazily fetched** - cloned and cached on first use to `~/.amplifier/cache/commands/`.

**Command repo requirements:**
- Must contain a `.amplifier-commands` marker file (can be in root or subpath)
- Command `.md` files discovered recursively from that location

**Example command repo structure:**

```
shared-commands/
├── .amplifier-commands    # Marker file (can contain documentation)
├── review.md
├── deploy.md
└── team/
    └── standup.md
```

**Precedence** (highest to lowest):
1. User commands (`~/.amplifier/commands/`)
2. Project commands (`.amplifier/commands/`)
3. Git URL commands (in order listed)

Precedence applies to identical `(name, namespace)` pairs, including on reload.

## Command Format

### Frontmatter Options

```yaml
description: Brief description shown in /help
allowed-tools:                    # Tool restrictions (see Granular Permissions)
  - bash                          # Allow all bash commands
  - Bash(git status:*)            # Allow only specific bash commands
  - read_file                     # Allow specific tools
argument-hint: [arg1] [arg2]      # Shown in autocomplete
model: claude-3-5-haiku-20241022  # Override session model for this command
max-chars: 10000                  # Truncate output to character limit
requires-approval: true           # Require user confirmation before execution
approval-message: "This will..."  # Custom approval prompt
disable-model-invocation: true    # Hide from LLM discovery (user-only command)
```

### Template Variables

- `$ARGUMENTS` - All arguments as a single string
- `$1`, `$2`, `$3`, ... - Individual positional arguments
- `{{$1 or "default"}}` - Variable with fallback value

Positional arguments use whitespace splitting, not shell quote parsing. Substitution
is single-pass: variable-like text in an argument or fallback remains literal.
Missing simple positional variables remain unchanged; fallbacks supply their default.

### Bash Execution

Execute shell commands during template processing:

**Inline bash:**
```markdown
Current branch: !`git branch --show-current`
```

**Block bash:**
```markdown
!```
git status --short
git log --oneline -5
```
```

**Requires** `bash` in `allowed-tools`. See Granular Permissions for fine-grained control.

User-scoped commands may run Bash when permitted by `allowed-tools`. Project and
git-sourced commands cannot run Bash by default. A host can explicitly trust both
workspace sources using module configuration:

```yaml
config:
  trust_workspace: true
```

Only the Boolean `true` enables this setting; strings and other values do not.
Set it only in host-controlled configuration, not a project-controlled settings layer.
The `user_dir` setting must also be host-controlled: it selects the home directory
whose `.amplifier/commands/` entries are loaded as trusted user commands.
Trust is assigned by the loader, not frontmatter. Unknown sources cannot run Bash.
Every command in a nested chain must be trusted; composition cannot increase trust.
Trust never replaces the `allowed-tools` requirement.

**Argument interpolation in Bash:** any Bash span containing template variables
uses direct argv execution (`shell=False`). The original source is tokenized first;
each variable becomes one exact argument value (or part of one token with affixes).
Bare, single-quoted and double-quoted variables, fallbacks, empty values, Unicode,
and multi-digit positions such as `$10` are supported. `$ARGUMENTS` is the entire
argument string, not multiple argv entries. The executable must be literal.

This argv subset supports one command, not scripts: shell operators, substitutions,
expansions, comments, backslash escapes, assignments before the executable, and
newlines are rejected with a warning, never retried through a shell. For this
conservative subset the source characters `; & | < > ( )`, backticks, `$`, `\`,
`* ? [ ] { } # !` are rejected even inside quotes (template variables are
handled separately). Tilde forms are rejected unless the tilde follows a word
character, `.`, `/` or `-` (so revision arguments such as `HEAD~1` still work).
These characters in inserted argument values remain data.
Shell keywords cannot select the executable. Placeholder-free commands with
explicit unrestricted `bash` permission retain shell scripting and multiline support.

Only Bash and composition syntax present in the original command template is
executed. Arguments, included files, Bash output and child output cannot introduce
additional Bash execution or command composition. File-reference expansion still
applies to interpolated text and Bash output.

Argument values can still be interpreted as options by the selected program.
Command authors should use that program's argument validation and option separator
where appropriate; direct argv execution does not validate program-specific options.

### File References

Include file contents in templates:

```markdown
Review this code:
@src/main.py

Compare with:
@src/utils.py
```

Argument-based file references such as `@$1` are supported.

### Command Composition

Commands can invoke other commands:

```markdown
---
description: Full project review
allowed-tools: [Bash(git status:*), Bash(git diff:*)]
---

## Git Status
/git-status

## Code Review
/review src/

Summarize the project state above.
```

Nested commands are executed and their output is substituted into the parent template.
Maximum nesting depth: 5 levels (prevents infinite loops).
Composition targets must be literal command names in the original template.
Only the argument field is interpolated before being passed as data to the child.
Composition is not discovered again in any replacement output.

## Granular Permissions

Control exactly which bash commands a slash command can execute:

```yaml
allowed-tools:
  - Bash(git status:*)    # Only git status commands
  - Bash(git diff:*)      # Only git diff commands
  - Bash(git log:*)       # Only git log commands
```

**Pattern matching:**
- `Bash(git add:*)` - Allows `git add .`, `git add -A`, `git add file.txt`
- `Bash(ls:*)` - Allows `ls`, `ls -la`, `ls /path`
- Patterns match complete argv prefix tokens: `Bash(git status:*)` does not
  match `git status-other`. Only an exact trailing `:*` is removed; empty
  patterns do not allow execution.
- Patterned commands use the same single-command argv subset described above,
  even without variables. The authorized argv is executed directly with no shell.
- Explicit unrestricted `bash` permits static shell scripts, but does not bypass
  source trust or the argv-only rules for argument interpolation.

**Security:**
- Commands not matching any pattern are **blocked**
- Blocked commands show `[Command blocked: reason]` in output
- Warnings are returned to the caller

**Example - Safe git operations only:**

```markdown
---
description: Safe git status check
allowed-tools:
  - Bash(git status:*)
  - Bash(git diff:*)
  - Bash(git log:*)
---

!`git status`      # Allowed
!`git diff HEAD`   # Allowed
!`git push`        # BLOCKED - not in allowed patterns
!`rm -rf /`        # BLOCKED - not in allowed patterns
```

## LLM Command Discovery (Skill Tool)

The LLM can discover and invoke commands programmatically:

**List available commands:**
```python
result = await tools["slash_command"](operation="list")
# Returns: {"commands": [...], "count": N}
```

**Execute a command:**
```python
result = await tools["slash_command"](
    operation="execute",
    command="review",
    args="src/auth.py"
)
```

**Hiding commands from LLM:**

Add `disable-model-invocation: true` to hide sensitive commands:

```yaml
---
description: Admin-only command
disable-model-invocation: true
---
```

These commands won't appear in `list` and will be blocked if the LLM tries to execute them directly.

## Model Override

Specify a different model for specific commands:

```markdown
---
description: Quick answer using faster model
model: claude-3-5-haiku-20241022
---

Give a brief answer to: $ARGUMENTS
```

The `model_override` is returned in the tool result for the CLI/orchestrator to use.

## Examples

**Simple command:**
```markdown
---
description: Explain code in simple terms
---
Explain this code in simple, beginner-friendly terms: $ARGUMENTS
```

**With bash and file refs:**
```markdown
---
description: Project context dump
allowed-tools: [bash]
---

## Git Status
!`git status --short`

## Recent Commits
!`git log --oneline -10`

## README
@README.md
```

**With granular permissions:**
```markdown
---
description: Safe git operations
allowed-tools:
  - Bash(git status:*)
  - Bash(git diff:*)
---

Current status: !`git status --short`
Changes: !`git diff --stat`
```

**Command composition:**
```markdown
---
description: Full review combining multiple commands
---

/git-status
/file-review README.md

Summarize the above.
```

## Namespacing

Organize commands in subdirectories:

```
.amplifier/commands/
├── frontend/
│   ├── review.md      # /review (namespace: frontend)
│   └── test.md        # /test (namespace: frontend)
└── backend/
    ├── review.md      # /review (namespace: backend)
    └── deploy.md      # /deploy (namespace: backend)
```

Commands with the same name in different namespaces are distinguished by their description in `/help`.

## Architecture

### Module Structure

```
amplifier_module_tool_slash_command/
├── __init__.py           # Module entry point
├── tool.py               # Tool implementation (slash_command tool)
├── command_loader.py     # Discovers and loads .md files
├── parser.py             # Parses frontmatter and templates
├── executor.py           # Executes commands with substitution
├── registry.py           # Command registry management
├── template_processor.py # Bash execution, file refs
├── permissions.py        # Granular permission parsing
└── git_fetcher.py        # Lazy fetch/cache for git URL sources
```

### Integration Pattern

This module provides a **tool** that can be invoked by:
1. **CommandProcessor** in amplifier-app-cli (interactive REPL)
2. **AI programmatically** via the `slash_command` tool
3. **Other apps** that want extensible commands

### Amplifier Protocol Compliance

Implements the standard Amplifier tool protocol:

```python
async def mount(coordinator, config):
    """Register slash_command tool with coordinator."""
    # Returns cleanup function
```

## API

### Tool: `slash_command`

Execute or discover custom slash commands.

**Parameters:**
- `operation` (str): `"execute"` (default) or `"list"`
- `command` (str): Command name (without leading `/`) - for execute
- `args` (str, optional): Command arguments - for execute

**Execute returns:**
```python
{
    "prompt": "...",                    # Processed template content
    "bash_commands_executed": 3,        # Number of bash commands run
    "files_included": 2,                # Number of files included
    "warnings": ["..."],                # Any warnings (optional)
    "model_override": "model-name",     # If command specifies model (optional)
    "requires_approval": True,          # If approval needed (optional)
}
```

**List returns:**
```python
{
    "commands": [
        {"name": "review", "description": "...", "argument_hint": "..."},
        ...
    ],
    "count": 5,
    "hint": "Use operation='execute' with command='name' to run"
}
```

### Registry Access

The module provides a capability for accessing the command registry:

```python
registry = coordinator.get_capability("slash_command_registry")

# List all commands
commands = registry.list_commands()

# Get command metadata
info = registry.get_command("review")

# Reload commands (useful for development)
registry.reload()
```

## Development

### Setup

```bash
git clone https://github.com/microsoft/amplifier-module-tool-slash-command
cd amplifier-module-tool-slash-command
uv venv
source .venv/bin/activate
uv pip install -e ".[dev]"
```

### Testing

```bash
pytest
pytest --cov=amplifier_module_tool_slash_command
```

### Validation

```bash
amplifier-core validate tool amplifier_module_tool_slash_command
```

## Roadmap

- [x] Git URL command sources (shared commands from git repos)
- [ ] MCP prompt integration (expose MCP prompts as commands)
- [ ] Command marketplace (shared command repository)
- [ ] Command versioning (semantic versioning for commands)

## License

MIT License - See LICENSE file

## Contributing

> [!NOTE]
> This project is not currently accepting external contributions, but we're actively working toward opening this up. We value community input and look forward to collaborating in the future. For now, feel free to fork and experiment!

Most contributions require you to agree to a
Contributor License Agreement (CLA) declaring that you have the right to, and actually do, grant us
the rights to use your contribution. For details, visit [Contributor License Agreements](https://cla.opensource.microsoft.com).

When you submit a pull request, a CLA bot will automatically determine whether you need to provide
a CLA and decorate the PR appropriately (e.g., status check, comment). Simply follow the instructions
provided by the bot. You will only need to do this once across all repos using our CLA.

This project has adopted the [Microsoft Open Source Code of Conduct](https://opensource.microsoft.com/codeofconduct/).
For more information see the [Code of Conduct FAQ](https://opensource.microsoft.com/codeofconduct/faq/) or
contact [opencode@microsoft.com](mailto:opencode@microsoft.com) with any additional questions or comments.

## Trademarks

This project may contain trademarks or logos for projects, products, or services. Authorized use of Microsoft
trademarks or logos is subject to and must follow
[Microsoft's Trademark & Brand Guidelines](https://www.microsoft.com/legal/intellectualproperty/trademarks/usage/general).
Use of Microsoft trademarks or logos in modified versions of this project must not cause confusion or imply Microsoft sponsorship.
Any use of third-party trademarks or logos are subject to those third-party's policies.
