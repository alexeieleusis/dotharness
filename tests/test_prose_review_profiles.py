from pathlib import Path

from dotharness.backends import BackendName
from dotharness.backends.claude import ClaudeBackend
from dotharness.spec_prism_flow.prose_review import NO_TOOLS_PROFILES, READ_ONLY_PROFILES

_DENY = ["--disallowedTools", "Bash,Write,Edit,WebFetch"]


def test_claude_no_tools_profile_argv_removes_every_tool() -> None:
    options = NO_TOOLS_PROFILES[BackendName.CLAUDE](Path("."))
    cmd = ClaudeBackend().build_command("P", options)  # type: ignore[arg-type]
    assert cmd[cmd.index("--tools") : cmd.index("--tools") + 2] == ["--tools", ""]
    assert "--permission-mode" in cmd and cmd[cmd.index("--permission-mode") + 1] == "default"
    assert _DENY[0] in cmd and "--dangerously-skip-permissions" not in cmd


def test_claude_read_only_profile_argv_limits_to_read_tools() -> None:
    options = READ_ONLY_PROFILES[BackendName.CLAUDE](Path("."))
    cmd = ClaudeBackend().build_command("P", options)  # type: ignore[arg-type]
    assert cmd[cmd.index("--tools") + 1] == "Read,Grep,Glob"
    assert "--allowedTools" not in cmd and "--dangerously-skip-permissions" not in cmd
    assert cmd[cmd.index("--disallowedTools") + 1] == "Bash,Write,Edit,WebFetch"
