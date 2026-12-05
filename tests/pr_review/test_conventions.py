import os
import subprocess

import pytest

from dotharness.pr_review.conventions import ConventionDoc, discover_convention_docs, reduce_conventions


def _git(repo, *args):
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t",
    }
    return subprocess.run(["git", *args], cwd=repo, env=env, capture_output=True, text=True)  # noqa: S607


def _make_repo(tmp_path, files, symlinks=None):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    for rel, text in files.items():
        f = repo / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)
    for rel, target in (symlinks or {}).items():
        f = repo / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.symlink_to(target)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    return repo


async def test_discover_agents_md_returns_agents_entry(tmp_path):
    repo = _make_repo(tmp_path, {"AGENTS.md": "rules\n"})
    assert await discover_convention_docs(str(repo), "main", []) == [ConventionDoc("AGENTS.md", "rules\n", "agents")]


async def test_discover_entries_unpack_as_path_text_category(tmp_path):
    repo = _make_repo(tmp_path, {"AGENTS.md": "a"})
    [(path, text, category)] = await discover_convention_docs(str(repo), "main", [])
    assert (path, text, category) == ("AGENTS.md", "a", "agents")


async def test_discover_follows_links_one_level_only(tmp_path):
    repo = _make_repo(
        tmp_path,
        {
            "AGENTS.md": "[a](docs/a.md#sec) [again](docs/a.md) [x](nope.md)",
            "docs/a.md": "see [b](b.md)",
            "docs/b.md": "deep",
        },
    )
    result = await discover_convention_docs(str(repo), "main", [])
    assert [(d.path, d.category) for d in result] == [("AGENTS.md", "agents"), ("docs/a.md", "linked")]


async def test_discover_skips_outside_repo_links(tmp_path):
    (tmp_path / "secret.md").write_text("secret")
    repo = _make_repo(
        tmp_path,
        {"AGENTS.md": "[a](../../x.md) [b](../secret.md) [c](https://e.com/x.md) [d](mailto:a@b.c) [e](link.md)"},
        symlinks={"link.md": "../secret.md"},
    )
    result = await discover_convention_docs(str(repo), "main", [])
    assert [d.path for d in result] == ["AGENTS.md"]


async def test_discover_follows_inside_symlink(tmp_path):
    repo = _make_repo(
        tmp_path, {"AGENTS.md": "[a](alias.md)", "docs/real.md": "real"}, symlinks={"alias.md": "docs/real.md"}
    )
    result = await discover_convention_docs(str(repo), "main", [])
    assert result[1] == ConventionDoc("docs/real.md", "real", "linked")


async def test_discover_fallback_order_first_wins(tmp_path):
    repo = _make_repo(
        tmp_path,
        {"CONTRIBUTING.md": "c [l](l.md)", "docs/CONTRIBUTING.md": "d", "docs/contributing.md": "e", "l.md": "l"},
    )
    assert await discover_convention_docs(str(repo), "main", []) == [
        ConventionDoc("CONTRIBUTING.md", "c [l](l.md)", "fallback")
    ]


async def test_discover_fallback_prefers_claude_md(tmp_path):
    repo = _make_repo(tmp_path, {"CLAUDE.md": "cl", "CONTRIBUTING.md": "c"})
    assert [d.path for d in await discover_convention_docs(str(repo), "main", [])] == ["CLAUDE.md"]


async def test_discover_fallback_ignored_when_agents_present(tmp_path):
    repo = _make_repo(tmp_path, {"AGENTS.md": "a", "CLAUDE.md": "c"})
    assert [d.category for d in await discover_convention_docs(str(repo), "main", [])] == ["agents"]


async def test_discover_extra_paths_tagged_and_outside_skipped(tmp_path):
    repo = _make_repo(tmp_path, {"AGENTS.md": "[x](x.md)", "x.md": "x", "docs/e.md": "e"})
    result = await discover_convention_docs(
        str(repo), "main", ["docs/e.md", "x.md", "../e.md", "/etc/passwd", "", "missing.md"]
    )
    assert [(d.path, d.category) for d in result] == [
        ("AGENTS.md", "agents"),
        ("x.md", "linked"),
        ("docs/e.md", "extra"),
    ]


async def test_discover_extra_only_without_agents(tmp_path):
    repo = _make_repo(tmp_path, {"docs/e.md": "e"})
    assert await discover_convention_docs(str(repo), "main", ["docs/e.md"]) == [
        ConventionDoc("docs/e.md", "e", "extra")
    ]


async def test_discover_nothing_found_returns_empty(tmp_path):
    repo = _make_repo(tmp_path, {"README.md": "r"})
    assert await discover_convention_docs(str(repo), "main", ["missing.md"]) == []


async def test_discover_missing_base_ref_returns_empty(tmp_path):
    repo = _make_repo(tmp_path, {"AGENTS.md": "a"})
    assert await discover_convention_docs(str(repo), "no-such-branch", []) == []


async def test_discover_base_wins_over_worktree_and_pr_head(tmp_path):
    repo = _make_repo(tmp_path, {"AGENTS.md": "base"})
    _git(repo, "checkout", "-q", "-b", "pr")
    (repo / "AGENTS.md").write_text("pr head")
    _git(repo, "commit", "-qam", "pr")
    (repo / "AGENTS.md").write_text("dirty")
    (repo / "CLAUDE.md").write_text("untracked")
    assert await discover_convention_docs(str(repo), "main", []) == [ConventionDoc("AGENTS.md", "base", "agents")]


