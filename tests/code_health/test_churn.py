import subprocess
from pathlib import Path

from dotharness.code_health.churn import MARKER, load_commits, parse_numstat_log

H = f"{MARKER}\x1f"


def test_parse_basic_and_binary():
    text = (
        f"{H}aaa\x1fa@x.com\x1ffix: thing\n\n3\t1\tsrc/a.ts\n-\t-\timg/b.png\n{H}bbb\x1fb@x.com\x1fnext\n\n1\t0\tc.py\n"
    )
    commits = parse_numstat_log(text)
    assert [c.hash for c in commits] == ["aaa", "bbb"]
    assert commits[0].author_email == "a@x.com"
    assert commits[0].subject == "fix: thing"
    assert commits[0].changes[0].added == 3
    assert commits[0].changes[0].deleted == 1
    assert commits[0].changes[1].path == "img/b.png"
    assert commits[0].changes[1].added is None
    assert commits[1].paths == ("c.py",)


def test_parse_empty_subject_and_marker_in_subject():
    text = f"{H}aaa\x1fa@x.com\x1f\n\n1\t1\tx.py\n{H}bbb\x1fb@x.com\x1f{MARKER}\n{H}ccc\x1fc@x.com\x1f{H}odd\n\n2\t2\ty.py\n"
    commits = parse_numstat_log(text)
    assert [c.subject for c in commits] == ["", MARKER, f"{H}odd"]
    assert [c.paths for c in commits] == [("x.py",), (), ("y.py",)]


def test_parse_commit_without_files_and_empty_input():
    assert parse_numstat_log("") == []
    commits = parse_numstat_log(f"{H}aaa\x1fa@x.com\x1fs\n")
    assert commits[0].changes == ()


def test_parse_unicode_path_with_tab_free_name():
    commits = parse_numstat_log(f"{H}a\x1fe\x1fs\n\n1\t2\tsrc/é ü.ts\n")
    assert commits[0].paths == ("src/é ü.ts",)


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.email=t@x.com", "-c", "user.name=t", *args],  # noqa: S607
        check=True,
        capture_output=True,
    )


async def test_load_commits_subdirectory_paths_and_no_renames(tmp_path: Path):
    _git(tmp_path, "init", "-q")
    sub = tmp_path / "app" / "src"
    sub.mkdir(parents=True)
    (sub / "é.ts").write_text("a\nb\n")
    (tmp_path / "top.ts").write_text("x\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "first")
    (sub / "é.ts").rename(sub / "f.ts")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "rename")

    commits = await load_commits("src", "10 years ago", cwd=tmp_path / "app")
    assert [c.subject for c in commits] == ["rename", "first"]
    assert sorted(commits[0].paths) == ["src/f.ts", "src/é.ts"]
    assert commits[1].paths == ("src/é.ts",)
    assert commits == await load_commits("src", "10 years ago", cwd=tmp_path / "app")

    at_top = await load_commits(".", "10 years ago", cwd=tmp_path)
    assert "top.ts" in at_top[1].paths
