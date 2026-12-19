"""Domain tests for the pure resume rules (no files, no clock)."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from dotharness.sisyphus.resume_rules import (
    answer_log_entry,
    is_parked,
    is_stopped,
    reset_keys_for,
    retry_delay_passed,
    stopped_at,
)
from dotharness.sisyphus.stages import AUTO_RETRY_KEY, BUILD_RETRY_KEY, BUILD_STAGE
from dotharness.sisyphus.stoprecord import AUTO_RETRY_DELAY_MINUTES, AUTO_RETRY_MAX

NOW = datetime(2026, 1, 1, 12, tzinfo=UTC)


def _rec(**kw: Any) -> Any:
    base: dict[str, Any] = {
        "stage": None,
        "stage_status": None,
        "checkpoint": None,
        "updated_at": NOW.isoformat(),
        "retries": {},
    }
    return SimpleNamespace(**{**base, **kw})


def _stop(**kw: Any) -> Any:
    base: dict[str, Any] = {
        "kind": "checkpoint",
        "stage": "build",
        "stage_status": "stopped",
        "checkpoint": "C2",
        "questions": ("q1",),
        "detail": "d",
        "stopped_at": NOW.isoformat(),
        "leaf": "L1",
    }
    base["abandoned"] = kw.get("kind", base["kind"]) == "abandoned"
    return SimpleNamespace(**{**base, **kw})


def test_reset_keys_known_and_unknown_stage() -> None:
    assert reset_keys_for(BUILD_STAGE) == (BUILD_RETRY_KEY, AUTO_RETRY_KEY)
    assert reset_keys_for("nope") == ()
    assert reset_keys_for(None) == ()


def test_answer_entry_without_stop_record() -> None:
    entry = answer_log_entry("it", "  a \n", None, "t")
    assert entry == {
        "item": "it",
        "checkpoint": None,
        "stage": None,
        "stage_status": None,
        "leaf": None,
        "questions": [],
        "detail": None,
        "stopped_at": None,
        "answer": "a",
        "answered_at": "t",
    }


def test_answer_entry_bare_string_question_is_one_question() -> None:
    assert answer_log_entry("it", "a", _stop(questions="one, two"), "t")["questions"] == ["one, two"]
    assert answer_log_entry("it", "a", _stop(questions=""), "t")["questions"] == []


def test_answer_entry_copies_stop_fields() -> None:
    entry = answer_log_entry("it", "a", _stop(), "t")
    assert (entry["checkpoint"], entry["leaf"], entry["questions"]) == ("C2", "L1", ["q1"])


def test_is_stopped_and_is_parked() -> None:
    assert is_stopped(_rec(checkpoint="C2"), None)
    assert is_stopped(_rec(), _stop(kind="error"))
    assert not is_stopped(_rec(), None)
    assert not is_stopped(_rec(checkpoint="C2"), _stop(kind="abandoned"))
    parked = _rec(stage="intake", stage_status="complete")
    assert is_parked(parked, None)
    assert not is_parked(parked, _stop())
    assert not is_parked(_rec(stage="intake", stage_status="in-progress"), None)


def test_stopped_at_falls_back_to_record_then_minimum() -> None:
    assert stopped_at(_rec(), _stop()) == NOW
    assert stopped_at(_rec(), None) == NOW
    assert stopped_at(_rec(), _stop(stopped_at="bad")) == NOW
    assert stopped_at(_rec(), _stop(stopped_at="")) == NOW
    assert stopped_at(_rec(updated_at="bad"), _stop(stopped_at="bad")) == datetime.min.replace(tzinfo=UTC)


def test_retry_delay_and_budget() -> None:
    delay = timedelta(minutes=AUTO_RETRY_DELAY_MINUTES)
    assert retry_delay_passed(_rec(), _stop(), NOW + delay)
    assert not retry_delay_passed(_rec(), _stop(), NOW + delay - timedelta(seconds=1))
    spent = _rec(retries={AUTO_RETRY_KEY: AUTO_RETRY_MAX})
    assert not retry_delay_passed(spent, _stop(), NOW + delay)


def test_naive_timestamp_is_read_as_utc() -> None:
    naive = _stop(stopped_at="2026-01-01T12:00:00")
    assert stopped_at(_rec(), naive) == NOW
    delay = timedelta(minutes=AUTO_RETRY_DELAY_MINUTES)
    assert retry_delay_passed(_rec(), naive, NOW + delay)
