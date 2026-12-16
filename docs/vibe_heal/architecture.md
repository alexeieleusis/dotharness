# vibe_heal Architecture

## Overview

vibe_heal follows a modular, layered architecture with clear separation of concerns.

## System Architecture

```
┌─────────────────────────────────────────────────────────┐
│                     CLI Layer                           │
│  (typer, rich - user interface, progress, reporting)    │
└────────────────────┬────────────────────────────────────┘
                     │
┌────────────────────▼────────────────────────────────────┐
│              Orchestration Layer                        │
│  (VibeHealOrchestrator - main workflow logic)          │
└──┬──────────┬──────────┬──────────┬─────────────────────┘
   │          │          │          │
   ▼          ▼          ▼          ▼
┌──────┐ ┌────────┐ ┌────────┐ ┌──────────┐
│Config│ │SonarQube│ │AI Tool│ │   Git    │
│ Mgmt │ │ Client  │ │Manager │ │ Manager  │
└──────┘ └────────┘ └────────┘ └──────────┘
   │          │          │          │
   ▼          ▼          ▼          ▼
┌──────┐ ┌────────┐ ┌────────┐ ┌──────────┐
│.env  │ │SonarQube│ │Claude  │ │   Git    │
│files │ │   API   │ │Code/   │ │   Repo   │
│      │ │         │ │opencode│ │          │
│      │ │         │ │/Pi     │ │          │
└──────┘ └────────┘ └────────┘ └──────────┘
```

## Module Structure

```
src/dotharness/vibe_heal/
├── __init__.py
├── __main__.py              # Entry point for `python -m dotharness.vibe_heal`
├── cli.py                   # CLI interface (typer)
├── orchestrator.py          # Main workflow orchestration
├── config/
│   ├── __init__.py
│   ├── models.py           # Configuration Pydantic models
│   └── loader.py           # Configuration loading logic
├── sonarqube/
│   ├── __init__.py
│   ├── client.py               # SonarQube API client
│   ├── models.py               # SonarQube response models
│   ├── analysis_runner.py      # sonar-scanner subprocess + poll for completion
│   ├── project_manager.py      # Temp project lifecycle
│   └── properties_handler.py  # sonar-project.properties detection, command building, and patching
├── ai_tools/
│   ├── __init__.py
│   ├── base.py             # AITool ABC + BackendTool (the one generic tool, runs any registered backend)
│   ├── output.py           # Claude output parsing
│   ├── profiles.py         # per-backend display name, options, output parsing
│   ├── factory.py          # Factory for creating AI tool instances
│   └── models.py           # Shared models (FixResult, etc.)
├── git/
│   ├── __init__.py
│   └── manager.py          # Git operations
├── processor/
│   ├── __init__.py
│   ├── issue_processor.py  # Issue sorting and filtering
│   └── models.py           # Processing models
└── utils/
    ├── __init__.py
    ├── logging.py          # Logging setup
    └── validators.py       # Common validation utilities
```

## Core Components

### 1. Configuration Management (`config/`)

**Purpose**: Load and validate configuration from environment variables and config files.

**Key Classes**:
- `VibeHealConfig`: Pydantic model with settings
  - Uses `pydantic-settings` to load from `.env.vibeheal` or `.env`
  - Validation of required fields
  - Smart defaults

**Key fields**:
| Field | Default | Description |
|---|---|---|
| `sonarqube_url` | — | SonarQube server URL |
| `sonarqube_token` | `None` | Auth token (preferred over username/password) |
| `sonarqube_project_key` | — | SonarQube project key |
| `ai_tool` | `None` | AI tool to use (`claude`, `opencode` or `pi`; `claude-code` is accepted as an alias of `claude`); auto-detected if not set |
| `code_context_lines` | `5` | Lines of context shown around issue for AI |
| `include_rule_description` | `True` | Include full rule docs in AI prompts |
| `pre_commit_command` | `None` | Pre-commit hook command (see below) |

