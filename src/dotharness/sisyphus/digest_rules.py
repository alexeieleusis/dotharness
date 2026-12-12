"""Pure digest rules: wording of checkpoint questions and the line/section formatting (no I/O)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

from dotharness.sisyphus.digest_contracts import DigestReport, NeedsYou
from dotharness.sisyphus.rails import Checkpoint
from dotharness.sisyphus.runrecord import RunRecord
from dotharness.sisyphus.stoprecord import StopRecord

SECTIONS = ("Needs you", "Done", "Declined", "Deviations", "Limits hit", "Cost and time")

CHECKPOINT_QUESTIONS: dict[str, str] = {
    Checkpoint.C1.value: "The brief has open decisions that block the requirements doc. Answer them in the brief, then resume.",
    Checkpoint.C2.value: "OPEN_QUESTIONS.md has unresolved entries after draft-overview. Answer them, then resume.",
    Checkpoint.C3.value: "A leaf reported an open question. Answer it, then resume.",
    Checkpoint.C4.value: "A leaf reported a deviation that may change a later leaf (or the sub-agent could not tell). Accept it or redirect the later leaves?",
    Checkpoint.C5.value: "A leaf exhausted its retry cycles or violated its scope. Fix the cause by hand, or change the leaf?",
    Checkpoint.C6.value: "A hard run limit was hit. Raise the limit or accept the partial result?",
    Checkpoint.C7.value: "The PR branch cannot be updated without a rebase or force-push. Rebase it by hand?",
    Checkpoint.C8.value: "A code host or Linear call failed in a way the agent could not recover from. Fix access (auth, network), then resume?",
}

DEFAULT_CHECKPOINT_QUESTION = "The run stopped at this checkpoint. How should it proceed?"
ERROR_QUESTION = "The run stopped on an unexpected error. Can you fix the cause shown below?"


def indent_block(text: str, width: int) -> list[str]:
    """Lines of ``text`` indented by ``width`` spaces; blank lines stay empty (no trailing whitespace)."""
    pad = " " * width
    return [f"{pad}{line}" if line.strip() else "" for line in text.strip("\n").splitlines()]


def numbered(lines: Sequence[str]) -> list[str]:
    """One Markdown numbered entry per item; continuation lines are indented to the width of ``"<n>. "``."""
    out: list[str] = []
    for i, entry in enumerate(lines, start=1):
        first, *rest = entry.split("\n")
        marker = f"{i}. "
        out.append(f"{marker}{first}")
        out.extend(indent_block("\n".join(rest), len(marker)) if rest else [])
    return out or ["None"]


def bullets(lines: Sequence[str]) -> list[str]:
    return [f"- {line}" for line in lines] or ["None"]


def stage_desc(rec: RunRecord) -> str:
    if rec.stage is None:
        return "no stage reached"
    return f"{rec.stage} ({rec.stage_status or 'unknown'})"


def needs_from_stop(stop: StopRecord, text: str = "", record: str = "") -> NeedsYou:
    """Render a stop record as a Needs-you entry: question, the action to take and the resume command.

    With ``text`` (the restructured stop text) the question carries no raw detail; the text is shown instead.
    """
    if text.strip() and stop.checkpoint is not None:
        base = CHECKPOINT_QUESTIONS.get(stop.checkpoint, DEFAULT_CHECKPOINT_QUESTION)
        return NeedsYou(stop.item, stop.label, base, stop.action, stop.resume_command, text, record)
    if stop.checkpoint is None:
        question = f"{ERROR_QUESTION} Detail: {stop.detail}"
    else:
        base = CHECKPOINT_QUESTIONS.get(stop.checkpoint, DEFAULT_CHECKPOINT_QUESTION)
        question = f"{base} Detail: {stop.detail}"
    return NeedsYou(stop.item, stop.label, question, stop.action, stop.resume_command)


def needs_from_checkpoint(rec: RunRecord, checkpoint: str) -> NeedsYou:
    """Built-in Needs-you entry for a run record that stopped at ``checkpoint`` with no usable stop record."""
    question = CHECKPOINT_QUESTIONS.get(checkpoint, DEFAULT_CHECKPOINT_QUESTION)
    return NeedsYou(rec.item, checkpoint, f"{question} Stage reached: {stage_desc(rec)}.")


def needs_head(n: NeedsYou) -> str:
    """``[CHECKPOINT] ITEM: question``; an entry with no checkpoint (a parked record) omits the brackets."""
    prefix = f"[{n.checkpoint}] " if n.checkpoint else ""
    return f"{prefix}{n.item}: {n.question}"


def needs_line(n: NeedsYou) -> str:
    """One entry; with a restructured text it spans several lines (joined by ``\\n``, indented by ``numbered``)."""
    if n.text.strip():
        parts = [needs_head(n), *n.text.strip("\n").splitlines()]
        if n.action:
            parts.append(f"Action: {n.action}")
        if n.resume:
            parts.append(f"Resume: `{n.resume}`")
        if n.record:
            parts.append(f"Stop record: `{n.record}`")
        return "\n".join(parts)
    line = needs_head(n)
    if n.action:
        line += f" Action: {n.action}"
    if n.resume:
        line += f" Resume: `{n.resume}`"
    return line


def abandoned_line(rec: RunRecord, stop: StopRecord) -> str:
    """Short note for an abandoned item (not "Needs you": nothing is waiting on the user)."""
    return (
        f"Abandoned: {rec.item} on {stop.stopped_at} (stage {stage_desc(rec)}). Not picked or resumed again; "
        f"branch and any PR left as they are. Re-enable: `{stop.resume_command}`"
    )


def describe_reset(item: str, event: dict[str, object]) -> str:
    """One line for a reset event of the run record: item, stage, time and each ``key previous->0``."""
    keys = event.get("keys")
    changes = (
        ", ".join(f"{k} {v.get('from')}->{v.get('to')}" for k, v in keys.items() if isinstance(v, dict))
        if isinstance(keys, dict)
        else ""
    )
    return f"Retry reset: {item} at stage {event.get('stage') or 'none'} on {event.get('at')}: " + (
        changes or "no counters to reset"
    )


def reset_lines(records: Sequence[RunRecord]) -> list[str]:
    return [describe_reset(rec.item, e) for rec in records for e in rec.resets]


def done_lines(report: DigestReport) -> list[str]:
    lines: list[str] = []
    for entry in report.done:
        evidence = "; ".join(entry.evidence) if entry.evidence else "no evidence supplied"
        lines.append(f"{entry.summary} (evidence: {evidence})")
    return lines


def declined_lines(report: DigestReport) -> list[str]:
    return [f"{d.summary} (why: {d.reason})" for d in report.declined]


def limit_lines(records: Sequence[RunRecord], report: DigestReport) -> list[str]:
    lines = list(report.limits_hit)
    lines.extend(
        f"{rec.item}: checkpoint {Checkpoint.C6.value} raised at stage {stage_desc(rec)}"
        for rec in records
        if rec.checkpoint == Checkpoint.C6.value
    )
    return lines


def elapsed(rec: RunRecord) -> str:
    try:
        seconds = (datetime.fromisoformat(rec.updated_at) - datetime.fromisoformat(rec.started_at)).total_seconds()
    except ValueError:
        return "unknown"
    return f"{max(seconds, 0):.0f}s"


def cost_lines(records: Sequence[RunRecord], report: DigestReport) -> list[str]:
    lines = [f"{rec.item}: stage reached {stage_desc(rec)}; wall-clock {elapsed(rec)} since start" for rec in records]
    for t in report.timings:
        tokens = f", {t.tokens} tokens" if t.tokens is not None else ", tokens not reported"
        phase = f" ({t.phase})" if t.phase else ""
        lines.append(f"{t.item} / {t.stage}: {t.seconds:.0f}s{tokens}{phase}")
    return lines


def assemble_digest(
    needs: Sequence[str], abandoned: Sequence[str], records: Sequence[RunRecord], report: DigestReport
) -> str:
    """Compose the six-section Markdown digest from the collected Needs-you and abandoned lines."""
    bodies = [
        numbered(needs),
        bullets(done_lines(report)),
        bullets(declined_lines(report)),
        bullets([*report.deviations, *abandoned, *reset_lines(records)]),
        bullets(limit_lines(records, report)),
        bullets(cost_lines(records, report)),
    ]
    parts = ["# Sisyphus digest", ""]
    for title, body in zip(SECTIONS, bodies, strict=True):
        parts += [f"## {title}", "", *body, ""]
    return "\n".join(parts)
