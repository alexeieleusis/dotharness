"""Churn score, final score, ownership filter and ranking (the one place churn weight is applied)."""

import math
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from dotharness.code_health.churn import Commit
from dotharness.code_health.providers import ProviderResult, Smell, SmellProvider
from dotharness.code_health.units import Unit, UnitStrategy

FIX_PATTERN = re.compile(r"\b(fix|bug)\b", re.IGNORECASE)
FIX_COMMIT_WEIGHT = 1.5


@dataclass(frozen=True)
class UnitStats:
    """A unit with its smells and churn numbers."""

    key: str
    dir: str
    slug: str
    loc: int
    smells: tuple[Smell, ...]
    smell_score: int
    commits_all: int
    commits_mine: int
    fix_commits: int
    churn_score: float
    final_score: float
    signals: dict[str, str | int | float] = field(default_factory=dict)


def churn_score(commits_all: int, fix_commits: int) -> float:
    return math.log2(commits_all + 1) + fix_commits * FIX_COMMIT_WEIGHT


def final_score(smell_score: int, churn: float) -> float:
    return smell_score * (1 + churn)


def commits_by_unit(units: Sequence[Unit], commits: Iterable[Commit]) -> dict[str, dict[str, Commit]]:
    """Map unit key to its distinct commits (a commit counts once per unit) via ``churn_paths``."""
    file_to_unit: dict[str, str] = {}
    for unit in units:
        for path in unit.churn_paths:
            file_to_unit.setdefault(path, unit.key)
    result: dict[str, dict[str, Commit]] = {}
    for commit in commits:
        for path in commit.paths:
            key = file_to_unit.get(path)
            if key is not None:
                result.setdefault(key, {})[commit.hash] = commit
    return result


def score_unit(unit: Unit, results: Sequence[ProviderResult], unit_commits: Iterable[Commit], author: str) -> UnitStats:
    """Combine provider results and the unit's commits into ``UnitStats``."""
    commits = list(unit_commits)
    smells = tuple(s for r in results for s in r.smells)
    signals: dict[str, str | int | float] = {}
    for r in results:
        signals.update(r.signals)
    smell_score = sum(s.score for s in smells)
    commits_all = len(commits)
    fixes = sum(1 for c in commits if FIX_PATTERN.search(c.subject))
    churn = churn_score(commits_all, fixes)
    return UnitStats(
        key=unit.key,
        dir=unit.dir,
        slug=unit.slug,
        loc=unit.loc,
        smells=smells,
        smell_score=smell_score,
        commits_all=commits_all,
        commits_mine=sum(1 for c in commits if c.author_email == author),
        fix_commits=fixes,
        churn_score=churn,
        final_score=final_score(smell_score, churn),
        signals=signals,
    )


def owned(stats: UnitStats, min_commits: int, ownership: float) -> bool:
    ratio = stats.commits_mine / stats.commits_all if stats.commits_all > 0 else 0
    return stats.commits_mine >= min_commits or ratio >= ownership


def rank(
    stats: Iterable[UnitStats], *, top: int, min_commits: int, ownership: float, everyone: bool
) -> list[UnitStats]:
    """Apply the ownership filter (unless ``everyone``), drop zero smell scores, sort, take ``top``."""
    kept = [s for s in stats if everyone or owned(s, min_commits, ownership)]
    kept = [s for s in kept if s.smell_score > 0]
    kept.sort(key=lambda s: (-s.final_score, s.key))
    return kept[: max(top, 0)]


def compute_hotspots(
    root: str,
    *,
    cwd: Path,
    strategy: UnitStrategy,
    providers: Sequence[SmellProvider],
    commits: Iterable[Commit],
    author: str,
    top: int,
    min_commits: int,
    ownership: float,
    everyone: bool,
) -> list[UnitStats]:
    """Build units under ``root``, score them against ``commits`` and return the ranked hotspots."""
    units = strategy.build_units(root, cwd=cwd)
    by_unit = commits_by_unit(units, commits)
    stats = [
        score_unit(u, [p.analyze(u, cwd=cwd) for p in providers], by_unit.get(u.key, {}).values(), author)
        for u in units
    ]
    return rank(stats, top=top, min_commits=min_commits, ownership=ownership, everyone=everyone)
