"""Tests for the pr-comments.py helper script."""

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

SCRIPT = Path(__file__).parent.parent / "src" / "dotharness" / "code_host" / "scripts" / "pr-comments.py"


def _load():
    spec = importlib.util.spec_from_file_location("pr_comments_script", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_post_reply_reads_body_from_stdin_with_capital_f():
    mod = _load()
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["stdin"] = kwargs.get("stdin_input")
        return SimpleNamespace(returncode=0, stdout=json.dumps({"id": 1}), stderr="")

    errors: list = []
    with patch.object(mod, "run", fake_run):
        mod._post_reply("repos/o/r/issues/1/comments", "Addressed in X", 1, errors)

    cmd = captured["cmd"]
    # -f sends "@-" literally; -F is required for gh to read stdin.
    assert "-F" in cmd
    assert "-f" not in cmd
    assert cmd[cmd.index("-F") + 1] == "body=@-"
    assert captured["stdin"] == "Addressed in X"
    assert errors == []


def test_parse_paginated_concatenates_multiple_pages():
    mod = _load()
    out = '[{"id": 1}, {"id": 2}]\n[{"id": 3}][]'
    assert mod.parse_paginated(out) == [{"id": 1}, {"id": 2}, {"id": 3}]


def test_parse_paginated_single_page_and_empty():
    mod = _load()
    assert mod.parse_paginated('[{"id": 1}]') == [{"id": 1}]
    assert mod.parse_paginated("") == []


def test_script_disclaimer_equals_dotharness_constant_and_script_does_not_import_dotharness():
    import ast

    from dotharness.code_host.limits import DISCLAIMER

    mod = _load()
    assert mod.DISCLAIMER == DISCLAIMER
    for node in ast.walk(ast.parse(SCRIPT.read_text())):
        names = [a.name for a in node.names] if isinstance(node, ast.Import) else []
        if isinstance(node, ast.ImportFrom):
            names = [node.module or ""]
        assert not any(n == "dotharness" or n.startswith("dotharness.") for n in names)


def test_append_disclaimer_adds_after_blank_line_once():
    mod = _load()
    d = mod.DISCLAIMER
    assert mod.append_disclaimer("Fixed.") == f"Fixed.\n\n{d}"
    once = mod.append_disclaimer("Fixed.")
    assert mod.append_disclaimer(once) == once
    assert mod.append_disclaimer(f"Fixed.\n\n{d}\n") == f"Fixed.\n\n{d}\n"
    assert mod.append_disclaimer("Fixed.\n\n") == f"Fixed.\n\n{d}"


def _run_reply(mod, *, tmp_path: Path, no_disclaimer=False, replies=None):
    comments = {
        "inline_comments": [
            {"id": 1, "path": "a.py", "line": 3, "replies": []},
            {"id": 2, "path": "b.py", "line": 4, "replies": []},
        ],
        "issue_comments": [{"id": "issue-comment-9", "author": "bob", "url": "https://x/c/9", "body": "hi"}],
    }
    src = tmp_path / "comments.json"
    src.write_text(json.dumps(comments))
    rfile = tmp_path / "replies.json"
    if replies is not None:
        rfile.write_text(json.dumps(replies))
    posted: list[tuple[str, str]] = []

    def fake_post(path, body, comment_id, errors):
        posted.append((path, body))

    def fake_gh_json(args):
        if args[:2] == ["repo", "view"]:
            return {"nameWithOwner": "o/r"}
        if args[:2] == ["api", "user"]:
            return {"login": "me"}
        return {}

    with (
        patch.object(mod, "replies_file", lambda n: rfile),
        patch.object(mod, "run", lambda cmd, **kw: SimpleNamespace(returncode=0, stdout="abc123\n", stderr="")),
        patch.object(mod, "gh_json", fake_gh_json),
        patch.object(mod, "_post_reply", fake_post),
        patch.object(mod, "_request_re_review", lambda n: None),
    ):
        mod.cmd_reply(5, "HEAD", str(src), no_disclaimer)
    return posted


def test_cmd_reply_ends_every_posted_body_with_the_disclaimer_once(tmp_path, monkeypatch):
    monkeypatch.delenv("PR_COMMENTS_NO_DISCLAIMER", raising=False)
    mod = _load()
    d = mod.DISCLAIMER
    # Comment 1 has a tailored reply, comment 2 the default, comment 9 (issue) text already ends with the disclaimer.
    replies = {"1": "Extracted helper.", "issue-comment-9": f"Done.\n\n{d}"}
    posted = _run_reply(mod, replies=replies, tmp_path=tmp_path)
    assert len(posted) == 3
    for _, body in posted:
        assert body.endswith(d)
        assert body.count(d) == 1
    assert posted[0][1] == f"Extracted helper.\n\n_https://github.com/o/r/commit/abc123_\n\n{d}"
    assert posted[1][1] == f"Addressed in https://github.com/o/r/commit/abc123\n\n{d}"
    assert posted[2][1] == f"> https://x/c/9\n\nDone.\n\n_https://github.com/o/r/commit/abc123_\n\n{d}"


def test_cmd_reply_no_disclaimer_flag_and_env_omit_it(tmp_path, monkeypatch):
    monkeypatch.delenv("PR_COMMENTS_NO_DISCLAIMER", raising=False)
    mod = _load()
    posted = _run_reply(mod, no_disclaimer=True, replies={"1": "Fixed."}, tmp_path=tmp_path)
    assert posted and all(mod.DISCLAIMER not in body for _, body in posted)
    monkeypatch.setenv("PR_COMMENTS_NO_DISCLAIMER", "1")
    posted = _run_reply(mod, replies={"1": "Fixed."}, tmp_path=tmp_path)
    assert posted and all(mod.DISCLAIMER not in body for _, body in posted)
    monkeypatch.setenv("PR_COMMENTS_NO_DISCLAIMER", "0")
    assert all(b.endswith(mod.DISCLAIMER) for _, b in _run_reply(mod, tmp_path=tmp_path))


def test_reply_parser_accepts_no_disclaimer_flag():
    import subprocess
    import sys

    out = subprocess.run(
        [sys.executable, str(SCRIPT), "reply", "--help"], capture_output=True, text=True, check=True
    ).stdout
    assert "--no-disclaimer" in out
