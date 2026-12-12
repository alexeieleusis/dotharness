"""Pure rules behind ``sisyphus status`` text (extracted from ``cli``)."""

from types import SimpleNamespace

from dotharness.sisyphus.cli_status_rules import _auto_resume_how, _format_need_lines
from dotharness.sisyphus.digest import NeedsYou


def test_how_is_explicit_without_checkpoint() -> None:
    assert _auto_resume_how(None, SimpleNamespace(clears_by="brief")) == "explicit"


def test_how_prefers_the_stop_record() -> None:
    assert _auto_resume_how("C2", SimpleNamespace(clears_by="retry")) == "retry"


def test_how_falls_back_to_the_checkpoint_default_then_explicit() -> None:
    assert _auto_resume_how("C2", None) == "answer"
    assert _auto_resume_how("C9", None) == "explicit"


def test_need_lines_explicit_has_no_cleared_suffix() -> None:
    need = NeedsYou("#1", "C5", "Why?")
    assert _format_need_lines(need, "run it", "explicit", False) == [
        "  question: Why?",
        "  resume: run it",
        "  auto-resume: explicit",
    ]


def test_need_lines_show_action_text_and_cleared_state() -> None:
    need = NeedsYou("#1", "C2", "Why?", action="do x", text="a\nb")
    lines = _format_need_lines(need, "r", "answer", True)
    assert lines[0] == "  question: Why?"
    assert "  action: do x" in lines
    assert lines[-2:] == ["  resume: r", "  auto-resume: answer (cleared now: yes)"]
    assert _format_need_lines(need, "r", "answer", False)[-1].endswith("(cleared now: no)")
