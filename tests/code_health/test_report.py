import json

from dotharness.code_health.providers import Smell
from dotharness.code_health.report import SCHEMA_VERSION, console_lines, header_line, to_json
from dotharness.code_health.scoring import UnitStats


def _s(**kw):
    base = {
        "key": "src/a/b",
        "dir": "src/a",
        "slug": "b",
        "loc": 12,
        "smells": (Smell("x", 3), Smell("y(2)", 1)),
        "smell_score": 4,
        "commits_all": 5,
        "commits_mine": 2,
        "fix_commits": 1,
        "churn_score": 3.0,
        "final_score": 16.04,
        "signals": {},
    }
    base.update(kw)
    return UnitStats(**base)


def test_header():
    assert header_line("src", "12 months ago", "a@x") == "Root: src | Since: 12 months ago | Author: a@x"
    assert header_line("src", "w", None).endswith("Author: everyone")
    assert not header_line("src", "w", "").endswith("Author: everyone")


def test_console_lines():
    assert console_lines([_s()]) == [
        " 1. src/a/b score=16.0",
        "    LOC=12  commits=2/5 (mine/total)  fixes=1",
        "    x, y(2)",
    ]


def test_json_shape_and_determinism():
    out = to_json([_s(), _s(key="k", signals={"blast_radius": 3, "other": 1})])
    data = json.loads(out)
    assert data["schema_version"] == SCHEMA_VERSION == 1
    first, second = data["units"]
    assert set(first) == {
        "key",
        "dir",
        "slug",
        "loc",
        "smells",
        "smellScore",
        "commitsAll",
        "commitsMine",
        "fixCommits",
        "churnScore",
        "finalScore",
    }
    assert first["smells"] == ["x", "y(2)"]
    assert second["blast_radius"] == 3 and "other" not in second
    assert "files" not in first and "content" not in first
    assert out == to_json([_s(), _s(key="k", signals={"blast_radius": 3, "other": 1})])
    assert '\n  "schema_version"' in out
