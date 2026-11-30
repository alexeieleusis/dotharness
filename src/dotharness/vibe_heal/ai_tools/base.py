"""Base classes and types for AI tool integration."""

from abc import ABC, abstractmethod
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING

from dotharness.vibe_heal.ai_tools.models import FixResult

if TYPE_CHECKING:
    from dotharness.vibe_heal.sonarqube.models import SonarQubeIssue, SonarQubeRule, SourceLine


class AIToolType(StrEnum):
    """Supported AI coding tools."""

    CLAUDE_CODE = "claude-code"
    OPENCODE = "opencode"

    @property
    def cli_command(self) -> str:
        """Get the CLI command name for this tool.

        Returns:
            CLI command name
        """
        return self.value

    @property
    def display_name(self) -> str:
        """Get human-readable display name.

        Returns:
            Display name for the tool
        """
        return {
            AIToolType.CLAUDE_CODE: "Claude Code",
            AIToolType.OPENCODE: "OpenCode",
        }[self]


class AITool(ABC):
    """Abstract base class for AI coding tools."""

    tool_type: AIToolType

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

    @property
    def _display_name(self) -> str:
        """Human-readable tool name used in error messages."""
        return self.tool_type.display_name

    @property
    @abstractmethod
    def _not_found_message(self) -> str:
        """Message reported when the tool's CLI is not installed."""

    @abstractmethod
    async def _invoke(self, prompt: str, file_path: str) -> FixResult:
        """Run the tool's CLI with the prompt and return the outcome."""

    def _precheck(self, file_path: str) -> FixResult | None:
        """Return a failure result if the tool is unavailable or the file is missing, else None."""
        if not self.is_available():
            return FixResult(success=False, error_message=self._not_found_message)

        if not Path(file_path).exists():
            return FixResult(success=False, error_message=f"File not found: {file_path}")
        return None

    async def _guarded_fix(self, prompt: str, file_path: str) -> FixResult:
        """Precheck, then invoke the tool, converting any exception into a failed FixResult."""
        precheck_failure = self._precheck(file_path)
        if precheck_failure is not None:
            return precheck_failure

        try:
            return await self._invoke(prompt, file_path)
        except Exception as e:
            return FixResult(success=False, error_message=f"Error invoking {self._display_name}: {e}")
