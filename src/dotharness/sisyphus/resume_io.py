"""File boundary of resume: durable JSONL append and the scan of a workspace for run records."""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from pathlib import Path

from dotharness.sisyphus.runrecord import RunRecord, RunRecordError, record_path

SIDECAR_SUFFIXES = (".stop.json", ".intake.json", ".stopped.json")


def _append_line(path: Path, line: str) -> None:
    """Durably append exactly one newline-terminated line to the JSONL file ``path``.

    ``line`` is passed without a trailing newline; one is added (a single supplied
    trailing newline is not doubled). The parent directory is created. If the
    existing file is non-empty and does not end in a newline (a partial last
    line left by a crash or a failed write), the file is first truncated back to
    the last newline (or to empty), so the partial bytes never become a mid-file
    line. The new record is then written in one ``write`` call, followed by
    ``flush`` and ``os.fsync``. Any ``OSError`` propagates unchanged.

    Reader tolerance (FR-12): readers of the answers log need only skip a final
    line that does not parse; the append path never leaves an unparseable line
    anywhere else.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(path, "r+b") as fh:
            data = fh.read()
            if data and not data.endswith(b"\n"):
                fh.truncate(data.rfind(b"\n") + 1)
                fh.flush()
                os.fsync(fh.fileno())
    except FileNotFoundError:
        pass
    body = line[:-1] if line.endswith("\n") else line
    with open(path, "ab") as fh:
        fh.write((body + "\n").encode("utf-8"))
        fh.flush()
        os.fsync(fh.fileno())


def iter_records(workspace: Path) -> Iterator[RunRecord]:
    """Valid run records in ``workspace`` (sorted by file name); sidecars and foreign files are ignored."""
    if not workspace.is_dir():
        return
    for path in sorted(workspace.glob("*.json")):
        if path.name.endswith(SIDECAR_SUFFIXES):
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        item = data.get("item") if isinstance(data, dict) else None
        if not isinstance(item, str) or record_path(workspace, item) != path:
            continue
        try:
            record = RunRecord._load(path, item)
        except RunRecordError:
            continue
        yield record
