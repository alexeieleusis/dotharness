"""Pure assembly of the gate plan that ``orchestrator`` composes.

No subprocess and no config read: the caller passes the touched package directories and the parsed gate sources.
"""

from collections.abc import Sequence
from pathlib import Path

from dotharness.sisyphus.gate_rules import GateEntry


def gate_applies(entry: GateEntry, repo_dir: Path, directory: Path) -> bool:
    """An entry without ``packages`` applies everywhere; otherwise only to a listed directory (equality)."""
    return entry.packages is None or any((repo_dir / pkg).resolve() == directory.resolve() for pkg in entry.packages)


def gate_plan(
    repo_dir: Path,
    dirs: Sequence[Path],
    commands: Sequence[str] | None,
    entries: Sequence[GateEntry] | None,
) -> list[tuple[Path, str]]:
    """Per directory, the plain ``build.commands`` first, then the applicable ``[[build.gate]]`` entries in file order."""
    plan: list[tuple[Path, str]] = []
    for directory in dirs:
        plan.extend((directory, c) for c in commands or [])
        plan.extend((directory, e.run) for e in entries or [] if gate_applies(e, repo_dir, directory))
    return plan
