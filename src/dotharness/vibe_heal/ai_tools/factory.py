"""Factory for creating AI tool instances."""

from typing import TYPE_CHECKING

from dotharness import backends
from dotharness.backends import BackendName
from dotharness.vibe_heal.ai_tools.base import AITool, BackendTool, normalize_tool_name

if TYPE_CHECKING:
    from dotharness.vibe_heal.config import VibeHealConfig


class AIToolFactory:
    """Factory for creating AI tool instances from the backend registry."""

    @staticmethod
    def create(tool_type: str, config: "VibeHealConfig | None" = None) -> AITool:
        """Create an AI tool instance for a backend name (aliases such as ``claude-code`` are accepted).

        Args:
            tool_type: Name of the AI tool to create
            config: Optional configuration for tool-specific settings

        Returns:
            AI tool instance

        Raises:
            ValueError: If tool type is not supported
        """
        name = normalize_tool_name(tool_type)
        if config is None:
            return BackendTool(name)
        return BackendTool(name, target_language=config.target_language)

    @staticmethod
    def detect_available() -> BackendName | None:
        """Auto-detect first available AI tool.

        Tries the registered backends in registration order (Claude, then opencode, then any later backend).

        Returns:
            Name of the first available tool, or None if none found
        """
        for tool_type in backends.names():
            if AIToolFactory.create(tool_type).is_available():
                return tool_type

        return None
