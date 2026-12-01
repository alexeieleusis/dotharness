"""Console and JSON rendering of ranked hotspots."""

import json
from collections.abc import Sequence
from typing import Any

from dotharness.code_health.scoring import UnitStats

SCHEMA_VERSION = 1
_ADDITIVE_SIGNALS = ("ownership", "blast_radius", "rubber_stamp")


def header_line(root: str, since: str, author: str | None) -> str:
    return f"Root: {root} | Since: {since} | Author: {'everyone' if author is None else author}"


NO_CANDIDATES = "No candidates found with the current filters."


def console_lines(ranked: Sequence[UnitStats]) -> list[str]:
    lines: list[str] = []
    for i, r in enumerate(ranked, start=1):
        lines.append(f"{i:>2}. {r.key} score={format(r.final_score, '.1f')}")
        lines.append(f"    LOC={r.loc}  commits={r.commits_mine}/{r.commits_all} (mine/total)  fixes={r.fix_commits}")
        lines.append(f"    {', '.join(s.label for s in r.smells)}")
    return lines


def unit_to_dict(r: UnitStats) -> dict[str, Any]:
    out: dict[str, Any] = {
        "key": r.key,
        "dir": r.dir,
        "slug": r.slug,
        "loc": r.loc,
        "smells": [s.label for s in r.smells],
        "smellScore": r.smell_score,
        "commitsAll": r.commits_all,
        "commitsMine": r.commits_mine,
        "fixCommits": r.fix_commits,
        "churnScore": r.churn_score,
        "finalScore": r.final_score,
    }
    for name in _ADDITIVE_SIGNALS:
        if name in r.signals:
            out[name] = r.signals[name]
    return out


def to_json(ranked: Sequence[UnitStats]) -> str:
    """Deterministic JSON: ``schema_version`` plus the ranked units, two-space indent, no timestamps."""
    return json.dumps({"schema_version": SCHEMA_VERSION, "units": [unit_to_dict(r) for r in ranked]}, indent=2)