**`pre_commit_command` values**:
- `None` (default) — auto-detect: uses `pre-commit run --files` if `pre-commit` is installed, otherwise falls back to `git hook run --ignore-missing pre-commit`
- `""` (empty string) — disabled: skip pre-commit hooks entirely
- Any other string — used as-is, e.g. `"my-hook-runner --check"`

**Example**:
```python
class VibeHealConfig(BaseSettings):
    sonarqube_url: str
    sonarqube_token: str | None = None
    sonarqube_username: str | None = None
    sonarqube_password: str | None = None
    sonarqube_project_key: str
    ai_tool: BackendName | None = None  # auto-detect if None; "claude-code" is accepted as an alias of "claude"
    pre_commit_command: str | None = None  # auto-detect if None

    model_config = SettingsConfigDict(
        env_file=[".env.vibeheal", ".env"],
        env_file_encoding="utf-8",
        env_prefix="",
    )
```

### 2. SonarQube Client (`sonarqube/`)

**Purpose**: Interface with SonarQube Web API to fetch issues.

**Key Classes**:
- `SonarQubeClient`: HTTP client for SonarQube API
  - Authentication handling (token or basic auth)
  - `get_issues_for_file(file_path: str) -> list[SonarQubeIssue]`
  - Error handling and retries

- `SonarQubeIssue`: Pydantic model representing an issue
  ```python
  class SonarQubeIssue(BaseModel):
      key: str
      rule: str
      severity: str
      message: str
      line: int | None
      component: str
      status: str
  ```

**SonarQube API Endpoints Used**:
- `/api/issues/search` - Search for issues
  - Params: `componentKeys`, `resolved=false`
  - Filter by file path in results

### 2a. SonarPropertiesHandler (`sonarqube/properties_handler.py`)

**Purpose**: Detect `sonar-project.properties`, build the `sonar-scanner` command with the minimal set of `-D` flags needed, and temporarily patch the file for temp-project analysis runs.

**Key class**:
- `SonarPropertiesHandler(project_dir, config)`
  - `exists` — `True` when `sonar-project.properties` is present in `project_dir`
  - `build_command(project_key, project_name, sources) -> list[str]` — returns the full scanner command
    - **No file**: passes `projectKey`, `projectName`, `host.url`, auth, and `sources` as `-D` flags
    - **File exists**: starts with `["sonar-scanner"]` and appends only flags missing from both the file and the environment
  - `patched(project_key, project_name)` — context manager. If the file exists and its project key differs from the requested one, it replaces `sonar.projectKey` / `sonar.projectName` for the duration, then restores the original content.
    - Writes a recovery comment block before patching so the file can be restored manually if the process is interrupted
    - On `OSError` during restore, logs the original content (auth properties redacted)

**Auth / host-URL detection** — the handler checks environment variables first: `SONAR_TOKEN`, `SONARQUBE_TOKEN`, `SONAR_LOGIN` for auth, and `SONAR_HOST_URL`, `SONARQUBE_HOST_URL` for the host URL. Then it falls back to scanning non-commented lines in the properties file. The handler appends a flag only when it is absent from both sources.

**`AnalysisRunner` integration** (`sonarqube/analysis_runner.py`):
- Instantiates `SonarPropertiesHandler` on every `run_analysis` call
- Uses `handler.build_command(...)` to produce the scanner command
- Wraps the subprocess call in `handler.patched(...)` so the project key and name are patched while the scanner runs
- When the properties file exists and the scanner exits with an auth-related error (401/403), appends a human-readable hint pointing to env vars and `~/.sonar/sonar-scanner.properties`

### 3. Issue Processor (`processor/`)

**Purpose**: Sort and filter issues to determine fix order.

**Key Classes**:
- `IssueProcessor`: Business logic for issue processing
  - `sort_issues(issues: list[SonarQubeIssue]) -> list[SonarQubeIssue]`
    - Sort by line number, descending
    - Handle issues without line numbers (skip or put at end)
  - `filter_fixable(issues: list[SonarQubeIssue]) -> list[SonarQubeIssue]`
    - Remove won't-fix, false-positives
    - Optionally filter by severity

### 4. AI Tool Manager (`ai_tools/`)

**Purpose**: Abstract interface for AI coding tools with multiple implementations.

