"""Digest writer: run records and caller-supplied report entries in, one Markdown file out.

Six sections, always present and always in the same order (see :data:`SECTIONS`); an empty
section says ``None``. The digest is rendered from whatever stages the records reached, so a run
that failed early still produces a complete document. Evidence strings, PRs, commits and timings
are supplied by the caller (the run record does not carry them); the digest renders them verbatim
and defines no gate-record format.

Imports only Package A modules (never ``dotharness.pr_review``, ``dotharness.vibe_heal`` or ``dotharness.spec_prism_flow``).
"""

# ruff: noqa: TRY003
from __future__ import annotations

import os
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from dotharness.sisyphus.config import WORKSPACE_DIR_PLACEHOLDER, SisyphusConfig
from dotharness.sisyphus.rails import Checkpoint
from dotharness.sisyphus.runrecord import RunRecord
from dotharness.sisyphus.stoprecord import StopRecord, read_stop_record, read_stop_text, stop_record_path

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


class DigestWriteError(Exception):
    """Raised when the digest file cannot be written (the CLI maps it to a non-zero exit)."""


@dataclass(frozen=True)
class NeedsYou:
    """An extra question for the human, rendered under "Needs you"."""

    item: str
    checkpoint: str
    question: str
    action: str = ""
    resume: str = ""
    # Restructured stop text (multi-line) that replaces the raw detail, and the path of the stop record it came from.
    text: str = ""
    record: str = ""


@dataclass(frozen=True)
class DoneEntry:
    """A PR opened or updated, or a commit, with the evidence strings the caller supplies."""

    summary: str
    evidence: tuple[str, ...] = ()


@dataclass(frozen=True)
class DeclinedEntry:
    """A CI failure that was not auto-fixed, with the reason."""

    summary: str
    reason: str


@dataclass(frozen=True)
class StageTiming:
    """Wall-clock seconds for one stage, and tokens when the backend reported them."""

    item: str
    stage: str
    seconds: float
    tokens: int | None = None


@dataclass(frozen=True)
class DigestReport:
    """Caller-supplied digest content that run records do not carry."""

    needs_you: tuple[NeedsYou, ...] = ()
    done: tuple[DoneEntry, ...] = ()
    declined: tuple[DeclinedEntry, ...] = ()
    deviations: tuple[str, ...] = ()
    limits_hit: tuple[str, ...] = ()
    timings: tuple[StageTiming, ...] = ()


def indent_block(text: str, width: int) -> list[str]:
    """Lines of ``text`` indented by ``width`` spaces; blank lines stay empty (no trailing whitespace)."""
    pad = " " * width
    return [f"{pad}{line}" if line.strip() else "" for line in text.strip("\n").splitlines()]


def _numbered(lines: Sequence[str]) -> list[str]:
    """One Markdown numbered entry per item; continuation lines are indented to the width of ``"<n>. "``."""
    out: list[str] = []
    for i, entry in enumerate(lines, start=1):
        first, *rest = entry.split("\n")
        marker = f"{i}. "
        out.append(f"{marker}{first}")
        out.extend(indent_block("\n".join(rest), len(marker)) if rest else [])
    return out or ["None"]


def _bullets(lines: Sequence[str]) -> list[str]:
    return [f"- {line}" for line in lines] or ["None"]


def _stage_desc(rec: RunRecord) -> str:
    if rec.stage is None:
        return "no stage reached"
    return f"{rec.stage} ({rec.stage_status or 'unknown'})"


DEFAULT_CHECKPOINT_QUESTION = "The run stopped at this checkpoint. How should it proceed?"
ERROR_QUESTION = "The run stopped on an unexpected error. Can you fix the cause shown below?"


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


def needs_from_record(rec: RunRecord, text: str = "") -> NeedsYou | None:
    """Needs-you entry for a run record: its stop record when present, else the built-in question.

    ``text`` is the restructured stop text, read by the caller (this function reads no ``.stopped.md``).
    """
    stop = read_stop_record(rec.path)
    if stop is not None and stop.abandoned:
        return None
    if stop is not None and (stop.checkpoint == rec.checkpoint or stop.checkpoint is None):
        return needs_from_stop(stop, text if stop.checkpoint is not None else "", str(stop_record_path(rec.path)))
    if rec.checkpoint is None:
        return None
    question = CHECKPOINT_QUESTIONS.get(rec.checkpoint, DEFAULT_CHECKPOINT_QUESTION)
    return NeedsYou(rec.item, rec.checkpoint, f"{question} Stage reached: {_stage_desc(rec)}.")


def _needs_head(n: NeedsYou) -> str:
    """``[CHECKPOINT] ITEM: question``; an entry with no checkpoint (a parked record) omits the brackets."""
    prefix = f"[{n.checkpoint}] " if n.checkpoint else ""
    return f"{prefix}{n.item}: {n.question}"


def _needs_line(n: NeedsYou) -> str:
    """One entry; with a restructured text it spans several lines (joined by ``\\n``, indented by ``_numbered``)."""
    if n.text.strip():
        parts = [_needs_head(n), *n.text.strip("\n").splitlines()]
        if n.action:
            parts.append(f"Action: {n.action}")
        if n.resume:
            parts.append(f"Resume: `{n.resume}`")
        if n.record:
            parts.append(f"Stop record: `{n.record}`")
        return "\n".join(parts)
    line = _needs_head(n)
    if n.action:
        line += f" Action: {n.action}"
    if n.resume:
        line += f" Resume: `{n.resume}`"
    return line


