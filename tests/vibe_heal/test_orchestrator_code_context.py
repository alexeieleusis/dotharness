"""Tests for the pure code-context selection helper in the orchestrator."""

from types import SimpleNamespace

from dotharness.vibe_heal.orchestrator import select_code_context


def _lines(n: int) -> list:
    return [SimpleNamespace(line=i) for i in range(1, n + 1)]


def test_window_is_inclusive_on_both_sides() -> None:
    assert [x.line for x in select_code_context(_lines(20), 10, 2)] == [8, 9, 10, 11, 12]


def test_window_clamped_at_start() -> None:
    assert [x.line for x in select_code_context(_lines(20), 2, 5)] == [1, 2, 3, 4, 5, 6, 7]


def test_window_clamped_at_end_of_file() -> None:
    assert [x.line for x in select_code_context(_lines(5), 5, 2)] == [3, 4, 5]


def test_no_overlap_returns_empty() -> None:
    assert select_code_context(_lines(5), 50, 2) == []