**Key Classes**:
- `BackendName`: `StrEnum` of the registered backends (`claude`, `opencode`, `pi`), defined in `dotharness/backends/__init__.py`. There is no tool-type enum of its own in vibe_heal: tool names are backend names.
  ```python
  class BackendName(StrEnum):
      CLAUDE = "claude"
      OPENCODE = "opencode"
      PI = "pi"
  ```

  `ai_tools/base.py` adds `TOOL_ALIASES = {"claude-code": BackendName.CLAUDE}`. The alias is permanent: config (`AI_TOOL`), `--ai-tool` and `AIToolFactory.create` all accept `claude-code` and resolve it to `claude` through `normalize_tool_name`. `display_name(name)` gives the human-readable name (`Claude Code`, `OpenCode`, `Pi`).

- `AITool` (ABC): Abstract base class
  ```python
  class AITool(ABC):
      tool_type: BackendName

      @abstractmethod
      def is_available(self) -> bool:
          """Check if tool is installed and accessible"""

      @abstractmethod
      async def fix_issue(self, issue: SonarQubeIssue, file_path: str) -> FixResult:
          """Attempt to fix the issue"""
  ```

- **Shared launcher**: there is one concrete tool, `BackendTool(tool_type)`, for every backend. It does not assemble argv or spawn processes itself. It calls `launch` in `dotharness/ai_backend.py`. `launch` asks the backend registry (`dotharness/backends/`) for the backend, builds its command and runs it asynchronously through `dotharness/subprocess_runner.py`. It enforces the timeout and kills the whole process group on expiry. Prompt files are written under `~/.local/share/dotharness/tmp`, not the working tree. See `docs/design/shared-async-layer.md`. Adding a backend needs no new tool class (see "Adding a backend" in `docs/contributing.md`).
- **Timeout (D-6)**: one value, `DEFAULT_TIMEOUT_SECONDS = 1200` (20 minutes, in `base.py`), is the default for every backend. It is passed to the launcher and printed in the timeout message.
- **Unrestricted runs (D-12)**: vibe_heal passes no tool or permission restrictions to any backend. The Claude run uses `--print --output-format json` only: the former `--permission-mode acceptEdits` and `--allowedTools Edit,Read` are gone. opencode runs with its default options (plus `-m <model>` when set). Pi runs `pi --print` with no extra options, so it can use every tool it has, including shell commands. Pi has no permission system to narrow that. Run vibe_heal only on a repository where that is acceptable, with a clean working tree (it already requires one) so any unwanted change is visible and can be reverted.
- **Modified files**: Claude reports the files it changed in its JSON output and `output.parse_modified_files` reads them. For the other backends the tool assumes the one target file was edited.

- `AIToolFactory`: builds tools from the registry
  ```python
  class AIToolFactory:
      @staticmethod
      def create(tool_type: str, config: VibeHealConfig | None = None) -> AITool:
          """Return BackendTool(normalize_tool_name(tool_type)); aliases such as claude-code are accepted"""

      @staticmethod
      def detect_available() -> BackendName | None:
          """Auto-detect first available AI tool"""
          # Registry order: Claude Code, then opencode, then Pi
          for tool_type in backends.names():
              if AIToolFactory.create(tool_type).is_available():
                  return tool_type
          return None
  ```

- `FixResult`: Result model
  ```python
  class FixResult(BaseModel):
      success: bool
      error_message: str | None = None
      files_modified: list[str] = []
  ```

**Prompt Template**:
```
Fix the following SonarQube issue in {file_path}:

Rule: {rule}
Line: {line}
Severity: {severity}
Message: {message}

Please fix this issue while maintaining code functionality and style.
```

### 5. Git Manager (`git/`)

**Purpose**: Handle git operations for committing fixes.

**Key Classes**:
- `GitManager`: Wrapper around GitPython
  - `__init__(repo_path, pre_commit_command)` — `pre_commit_command=None` auto-detects, `""` disables
  - `is_repository() -> bool`
  - `is_clean() -> bool`
  - `commit_fix(issue, files, ai_tool_type) -> str | None`
  - `get_current_branch() -> str`
  - `_run_pre_commit_hooks(files) -> list[str]` — runs hooks, returns files modified by them
  - `_stage_and_commit(files, message) -> str | None` — stages, hooks, re-stages, commits with retry

