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
from datetime import UTC, datetime
from pathlib import Path

from dotharness.sisyphus.config import WORKSPACE_DIR_PLACEHOLDER, SisyphusConfig
from dotharness.sisyphus.digest_contracts import DeclinedEntry as DeclinedEntry  # re-exported
from dotharness.sisyphus.digest_contracts import DigestReport, NeedsYou
from dotharness.sisyphus.digest_contracts import DoneEntry as DoneEntry  # re-exported
from dotharness.sisyphus.digest_contracts import StageTiming as StageTiming  # re-exported
from dotharness.sisyphus.digest_rules import (
    CHECKPOINT_QUESTIONS as CHECKPOINT_QUESTIONS,  # re-exported
)
from dotharness.sisyphus.digest_rules import (
    DEFAULT_CHECKPOINT_QUESTION as DEFAULT_CHECKPOINT_QUESTION,  # re-exported
)
from dotharness.sisyphus.digest_rules import (
    ERROR_QUESTION as ERROR_QUESTION,  # re-exported
)
from dotharness.sisyphus.digest_rules import (
    SECTIONS as SECTIONS,  # re-exported
)
from dotharness.sisyphus.digest_rules import (
    abandoned_line,
    assemble_digest,
    needs_from_checkpoint,
    needs_from_stop,
    needs_line,
)
from dotharness.sisyphus.digest_rules import (
    describe_reset as describe_reset,  # re-exported
)
from dotharness.sisyphus.digest_rules import (
    indent_block as indent_block,  # re-exported
)
from dotharness.sisyphus.runrecord import RunRecord
from dotharness.sisyphus.stoprecord import read_stop_record, read_stop_text, stop_record_path


class DigestWriteError(Exception):
    """Raised when the digest file cannot be written (the CLI maps it to a non-zero exit)."""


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
    return needs_from_checkpoint(rec, rec.checkpoint)


def _needs_you(records: Sequence[RunRecord], report: DigestReport) -> list[str]:
    lines = [needs_line(n) for n in report.needs_you]
    covered = {(n.item, n.checkpoint) for n in report.needs_you}
    for rec in records:
        need = needs_from_record(rec, read_stop_text(rec.path) or "")
        if need is None or (need.item, need.checkpoint) in covered:
            continue
        lines.append(needs_line(need))
    return lines


def _abandoned(records: Sequence[RunRecord]) -> list[str]:
    """Short notes for abandoned items (not "Needs you": nothing is waiting on the user)."""
    lines: list[str] = []
    for rec in records:
        stop = read_stop_record(rec.path)
        if stop is not None and stop.abandoned:
            lines.append(abandoned_line(rec, stop))
    return lines


def render_digest(records: Sequence[RunRecord], report: DigestReport | None = None) -> str:
    """Render the six-section Markdown digest. Empty sections say ``None``."""
    report = report or DigestReport()
    return assemble_digest(_needs_you(records, report), _abandoned(records), records, report)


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
