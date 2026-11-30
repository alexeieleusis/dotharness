"""Base classes and types for AI tool integration."""

import shutil
from abc import ABC, abstractmethod
from pathlib import Path
from typing import TYPE_CHECKING

from dotharness import backends
from dotharness.ai_backend import BackendOptions, ClaudeOptions, OpencodeOptions, PiOptions, launch
from dotharness.backends import BackendName
from dotharness.vibe_heal.ai_tools.claude_code import CLAUDE_TIMEOUT_SECONDS, parse_modified_files
from dotharness.vibe_heal.ai_tools.models import FixResult

if TYPE_CHECKING:
    from dotharness.vibe_heal.sonarqube.models import SonarQubeIssue, SonarQubeRule, SourceLine

# Decision D-6: one timeout for every backend, enforced by the shared launcher (which kills the process group).
DEFAULT_TIMEOUT_SECONDS = CLAUDE_TIMEOUT_SECONDS

# Names accepted in config and ``--ai-tool`` besides the registry names. ``claude-code`` is the pre-registry spelling
# of ``claude`` and stays accepted permanently (decision D-9).
TOOL_ALIASES: dict[str, BackendName] = {"claude-code": BackendName.CLAUDE}

_DISPLAY_NAMES: dict[str, str] = {
    BackendName.CLAUDE: "Claude Code",
    BackendName.OPENCODE: "OpenCode",
    BackendName.PI: "Pi",
}


def display_name(name: str) -> str:
    """Human-readable name of a backend; the registry name itself when none is known."""
    return _DISPLAY_NAMES.get(name, name)


def normalize_tool_name(value: str) -> BackendName:
    """Resolve a user-supplied tool name (case-insensitive, alias aware) to a registered backend name.

    Raises:
        ValueError: If the name is neither a registered backend nor an alias; the message lists the valid names.
    """
    key = value.strip().lower()
    key = TOOL_ALIASES.get(key, key)
    if key in backends.names():
        return BackendName(key)
    msg = f"Invalid AI tool: {value}. Valid options: {valid_tool_names()}"
    raise ValueError(msg)


def valid_tool_names() -> list[str]:
    """Names accepted for an AI tool: the registered backends, then the aliases."""
    return [*backends.names(), *TOOL_ALIASES]


def no_tool_found_message() -> str:
    """The "nothing installed" message, naming every registered backend."""
    names = [display_name(name) for name in backends.names()]
    return (
        f"No AI tool found. Please install {', '.join(names[:-1])} or {names[-1]}."
        if len(names) > 1
        else (f"No AI tool found. Please install {names[0]}.")
    )


class AITool(ABC):
    """Abstract base class for AI coding tools."""

    tool_type: BackendName

    @property
    def display_name(self) -> str:
        """Human-readable name of this tool."""
        return display_name(self.tool_type)

    @abstractmethod
    def is_available(self) -> bool:
        """Check if the tool is installed and accessible.

        Returns:
            True if tool is available, False otherwise
        """

    @abstractmethod
    async def fix_issue(
        self,
        issue: "SonarQubeIssue",
        file_path: str,
        rule: "SonarQubeRule | None" = None,
        code_context: "list[SourceLine] | None" = None,
        external_docs: "list[str] | None" = None,
    ) -> FixResult:
        """Attempt to fix a SonarQube issue.

        Args:
            issue: The SonarQube issue to fix
            file_path: Path to the file containing the issue
            rule: Detailed rule information (optional)
            code_context: Source code lines around the issue (optional)
            external_docs: Documentation fetched from URLs in the issue message (optional)

        Returns:
            Result of the fix attempt
        """

    @abstractmethod
    async def fix_duplication(
        self,
        prompt: str,
        file_path: str,
    ) -> FixResult:
        """Attempt to fix code duplication.

        Args:
            prompt: Detailed prompt describing the duplication
            file_path: Path to the file containing the duplication

        Returns:
            Result of the fix attempt
        """


