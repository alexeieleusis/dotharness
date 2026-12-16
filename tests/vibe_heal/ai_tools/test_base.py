"""Tests for AI tool base helpers: name resolution, display names and the registry-built message."""

import pytest
from pytest_mock import MockerFixture

from dotharness import backends
from dotharness.backends import BackendName
from dotharness.backends.pi import PiOptions
from dotharness.vibe_heal.ai_tools.base import (
    TOOL_ALIASES,
    BackendTool,
    display_name,
    no_tool_found_message,
    normalize_tool_name,
    valid_tool_names,
)


class TestToolNames:
    """Tests for the registry-backed tool names."""

    def test_registered_names(self) -> None:
        """The canonical names are the registry names, claude first."""
        assert [str(name) for name in backends.names()][:2] == ["claude", "opencode"]
        assert BackendName.CLAUDE.value == "claude"
        assert BackendName.OPENCODE.value == "opencode"

    def test_display_name(self) -> None:
        """Known backends have human-readable names; unknown ones fall back to the name."""
        assert display_name(BackendName.CLAUDE) == "Claude Code"
        assert display_name(BackendName.OPENCODE) == "OpenCode"
        assert display_name("other") == "other"

    def test_tool_display_name_property(self) -> None:
        """BackendTool.display_name follows its backend."""
        assert BackendTool(BackendName.CLAUDE).display_name == "Claude Code"
        assert BackendTool(BackendName.OPENCODE).display_name == "OpenCode"

    def test_pi_options_disable_session(self) -> None:
        """R-15: vibe_heal runs Pi with no_session=True."""
        assert BackendTool(BackendName.PI)._backend_options() == PiOptions(no_session=True)

    def test_pi_options_carry_model(self) -> None:
        """The model reaches every backend whose options take one, not only opencode."""
        assert BackendTool(BackendName.PI, model="p/m")._backend_options() == PiOptions(model="p/m", no_session=True)

    def test_unknown_backend_has_no_options_profile(self) -> None:
        """A backend without a consumer-owned profile raises instead of silently using defaults."""
        with pytest.raises(ValueError, match="No vibe_heal options profile"):
            BackendTool("other")._backend_options()  # ty: ignore[invalid-argument-type]

    def test_canonical_names(self) -> None:
        """Canonical names resolve to the enum members, case-insensitively."""
        assert normalize_tool_name("claude") == BackendName.CLAUDE
        assert normalize_tool_name("OpenCode") == BackendName.OPENCODE

    def test_claude_code_alias(self) -> None:
        """claude-code is a permanent alias of claude."""
        assert TOOL_ALIASES == {"claude-code": BackendName.CLAUDE}
        assert normalize_tool_name("claude-code") == BackendName.CLAUDE
        assert normalize_tool_name("Claude-Code") == BackendName.CLAUDE

    @pytest.mark.parametrize("value", ["invalid-tool", "ai" + "der", "gem" + "ini", ""])
    def test_invalid_name(self, value: str) -> None:
        """Invalid and removed values raise ValueError listing the valid options."""
        with pytest.raises(ValueError, match="Invalid AI tool") as exc_info:
            normalize_tool_name(value)

        assert "claude" in str(exc_info.value)
        assert "opencode" in str(exc_info.value)

    def test_valid_tool_names_lists_registry_then_aliases(self) -> None:
        """The accepted names are the registry names followed by the aliases."""
        assert valid_tool_names() == [*backends.names(), "claude-code"]

    def test_no_tool_found_message_is_built_from_the_registry(self) -> None:
        """The message names every registered backend."""
        message = no_tool_found_message()

        assert message.startswith("No AI tool found. Please install ")
        for name in backends.names():
            assert display_name(name) in message

    def test_no_tool_found_message_with_one_backend(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """With a single registered backend the message names just that one."""
        monkeypatch.setattr(backends, "names", lambda: (BackendName.CLAUDE,))

        assert no_tool_found_message() == "No AI tool found. Please install Claude Code."


class TestTargetLanguage:
    """BackendTool forwards its language to the launcher."""

    def test_default_is_en(self) -> None:
        assert BackendTool(BackendName.CLAUDE).target_language == "en"

    @pytest.mark.parametrize("language", [None, "es"])
    async def test_invoke_passes_language_to_launch(self, mocker: MockerFixture, language: str | None) -> None:
        result = mocker.Mock(timed_out=False, missing_executable=False, returncode=0, stdout="", stderr="")
        launch = mocker.patch("dotharness.vibe_heal.ai_tools.base.launch", return_value=result)
        tool = (
            BackendTool(BackendName.CLAUDE)
            if language is None
            else BackendTool(BackendName.CLAUDE, target_language=language)
        )
        await tool._invoke("prompt", "a.py")
        assert launch.call_args.kwargs["target_language"] == (language or "en")
        assert launch.call_args.args[1] == "prompt"
