import json
import os
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from dotharness.code_health.cli import app

runner = CliRunner()
ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "me@x.com",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
}


def _git(repo: Path, *args: str, email: str = "me@x.com") -> None:
    env = {**os.environ, **ENV, "GIT_AUTHOR_EMAIL": email}
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, env=env)  # noqa: S607


@pytest.fixture
def repo(tmp_path, monkeypatch):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "me@x.com")
    d = tmp_path / "src" / "feat"
    d.mkdir(parents=True)
    (d / "widget.tsx").write_text("const [a] = useState(1);\nconst [b] = useState(2);\n")
    (d / "use-widget.ts").write_text("export const x = 1;\n")
    (d / "calm.tsx").write_text("export const C = 1;\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "add widget")
    (d / "widget.tsx").write_text("const [a] = useState(1);\nconst [b] = useState(2);\n// x\n")
    _git(tmp_path, "commit", "-qam", "fix widget bug")
    (d / "use-widget.ts").write_text("export const x = 2;\n")
    _git(tmp_path, "commit", "-qam", "theirs", email="other@x.com")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_hotspots_console_and_json(repo):
    out = repo / "out.json"
    res = runner.invoke(app, ["hotspots", "--json", str(out)])
    assert res.exit_code == 0, res.output
    lines = res.output.splitlines()
    assert lines[0] == "Root: src | Since: 12 months ago | Author: me@x.com"
    assert lines[1] == ""
    assert lines[2].startswith(" 1. src/feat/widget score=")
    assert lines[3] == "    LOC=" + lines[3].split("LOC=")[1]
    assert "commits=2/3 (mine/total)  fixes=1" in lines[3]
    assert "no-domain-file" in lines[4]
    assert f"Full results written to {out}" in res.output
    data = json.loads(out.read_text())
    assert data["schema_version"] == 1
    assert [u["key"] for u in data["units"]] == ["src/feat/widget"]
    assert data["units"][0]["commitsAll"] == 3
    assert data["units"][0]["loc"] == 4 + 2  # widget: 3 lines + trailing -> 4; hook: 2


def test_hotspots_all_and_author(repo):
    res = runner.invoke(app, ["hotspots", "--all"])
    assert "Author: everyone" in res.output
    res = runner.invoke(app, ["hotspots", "--author", "nobody@x.com"])
    assert res.exit_code == 0
    assert res.output.splitlines()[0].endswith("Author: nobody@x.com")
    assert "No candidates found with the current filters." in res.output


def test_hotspots_json_written_when_no_candidates(repo):
    out = repo / "out.json"
    out.write_text("stale")
    res = runner.invoke(app, ["hotspots", "--author", "nobody@x.com", "--json", str(out)])
    assert res.exit_code == 0, res.output
    assert "No candidates found with the current filters." in res.output
    assert json.loads(out.read_text()) == {"schema_version": 1, "units": []}


def test_hotspots_json_unwritable_path_fails_cleanly(repo):
    res = runner.invoke(app, ["hotspots", "--json", str(repo / "missing_dir" / "out.json")])
    assert res.exit_code == 1
    assert "cannot write" in res.output


def test_hotspots_repeatable_output(repo):
    a = runner.invoke(app, ["hotspots"]).output
    assert a == runner.invoke(app, ["hotspots"]).output


def test_hotspots_failures(repo, tmp_path_factory, monkeypatch):
    res = runner.invoke(app, ["hotspots", "--root", "missing"])
    assert res.exit_code == 1
    outside = tmp_path_factory.mktemp("outside")
    (outside / "a.tsx").write_text("export const A = 1;\n")
    for bad_root in (str(outside), "../" + outside.name):
        res = runner.invoke(app, ["hotspots", "--root", bad_root])
        assert res.exit_code == 1
        assert "inside the current directory" in res.output
        assert not isinstance(res.exception, ValueError)
    res = runner.invoke(app, ["hotspots", "--unit-strategy", "nope"])
    assert res.exit_code == 1
    res = runner.invoke(app, ["hotspots", "--smells", "nope"])
    assert res.exit_code == 1
    plain = tmp_path_factory.mktemp("plain")
    (plain / "src").mkdir()
    monkeypatch.chdir(plain)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(plain.parent))
    res = runner.invoke(app, ["hotspots"])
    assert res.exit_code == 1