async def test_discover_prefers_origin_base_ref(tmp_path):
    repo = _make_repo(tmp_path, {"AGENTS.md": "origin"})
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    (repo / "AGENTS.md").write_text("local")
    _git(repo, "commit", "-qam", "local")
    assert (await discover_convention_docs(str(repo), "main", []))[0].text == "origin"


def _doc(category, text, path=None):
    return ConventionDoc(path or f"{category}.md", text, category)


def _paths(docs):
    return [d.path for d in docs]


def test_reduce_conventions_passthrough_at_and_under_cap():
    docs = [_doc("agents", "aaaa"), _doc("extra", "bb")]
    for cap in (6, 100):
        out = reduce_conventions(docs, cap, ["x"])
        assert out == docs
        assert all(a is b for a, b in zip(out, docs, strict=True))


def test_reduce_conventions_step1_keeps_toc_and_matching_sections():
    text = (
        "intro text\n# Top\nTop body\n# Alpha\nalpha body mentions foo.py\n### Deep\ndeep body\n"
        "# Beta\nbeta body unrelated\n# Gamma\nfoo_func here\n"
    )
    docs = [_doc("agents", text)]
    out = reduce_conventions(docs, len(text) - 1, ["foo.py", "foo_func", ""])
    kept = out[0].text
    for heading in ("# Top", "# Alpha", "### Deep", "# Beta", "# Gamma"):
        assert heading in kept
    assert "alpha body mentions foo.py" in kept
    assert "deep body" not in kept  # subsection is kept only if it matches itself
    assert "foo_func here" in kept
    assert "beta body unrelated" not in kept
    assert "intro text" not in kept
    assert "Top body" not in kept
    assert out[0].category == "agents"


def test_reduce_conventions_step1_h1_wrapped_doc_keeps_only_matching_h2():
    text = "# T\n## A\nfoo\n## B\nbar\n"
    out = reduce_conventions([_doc("agents", text)], len(text) - 1, ["bar"])
    assert out[0].text == "# T\n## A\n## B\nbar\n"


def test_reduce_conventions_step1_no_match_gives_toc_and_no_headings_gives_empty():
    with_headings = _doc("linked", "# A\nbody\n## B\nmore body\n", "a.md")
    no_headings = _doc("agents", "just prose " * 5, "b.md")
    out = reduce_conventions([with_headings, no_headings], 10, ["zzz"])
    assert [(d.path, d.text) for d in out] == [("a.md", "# A\n## B\n"), ("b.md", "")]
    toc_only = reduce_conventions([with_headings], 12, ["zzz"])
    assert toc_only[0].text == "# A\n## B\n"
    assert reduce_conventions([no_headings], 10, ["zzz"])[0].text == ""


def test_reduce_conventions_step1_ignores_headings_in_code_fences_and_small_docs():
    big = "# H\n```\n# not heading\n```\nbody\n"
    out = reduce_conventions([_doc("agents", big), _doc("extra", "# S\nsmall\n")], 20, ["nomatch"])
    assert out[0].text == "# H\n"
    assert out[1].text == "# S\nsmall\n"


def test_reduce_conventions_step2_drop_order_by_shrinking_cap():
    docs = [
        _doc("linked", "L" * 10),
        _doc("extra", "E" * 10),
        _doc("agents", "A" * 10),
        _doc("fallback", "F" * 10),
    ]
    # no heading -> step 1 empties nothing relevant (docs not over cap)
    assert [d.category for d in reduce_conventions(docs, 39, [])] == ["linked", "agents", "fallback"]
    assert [d.category for d in reduce_conventions(docs, 29, [])] == ["linked", "agents"]
    assert [d.category for d in reduce_conventions(docs, 19, [])] == ["agents"]
    assert [d.category for d in reduce_conventions(docs, 10, [])] == ["agents"]


def test_reduce_conventions_step2_drops_last_in_category_first_and_rechecks():
    docs = [_doc("extra", "1" * 10, "e1"), _doc("extra", "2" * 10, "e2"), _doc("agents", "A" * 10)]
    assert _paths(reduce_conventions(docs, 20, [])) == ["e1", "agents.md"]


def test_reduce_conventions_agents_never_dropped_even_cap_zero():
    docs = [_doc("extra", "e"), _doc("agents", "AAA"), _doc("linked", "l")]
    out = reduce_conventions(docs, 0, [])
    assert [(d.category, d.text) for d in out] == [("agents", "")]
    out = reduce_conventions([_doc("agents", "# T\nbody\n")], 0, ["body"])
    assert [(d.category, d.text) for d in out] == [("agents", "")]


def test_reduce_conventions_agents_truncated_last_to_exact_fit():
    docs = [_doc("agents", "A" * 30, "a1"), _doc("agents", "B" * 30, "a2"), _doc("extra", "x" * 5)]
    docs = [d._replace(text="# H\n" + d.text) if d.category == "agents" else d for d in docs]
    out = reduce_conventions(docs, 40, [])
    assert [(d.path, len(d.text)) for d in out] == [("a1", 34), ("a2", 6)]
    out = reduce_conventions([_doc("agents", "# H\n" + "A" * 30)], 12, ["A"])
    assert out[0].text == "# H\n" + "A" * 8


def test_reduce_conventions_empty_and_negative_cap():
    assert reduce_conventions([], 5, ["x"]) == []
    with pytest.raises(ValueError):
        reduce_conventions([], -1, [])


def test_reduce_conventions_does_not_mutate_inputs():
    docs = [_doc("agents", "# H\n" + "x" * 50), _doc("extra", "e" * 50)]
    snapshot = list(docs)
    touched = ["x"]
    reduce_conventions(docs, 10, touched)
    assert docs == snapshot
    assert touched == ["x"]