**Pre-commit Hook Integration**:

`_stage_and_commit()` runs pre-commit hooks *before* calling `repo.index.commit()` so that formatters like `ruff-format` can auto-fix staged files without causing the commit to fail:

```
1. Stage files (repo.index.add)
2. Run _run_pre_commit_hooks(files)
   └─ pre-commit CLI (if installed) or git hook run fallback
3. If hooks modified files → re-stage them
4. Check if index differs from HEAD (skip if nothing to commit)
5. repo.index.commit(message) with one retry
   └─ On GitError: re-stage any newly dirty files and retry once
```

Hook runner priority:
1. Custom `pre_commit_command` from config (if set)
2. `pre-commit run --files <files>` (if `pre-commit` CLI is on PATH)
3. `git hook run --ignore-missing pre-commit` (native git fallback)

**Commit Message Format**:
```
fix: [SQ-S1481] Remove unused import

SonarQube Issue: ABC123
Rule: python:S1481
Severity: MAJOR
Location: project:src/foo.py:42

Fixed by: vibe_heal using Claude Code

[vibe_heal](https://github.com/alexeieleusis/dotharness)
```

### 6. Orchestrator (`orchestrator.py`)

**Purpose**: Main workflow coordination.

**Key Class**:
- `VibeHealOrchestrator`: Coordinates all components
  ```python
  class VibeHealOrchestrator:
      def __init__(self, config: VibeHealConfig):
          self.config = config
          self.sonarqube_client = SonarQubeClient(config)
          self.git_manager = GitManager()
          self.ai_tool = self._initialize_ai_tool()

      def _initialize_ai_tool(self) -> AITool:
          """Initialize AI tool based on config or auto-detect"""
          if self.config.ai_tool:
              tool_type = self.config.ai_tool
          else:
              tool_type = AIToolFactory.detect_available()
              if not tool_type:
                  raise RuntimeError(no_tool_found_message())  # names every registered backend

          return AIToolFactory.create(tool_type)

      async def fix_file(
          self,
          file_path: str,
          dry_run: bool = False,
          max_issues: int | None = None
      ) -> FixSummary:
          # Main workflow
  ```

**Workflow**:
1. Validate preconditions (git clean, file exists, etc.)
2. Fetch issues from SonarQube
3. Sort and filter issues
4. For each issue:
   - Show progress
   - Invoke AI tool
   - If success and not dry-run: commit
   - Track results
5. Return summary

### 7. CLI (`cli.py`)

**Purpose**: User interface.

**Key Functions**:
- `app = typer.Typer()` - Main CLI app
- `@app.command()` decorated functions for commands
- Rich progress bars and formatting
- Error display

**Commands**:
```bash
vibe_heal fix <file_path>           # Fix issues in file
  --dry-run                          # Preview without committing
  --max-issues N                     # Limit number of fixes
  --ai-tool {claude,opencode,pi,claude-code}  # Override tool detection (claude-code = alias of claude)
  --verbose                          # Debug logging

vibe_heal config                     # Show current configuration
vibe_heal version                    # Show version
```

**CLI resolves `--ai-tool` through the registry** (`normalize_tool_name`, case-insensitive, alias aware):
```python
@app.command()
def fix(
    file_path: str,
    dry_run: bool = False,
    max_issues: int | None = None,
    ai_tool: str | None = typer.Option(None, callback=_parse_ai_tool_option, help="AI tool to use"),
    verbose: bool = False,
):
    # ...
```

## Data Flow

### Happy Path: Fixing a File

