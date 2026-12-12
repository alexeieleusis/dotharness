from __future__ import annotations

from pathlib import Path

from dotharness.sisyphus.digest_contracts import (
    DeclinedEntry,
    DigestReport,
    DoneEntry,
    NeedsYou,
    StageTiming,
)
from dotharness.sisyphus.digest_rules import (
    DEFAULT_CHECKPOINT_QUESTION,
    abandoned_line,
    assemble_digest,
    bullets,
    cost_lines,
    declined_lines,
    describe_reset,
    done_lines,
    elapsed,
    indent_block,
    limit_lines,
    needs_from_checkpoint,
    needs_from_stop,
    needs_line,
    numbered,
    stage_desc,
)
from dotharness.sisyphus.runrecord import RunRecord
from dotharness.sisyphus.stoprecord import StopRecord


def _rec(tmp_path: Path, **kw: object) -> RunRecord:
    rec = RunRecord(tmp_path, "ENG-1", None, None, None, "2026-01-01T00:00:00+00:00", "2026-01-01T00:01:30+00:00", {})
    for k, v in kw.items():
        setattr(rec, k, v)
    return rec


def _stop(checkpoint: str | None, abandoned_kind: str = "stop") -> StopRecord:
    return StopRecord("ENG-1", abandoned_kind, "build", "failed", checkpoint, (), "boom", "do it", "resume x", "T")


def test_indent_block_keeps_blank_lines_empty() -> None:
    assert indent_block("a\n\nb\n", 2) == ["  a", "", "  b"]


def test_numbered_and_bullets_say_none_when_empty() -> None:
    assert numbered([]) == ["None"]
    assert bullets([]) == ["None"]
    assert numbered(["a\nb", "c"]) == ["1. a", "   b", "2. c"]
    assert bullets(["a"]) == ["- a"]


def test_stage_desc(tmp_path: Path) -> None:
    assert stage_desc(_rec(tmp_path)) == "no stage reached"
    assert stage_desc(_rec(tmp_path, stage="build")) == "build (unknown)"
    assert stage_desc(_rec(tmp_path, stage="build", stage_status="complete")) == "build (complete)"


def test_needs_line_plain_and_with_text() -> None:
    n = NeedsYou("ENG-1", "C3", "Q?", "act", "cmd")
    assert needs_line(n) == "[C3] ENG-1: Q? Action: act Resume: `cmd`"
    n = NeedsYou("ENG-1", "", "Q?", "act", "cmd", "t1\nt2\n", "rec.md")
    assert needs_line(n) == "ENG-1: Q?\nt1\nt2\nAction: act\nResume: `cmd`\nStop record: `rec.md`"


def test_needs_from_stop_variants() -> None:
    assert "unexpected error" in needs_from_stop(_stop(None)).question
    assert needs_from_stop(_stop("C9")).question == f"{DEFAULT_CHECKPOINT_QUESTION} Detail: boom"
    with_text = needs_from_stop(_stop("C3"), "text", "r")
    assert "Detail" not in with_text.question
    assert (with_text.text, with_text.record) == ("text", "r")


def test_needs_from_checkpoint_names_stage(tmp_path: Path) -> None:
    n = needs_from_checkpoint(_rec(tmp_path, stage="build"), "C9")
    assert n.question == f"{DEFAULT_CHECKPOINT_QUESTION} Stage reached: build (unknown)."


def test_abandoned_line(tmp_path: Path) -> None:
    line = abandoned_line(_rec(tmp_path), _stop(None))
    assert line.startswith("Abandoned: ENG-1 on T (stage no stage reached).")
    assert line.endswith("Re-enable: `resume x`")


def test_describe_reset() -> None:
    event: dict[str, object] = {"stage": "build", "at": "T", "keys": {"a": {"from": 2, "to": 0}, "b": "x"}}
    assert describe_reset("ENG-1", event) == "Retry reset: ENG-1 at stage build on T: a 2->0"
    assert describe_reset("ENG-1", {"at": "T"}) == "Retry reset: ENG-1 at stage none on T: no counters to reset"


def test_done_and_declined_lines() -> None:
    report = DigestReport(done=(DoneEntry("a", ("e1", "e2")), DoneEntry("b")), declined=(DeclinedEntry("c", "why"),))
    assert done_lines(report) == ["a (evidence: e1; e2)", "b (evidence: no evidence supplied)"]
    assert declined_lines(report) == ["c (why: why)"]


def test_limit_lines_add_c6_records(tmp_path: Path) -> None:
    rec = _rec(tmp_path, checkpoint="C6", stage="build")
    assert limit_lines([rec], DigestReport(limits_hit=("x",))) == [
        "x",
        "ENG-1: checkpoint C6 raised at stage build (unknown)",
    ]


def test_elapsed(tmp_path: Path) -> None:
    assert elapsed(_rec(tmp_path)) == "90s"
    assert elapsed(_rec(tmp_path, updated_at="2025-01-01T00:00:00+00:00")) == "0s"
    assert elapsed(_rec(tmp_path, started_at="nope")) == "unknown"


def test_cost_lines(tmp_path: Path) -> None:
    report = DigestReport(timings=(StageTiming("ENG-1", "build", 12.4, 5), StageTiming("ENG-1", "pr", 1.0)))
    assert cost_lines([_rec(tmp_path)], report) == [
        "ENG-1: stage reached no stage reached; wall-clock 90s since start",
        "ENG-1 / build: 12s, 5 tokens",
        "ENG-1 / pr: 1s, tokens not reported",
    ]


def test_assemble_digest_orders_sections_and_merges_deviations(tmp_path: Path) -> None:
    text = assemble_digest(["need"], ["gone"], [], DigestReport(deviations=("dev",)))
    headings = [line for line in text.splitlines() if line.startswith("## ")]
    assert headings == [
        "## Needs you",
        "## Done",
        "## Declined",
        "## Deviations",
        "## Limits hit",
        "## Cost and time",
    ]
    assert "1. need" in text
    assert "- dev\n- gone" in text
