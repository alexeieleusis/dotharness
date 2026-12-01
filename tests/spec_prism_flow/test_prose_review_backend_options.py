from __future__ import annotations

from pathlib import Path

from dotharness.backends.claude import ClaudeOptions
from dotharness.backends.opencode import OpencodeOptions
from dotharness.spec_prism_flow.prose_review import _backend_options


def test_opencode_backend_options(tmp_path: Path) -> None:
    assert _backend_options("opencode", tmp_path) == OpencodeOptions(standalone=True, opencode_dir=tmp_path)


def test_other_backend_uses_claude_options(tmp_path: Path) -> None:
    assert _backend_options("claude", tmp_path) == ClaudeOptions(skip_permissions=True, disable_slash_commands=True)