```
1. User runs: vibe_heal fix src/foo.py

2. CLI parses arguments
   ├─> Load configuration
   └─> Create VibeHealOrchestrator

3. Orchestrator.__init__()
   ├─> Initialize components
   └─> _initialize_ai_tool()
       ├─> config.ai_tool is None
       ├─> AIToolFactory.detect_available()
       │   ├─> Try BackendTool("claude").is_available() → True
       │   └─> Return BackendName.CLAUDE
       └─> AIToolFactory.create(BackendName.CLAUDE)
           └─> Return BackendTool instance

4. Orchestrator.fix_file("src/foo.py")
   ├─> GitManager.is_clean() → ✓
   ├─> SonarQubeClient.get_issues_for_file("src/foo.py")
   │   └─> Returns [Issue1(line=50), Issue2(line=30), Issue3(line=10)]
   ├─> IssueProcessor.sort_issues()
   │   └─> Returns [Issue1(line=50), Issue2(line=30), Issue3(line=10)]
   │
   ├─> For Issue1 (line=50):
   │   ├─> AITool.fix_issue(Issue1, "src/foo.py")
   │   │   └─> Returns FixResult(success=True, files_modified=["src/foo.py"])
   │   └─> GitManager.commit_fix(Issue1, ["src/foo.py"], BackendName.CLAUDE)
   │
   ├─> For Issue2 (line=30):
   │   ├─> AITool.fix_issue(Issue2, "src/foo.py")
   │   │   └─> Returns FixResult(success=True, files_modified=["src/foo.py"])
   │   └─> GitManager.commit_fix(Issue2, ["src/foo.py"], BackendName.CLAUDE)
   │
   └─> For Issue3 (line=10):
       ├─> AITool.fix_issue(Issue3, "src/foo.py")
       │   └─> Returns FixResult(success=False, error_message="...")
       └─> Track as failed

5. Return FixSummary(fixed=2, failed=1, skipped=0)

6. CLI displays summary report
```

## Error Handling Strategy

### Validation Errors (Fail Fast)
- Missing configuration → Clear error message, exit
- Git repo not clean → Error message, exit
- File doesn't exist → Error message, exit
- SonarQube auth failure → Error message, exit
- No AI tool available → Error message, exit

### Recoverable Errors (Continue)
- AI tool fails on one issue → Log error, continue to next issue
- Commit fails → Log error, continue to next issue
- Issue has no line number → Skip issue

### Rollback Strategy
- Each fix is a separate commit
- If something goes wrong, the user can run `git reset HEAD~N` to undo N fixes
- In the future: could add a `vibe_heal undo` command

## Configuration Priority

1. Command-line arguments (`--ai-tool` flag)
2. Environment variables
3. `.env.vibeheal` file
4. `.env` file
5. Auto-detection (if ai_tool not specified)

`--env-file <path>` replaces the default `.env.vibeheal` / `.env` search. With it, the order becomes CLI arguments, the given file, then environment variables, so the file takes precedence over environment variables. This mirrors `VibeHealConfig.settings_customise_sources` in `config/models.py`.

## Testing Strategy

### Unit Tests
- Each module has comprehensive unit tests
- Mock external dependencies (SonarQube API, Git, AI tools)
- Use `pytest-mock` and `responses` library

### Integration Tests
- End-to-end tests with real git repos (temporary directories)
- Mock SonarQube API responses
- Mock or stub AI tool responses

### Manual Testing
- Test with real SonarQube instance
- Test with real Claude Code/opencode/Pi
- Test in various git states

## Security Considerations

1. **Credentials**: Never log tokens or passwords
2. **Code Execution**: AI tools execute code - require clean git state
3. **Input Validation**: Validate file paths to prevent directory traversal
4. **API Rate Limiting**: Respect SonarQube API rate limits
5. **Secrets in .env**: Add `.env*` to `.gitignore` (already done in template)

## Performance Considerations

1. **Sequential Processing**: Fix issues one at a time (safety over speed)
2. **HTTP Client**: Use `httpx` with connection pooling
3. **Async Where Possible**: Use async/await for I/O operations
4. **Lazy Loading**: Only initialize components when needed

## Future Architecture Improvements

1. **Plugin System**: Allow custom AI tool implementations via enum extension
2. **Event System**: Emit events for fixes, commits (for monitoring)
3. **Queue System**: For multi-file processing
4. **Caching**: Cache SonarQube responses
5. **State Management**: Track progress across runs
