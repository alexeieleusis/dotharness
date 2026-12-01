import math

from dotharness.code_health.churn import Commit, FileChange
from dotharness.code_health.providers import ProviderResult, Smell
from dotharness.code_health.scoring import (
    UnitStats,
    churn_score,
    commits_by_unit,
    compute_hotspots,
    final_score,
    owned,
    rank,
    score_unit,
)
from dotharness.code_health.units import FileInfo, Unit


def _unit(key="d/a", paths=("d/a.tsx",)):
    f = FileInfo("d/a.tsx", "a.tsx", 10, "")
    return Unit(key=key, dir="d", slug="a", files=(f,), churn_paths=tuple(paths))


def _commit(h, email="me@x", subject="s", paths=("d/a.tsx",)):
    return Commit(h, email, subject, tuple(FileChange(p, 1, 1) for p in paths))


def _stats(key, smell=1, all_=0, mine=0, final=None):
    return UnitStats(key, "d", "s", 1, (), smell, all_, mine, 0, 0.0, float(smell) if final is None else final)


def test_formulas():
    assert churn_score(3, 2) == 2 + 3.0
    assert churn_score(0, 0) == 0
    assert final_score(4, churn_score(1, 0)) == 4 * (1 + math.log2(2))


def test_commit_counted_once_per_unit_across_files():
    unit = _unit(paths=("d/a.tsx", "d/use-a.ts"))
    c = _commit("h1", paths=("d/a.tsx", "d/use-a.ts"))
    by = commits_by_unit([unit], [c, _commit("h2", paths=("other.ts",))])
    assert list(by[unit.key]) == ["h1"]


def test_score_unit_counts_and_fix_regex():
    commits = [
        _commit("1", subject="Fix crash"),
        _commit("2", "o@x", "prefix the bug"),
        _commit("3", subject="bugfix"),
        _commit("4", subject="refactor"),
    ]
    res = ProviderResult(smells=(Smell("a", 3), Smell("b", 2)), signals={"ownership": 1})
    s = score_unit(_unit(), [res], commits, "me@x")
    assert (s.commits_all, s.commits_mine, s.fix_commits) == (4, 3, 2)
    assert s.smell_score == 5
    assert s.loc == 10
    assert s.churn_score == math.log2(5) + 3.0
    assert s.final_score == 5 * (1 + s.churn_score)
    assert s.signals == {"ownership": 1}


def test_owned_rules():
    assert owned(_stats("a", all_=10, mine=2), 2, 0.25)
    assert owned(_stats("a", all_=4, mine=1), 2, 0.25)
    assert not owned(_stats("a", all_=5, mine=1), 2, 0.25)
    assert not owned(_stats("a", all_=0, mine=0), 2, 0.25)
    assert owned(_stats("a", all_=0, mine=0), 2, 0.0) is not False


def test_rank_filters_sorts_ties_and_top():
    items = [
        _stats("b", final=5, all_=1, mine=1),
        _stats("a", final=5, all_=1, mine=1),
        _stats("c", final=9, all_=1, mine=1),
        _stats("z", smell=0, final=0, all_=1, mine=1),
        _stats("x", final=100, all_=10, mine=0),
    ]
    got = rank(items, top=10, min_commits=2, ownership=0.25, everyone=False)
    assert [s.key for s in got] == ["c", "a", "b"]
    assert [s.key for s in rank(items, top=2, min_commits=2, ownership=0.25, everyone=True)] == ["x", "c"]
    assert rank(items, top=0, min_commits=2, ownership=0.25, everyone=True) == []


def test_compute_hotspots_builds_scores_and_ranks(tmp_path):
    unit = _unit()

    class Strategy:
        name = "fake"

        def build_units(self, root, *, cwd):
            assert (root, cwd) == ("src", tmp_path)
            return [unit]

    class Provider:
        name = "fake"

        def analyze(self, u, *, cwd):
            return ProviderResult(smells=(Smell("s", 3, "m"),), signals={})

    ranked = compute_hotspots(
        "src",
        cwd=tmp_path,
        strategy=Strategy(),
        providers=[Provider()],
        commits=[_commit("h1"), _commit("h2")],
        author="me@x",
        top=5,
        min_commits=2,
        ownership=0.25,
        everyone=False,
    )
    assert [(s.key, s.commits_all, s.commits_mine, s.smell_score) for s in ranked] == [(unit.key, 2, 2, 3)]
