"""Tests for AI tool factory."""

import pytest
from pytest_mock import MockerFixture

from dotharness.backends import BackendName
from dotharness.vibe_heal.ai_tools import AIToolFactory, BackendTool


class TestAIToolFactory:
    """Tests for AIToolFactory."""

    def test_create_claude_code_tool(self) -> None:
        """Test creating Claude Code tool."""
        tool = AIToolFactory.create(BackendName.CLAUDE)

        assert isinstance(tool, BackendTool)
        assert tool.tool_type == BackendName.CLAUDE

    def test_create_opencode_tool(self) -> None:
        """Test creating OpenCode tool."""
        tool = AIToolFactory.create(BackendName.OPENCODE)

        assert isinstance(tool, BackendTool)
        assert tool.tool_type == BackendName.OPENCODE

    @pytest.mark.parametrize("alias", ["claude-code", "Claude-Code"])
    def test_create_accepts_claude_code_alias(self, alias: str) -> None:
        """The permanent claude-code alias creates the claude tool."""
        assert AIToolFactory.create(alias).tool_type == BackendName.CLAUDE

    def test_create_rejects_unknown_tool(self) -> None:
        """An unknown name raises ValueError naming the valid options."""
        with pytest.raises(ValueError, match=r"Invalid AI tool: nope.*claude"):
            AIToolFactory.create("nope")

    def test_detect_available_when_claude_exists(self, mocker: MockerFixture) -> None:
        """Test auto-detection when Claude is available."""
        # Mock shutil.which to return Claude path
        mocker.patch("shutil.which", return_value="/usr/local/bin/claude")

        detected = AIToolFactory.detect_available()

        assert detected == BackendName.CLAUDE

    def test_detect_available_when_only_opencode_exists(self, mocker: MockerFixture) -> None:
        """Test auto-detection falls back to opencode when claude is missing."""

        def which_mock(cmd: str) -> str | None:
            return "/usr/local/bin/opencode" if cmd == "opencode" else None

        mocker.patch("shutil.which", side_effect=which_mock)

        assert AIToolFactory.detect_available() == BackendName.OPENCODE

    def test_detect_prefers_claude_over_opencode(self, mocker: MockerFixture) -> None:
        """Test auto-detection order: claude-code, then opencode."""
        mocker.patch("shutil.which", return_value="/usr/local/bin/any")

        assert AIToolFactory.detect_available() == BackendName.CLAUDE

    def test_detect_available_when_no_tools(self, mocker: MockerFixture) -> None:
        """Test auto-detection when no tools available."""
        # Mock shutil.which to return None (tool not found)
        mocker.patch("shutil.which", return_value=None)

        detected = AIToolFactory.detect_available()

        assert detected is None

    def test_factory_returns_new_instances(self) -> None:
        """Test that factory creates new instances each time."""
        tool1 = AIToolFactory.create(BackendName.CLAUDE)
        tool2 = AIToolFactory.create(BackendName.CLAUDE)

        assert tool1 is not tool2
        assert isinstance(tool1, BackendTool)
        assert isinstance(tool2, BackendTool)


class TestFactoryTargetLanguage:
    """The factory hands the configured language to the tool."""

    @pytest.mark.parametrize("language", ["en", "es"])
    def test_create_with_config_uses_its_language(self, mocker: MockerFixture, language: str) -> None:
        config = mocker.Mock(target_language=language)
        tool = AIToolFactory.create(BackendName.CLAUDE, config)
        assert isinstance(tool, BackendTool)
        assert tool.target_language == language

    def test_create_without_config_defaults_to_en(self) -> None:
        tool = AIToolFactory.create(BackendName.CLAUDE)
        assert isinstance(tool, BackendTool)
        assert tool.target_language == "en"