def _needs_you(records: Sequence[RunRecord], report: DigestReport) -> list[str]:
    lines = [_needs_line(n) for n in report.needs_you]
    covered = {(n.item, n.checkpoint) for n in report.needs_you}
    for rec in records:
        need = needs_from_record(rec, read_stop_text(rec.path) or "")
        if need is None or (need.item, need.checkpoint) in covered:
            continue
        lines.append(_needs_line(need))
    return lines


def _abandoned(records: Sequence[RunRecord]) -> list[str]:
    """Short notes for abandoned items (not "Needs you": nothing is waiting on the user)."""
    lines: list[str] = []
    for rec in records:
        stop = read_stop_record(rec.path)
        if stop is not None and stop.abandoned:
            lines.append(
                f"Abandoned: {rec.item} on {stop.stopped_at} (stage {_stage_desc(rec)}). Not picked or resumed again; "
                f"branch and any PR left as they are. Re-enable: `{stop.resume_command}`"
            )
    return lines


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


def _resets(records: Sequence[RunRecord]) -> list[str]:
    return [describe_reset(rec.item, e) for rec in records for e in rec.resets]


def _done(report: DigestReport) -> list[str]:
    lines: list[str] = []
    for entry in report.done:
        evidence = "; ".join(entry.evidence) if entry.evidence else "no evidence supplied"
        lines.append(f"{entry.summary} (evidence: {evidence})")
    return lines


def _declined(report: DigestReport) -> list[str]:
    return [f"{d.summary} (why: {d.reason})" for d in report.declined]


def _limits(records: Sequence[RunRecord], report: DigestReport) -> list[str]:
    lines = list(report.limits_hit)
    lines.extend(
        f"{rec.item}: checkpoint {Checkpoint.C6.value} raised at stage {_stage_desc(rec)}"
        for rec in records
        if rec.checkpoint == Checkpoint.C6.value
    )
    return lines


def _elapsed(rec: RunRecord) -> str:
    try:
        seconds = (datetime.fromisoformat(rec.updated_at) - datetime.fromisoformat(rec.started_at)).total_seconds()
    except ValueError:
        return "unknown"
    return f"{max(seconds, 0):.0f}s"


def _cost(records: Sequence[RunRecord], report: DigestReport) -> list[str]:
    lines = [f"{rec.item}: stage reached {_stage_desc(rec)}; wall-clock {_elapsed(rec)} since start" for rec in records]
    for t in report.timings:
        tokens = f", {t.tokens} tokens" if t.tokens is not None else ", tokens not reported"
        lines.append(f"{t.item} / {t.stage}: {t.seconds:.0f}s{tokens}")
    return lines


def render_digest(records: Sequence[RunRecord], report: DigestReport | None = None) -> str:
    """Render the six-section Markdown digest. Empty sections say ``None``."""
    report = report or DigestReport()
    bodies = [
        _numbered(_needs_you(records, report)),
        _bullets(_done(report)),
        _bullets(_declined(report)),
        _bullets([*report.deviations, *_abandoned(records), *_resets(records)]),
        _bullets(_limits(records, report)),
        _bullets(_cost(records, report)),
    ]
    parts = ["# Sisyphus digest", ""]
    for title, body in zip(SECTIONS, bodies, strict=True):
        parts += [f"## {title}", "", *body, ""]
    return "\n".join(parts)


DATE_PLACEHOLDER = "<date>"
# Placeholders supported in `[digest].path_template`.
DIGEST_PATH_PLACEHOLDERS = (DATE_PLACEHOLDER, WORKSPACE_DIR_PLACEHOLDER)


def resolve_digest_path(config: SisyphusConfig, today: datetime | None = None) -> Path:
    """Expand ``[digest].path_template`` (placeholders ``<date>`` and ``<workspace_dir>``)."""
    template = config.digest.path_template
    if not template:  # defensive: the loader defaults the template and rejects ""
        raise DigestWriteError("[digest].path_template is not set")
    date = (today or datetime.now(UTC)).strftime("%Y-%m-%d")
    path = template.replace(DATE_PLACEHOLDER, date)
    if WORKSPACE_DIR_PLACEHOLDER in path:
        if not config.project.workspace_dir:
            raise DigestWriteError(
                f"path_template uses {WORKSPACE_DIR_PLACEHOLDER} but [project].workspace_dir is not set"
            )
        path = path.replace(WORKSPACE_DIR_PLACEHOLDER, config.project.workspace_dir)
    return Path(path).expanduser()


def _publish_unique(text: str, path: Path) -> Path:
    """Write ``text`` to ``path``, or to ``<stem>-2``, ``-3``... if taken; never overwrite, never leave a partial file."""
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        n = 1
        target = path
        while True:
            try:
                os.link(tmp, target)  # atomic, and fails if the target exists
            except FileExistsError:
                n += 1
                target = path.with_name(f"{path.stem}-{n}{path.suffix}")
            else:
                return target
    finally:
        tmp.unlink(missing_ok=True)


def write_digest(
    records: Sequence[RunRecord],
    config: SisyphusConfig,
    report: DigestReport | None = None,
    today: datetime | None = None,
) -> Path:
    """Write one new digest file and return its path; raise :class:`DigestWriteError` on failure.

    An existing digest is never overwritten: a later run on the same day gets ``-2``, ``-3``... appended to the stem.
    """
    path = resolve_digest_path(config, today)
    text = render_digest(records, report)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        return _publish_unique(text, path)
    except OSError as exc:
        raise DigestWriteError(f"cannot write digest to {path}: {exc}") from exc
