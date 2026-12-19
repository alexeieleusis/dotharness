"""Pure rules of resume: which counters a reset zeroes, what an answers-log entry holds, stopped/parked/cleared checks.

No file access and no clock: callers pass the stop record, ``now`` and any text in.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from dotharness.sisyphus.runrecord import STAGE_COMPLETE, RunRecord
from dotharness.sisyphus.stages import (
    AUTO_RETRY_KEY,
    BUILD_RETRY_KEY,
    BUILD_STAGE,
    INTAKE_STAGE,
    OPEN_PR_STAGE,
    PLAN_STAGE,
    PREWORK_RETRY_KEY,
    PREWORK_STAGE,
    PUSH_STAGE,
    REFACTOR_RETRY_KEY,
    REFACTOR_STAGE,
)
from dotharness.sisyphus.stoprecord import (
    AUTO_RETRY_DELAY_MINUTES,
    AUTO_RETRY_MAX,
    StopRecord,
    is_abandoned,
)

# `sisyphus resume --reset-retries` zeroes exactly these run-record counters for the RECORDED stage of the
# stopped item, and nothing else. Exact key names, no prefix matching. `branch-created` is a marker that
# Sisyphus made the branch (the push guard relies on it), not a retry counter: it is never listed here.
# `plan:leaf-limit` is also left alone: it is a "leaves already planned" marker that stops a C6 resume from
# re-planning (and overwriting the leaves), not a budget. `auto-retry` is the C8 auto-resume budget; it belongs
# to whichever stage the item stopped at. Stages without their own counter reset only `auto-retry`.
RESET_KEYS: dict[str, tuple[str, ...]] = {
    INTAKE_STAGE: (AUTO_RETRY_KEY,),
    PLAN_STAGE: (AUTO_RETRY_KEY,),
    PREWORK_STAGE: (PREWORK_RETRY_KEY, AUTO_RETRY_KEY),
    BUILD_STAGE: (BUILD_RETRY_KEY, AUTO_RETRY_KEY),
    REFACTOR_STAGE: (REFACTOR_RETRY_KEY, AUTO_RETRY_KEY),
    PUSH_STAGE: (AUTO_RETRY_KEY,),
    OPEN_PR_STAGE: (AUTO_RETRY_KEY,),
}


def reset_keys_for(stage: str | None) -> tuple[str, ...]:
    """The counters ``--reset-retries`` zeroes for ``stage`` (empty for no or an unknown stage)."""
    return RESET_KEYS.get(stage or "", ())


def answer_log_entry(item: str, answer: str, stop: StopRecord | None, answered_at: str) -> dict[str, Any]:
    """One answers-log entry: the answer plus what the stop record says it answered (never raises)."""
    questions: Any = () if stop is None else stop.questions
    if isinstance(questions, str):
        # DESIGN DECISION (OD-1): a bare string (legacy or hand-written sidecar) is NOT split; it becomes
        # one question, and an empty string becomes none.
        questions = [questions] if questions else []
    return {
        "item": item,
        "checkpoint": stop.checkpoint if stop else None,
        "stage": stop.stage if stop else None,
        "stage_status": stop.stage_status if stop else None,
        "leaf": getattr(stop, "leaf", None),
        "questions": list(questions or ()),
        "detail": stop.detail if stop else None,
        "stopped_at": stop.stopped_at if stop else None,
        "answer": answer.strip(),
        "answered_at": answered_at,
    }


def is_stopped(rec: RunRecord, stop: StopRecord | None) -> bool:
    """Stopped at a checkpoint or on an error. An abandoned item is not stopped: nothing resumes it."""
    if is_abandoned(stop):
        return False
    return rec.checkpoint is not None or stop is not None


def is_parked(rec: RunRecord, stop: StopRecord | None) -> bool:
    """A clean intake left this record: intake complete, no checkpoint, no stop record, not abandoned.

    ``resume`` continues it from the plan stage. A hard-killed record (stage in progress) is not parked.
    """
    return (
        not is_abandoned(stop)
        and rec.stage == INTAKE_STAGE
        and rec.stage_status == STAGE_COMPLETE
        and rec.checkpoint is None
        and stop is None
    )


def stopped_at(rec: RunRecord, stop: StopRecord | None) -> datetime:
    """When the item stopped: the stop record's time, else the record's last update, else the minimum.

    Timezone-naive timestamps are read as UTC so callers can always compare against an aware clock.
    """
    for text in (stop.stopped_at if stop else "", rec.updated_at):
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            continue
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    return datetime.min.replace(tzinfo=UTC)


def retry_delay_passed(rec: RunRecord, stop: StopRecord | None, now: datetime) -> bool:
    """C8: the auto-retry budget is not spent and the bounded delay since the stop has passed."""
    if rec.retries.get(AUTO_RETRY_KEY, 0) >= AUTO_RETRY_MAX:
        return False
    return now - stopped_at(rec, stop) >= timedelta(minutes=AUTO_RETRY_DELAY_MINUTES)