class BackendTool(AITool):
    """The one AI tool: runs any registered backend through ``ai_backend.launch``.

    Results follow the launcher convention: a non-zero exit, a timeout or a missing executable become a failed
    ``FixResult``, never an exception.
    """

    def __init__(
        self,
        tool_type: BackendName,
        timeout: int = DEFAULT_TIMEOUT_SECONDS,
        model: str | None = None,
    ) -> None:
        """Initialize the tool.

        Args:
            tool_type: Registered backend to run
            timeout: Timeout in seconds for AI operations (default: 1200, decision D-6)
            model: Model for backends that take one (opencode, provider/model format)
        """
        self.tool_type = tool_type
        self.timeout = timeout
        self.model = model

    @property
    def _executable(self) -> str:
        return backends.get(self.tool_type).executable

    @property
    def _not_found_message(self) -> str:
        return f"{self.display_name} CLI not found. Please install {self.display_name} first."

    def is_available(self) -> bool:
        """Return whether the backend's executable is on ``PATH``."""
        return shutil.which(self._executable) is not None

    async def fix_issue(
        self,
        issue: "SonarQubeIssue",
        file_path: str,
        rule: "SonarQubeRule | None" = None,
        code_context: "list[SourceLine] | None" = None,
        external_docs: "list[str] | None" = None,
    ) -> FixResult:
        """Fix an issue using the backend.

        Args:
            issue: The SonarQube issue to fix
            file_path: Path to the file containing the issue
            rule: Detailed rule information (optional)
            code_context: Source code lines around the issue (optional)
            external_docs: Documentation fetched from URLs in the issue message (optional)

        Returns:
            Result of the fix attempt
        """
        # Import here to avoid circular dependency
        from dotharness.vibe_heal.ai_tools.prompts import create_fix_prompt

        prompt = create_fix_prompt(issue, file_path, rule=rule, code_context=code_context, external_docs=external_docs)

        return await self._guarded_fix(prompt, file_path)

    async def fix_duplication(
        self,
        prompt: str,
        file_path: str,
    ) -> FixResult:
        """Fix code duplication using the backend.

        Args:
            prompt: Detailed prompt describing the duplication
            file_path: Path to the file containing the duplication

        Returns:
            Result of the fix attempt
        """
        return await self._guarded_fix(prompt, file_path)

    def _precheck(self, file_path: str) -> FixResult | None:
        """Return a failure result if the CLI is unavailable or the file is missing, else None."""
        if not self.is_available():
            return FixResult(success=False, error_message=self._not_found_message)

        if not Path(file_path).exists():
            return FixResult(success=False, error_message=f"File not found: {file_path}")
        return None

    async def _guarded_fix(self, prompt: str, file_path: str) -> FixResult:
        """Precheck, then invoke the backend, converting any exception into a failed FixResult."""
        precheck_failure = self._precheck(file_path)
        if precheck_failure is not None:
            return precheck_failure

        try:
            return await self._invoke(prompt, file_path)
        except Exception as e:
            return FixResult(success=False, error_message=f"Error invoking {self.display_name}: {e}")

    def _backend_options(self) -> BackendOptions:
        """Per-backend launcher options. vibe_heal runs every backend unrestricted (no tool or permission limits)."""
        if self.tool_type == BackendName.CLAUDE:
            return ClaudeOptions(skip_permissions=True, print_flag="--print", output_format="json")
        if self.tool_type == BackendName.OPENCODE:
            return OpencodeOptions(model=self.model)
        if self.tool_type == BackendName.PI:
            return PiOptions(
                no_session=True
            )  # R-15: every Pi profile sets no_session; the dataclass default stays False
        msg = f"No vibe_heal options profile for backend {self.tool_type!r}"
        raise ValueError(msg)

    def _parse_modified_files(self, stdout: str, file_path: str) -> list[str]:
        """Files the run modified: Claude reports them in its JSON output, other backends are assumed to edit one."""
        if self.tool_type == BackendName.CLAUDE:
            return parse_modified_files(stdout, file_path)
        return [file_path]

    async def _invoke(self, prompt: str, file_path: str) -> FixResult:
        """Run the backend and map its result to a FixResult."""
        result = await launch(
            self._executable,
            prompt,
            cwd=Path.cwd(),
            timeout=self.timeout,
            backend_options=self._backend_options(),
        )
        if result.timed_out:
            return FixResult(
                success=False,
                error_message=f"{self.display_name} timed out after {self.timeout} seconds",
                ai_response=result.stdout,
            )
        if result.not_found:
            return FixResult(success=False, error_message=self._not_found_message)
        if result.returncode == 0:
            return FixResult(
                success=True,
                files_modified=self._parse_modified_files(result.stdout, file_path),
                ai_response=result.stdout,
            )
        return FixResult(
            success=False,
            error_message=f"{self.display_name} failed with exit code {result.returncode}: {result.stderr}",
            ai_response=result.stdout,
        )
