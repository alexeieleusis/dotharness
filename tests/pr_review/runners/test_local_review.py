"""Tests for the local-review finding format, id stamping, change context and prompts."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import sys
from pathlib import Path
from typing import cast

import pytest

from dotharness.pr_review.backend import Backend
from dotharness.pr_review.config import (
    HarnessConfig,
    HarnessSection,
    LayerReviewConfig,
    LocalReviewConfig,
    RepoConfig,
)
from dotharness.pr_review.runners import local_review as lr
from dotharness.pr_review.runners.local_review import (
    LocalReviewError,
    LocalReviewTarget,
    RepoMutatedError,
    build_change_context,
    build_change_description,
    build_design_prompt,
    build_file_prompt,
    build_summary_prompt,
    finding_id,
    parse_findings,
    read_manifest,
    resolve_output_root,
    review_dir_for,
    stamp_findings,
    stamp_findings_file,
    write_manifest,
)
from dotharness.pr_review.runners.local_review import findings as lr_findings
from dotharness.pr_review.runners.local_review import prompts as lr_prompts
from dotharness.repo_guard import RepoIdentityError

KNOWLEDGE = Path(__file__).resolve().parents[3] / "src" / "dotharness" / "knowledge" / "pr-review"

BLOCK_A = """## Finding: Off by one
- severity: P0
- file: src/a.py
- line: 12
- status: open

Loop skips the last item for `[1]`. Use `<=`."""

BLOCK_B = """## Finding: Missing check
- severity: P1
- file: src/b.py
- line: 1
- status: open

No validation of `None`."""


def sha8(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:8]


def test_stamp_id_is_pass_plus_sha256_prefix_of_original_block() -> None:
    res = stamp_findings(BLOCK_A + "\n\n" + BLOCK_B + "\n", "file")
    assert res.stamped == 2
    assert [b.id for b in res.blocks] == [f"file-{sha8(BLOCK_A)}", f"file-{sha8(BLOCK_B)}"]
    assert finding_id("design", BLOCK_A) == f"design-{sha8(BLOCK_A)}"
    assert f"- status: open\n- id: file-{sha8(BLOCK_A)}\n\nLoop" in res.text


def test_restamp_after_text_edit_keeps_ids() -> None:
    first = stamp_findings(BLOCK_A + "\n", "design")
    edited = first.text.replace("Use `<=`.", "Totally rewritten body.").replace("status: open", "status: wontfix")
    second = stamp_findings(edited, "design")
    assert second.stamped == 0
    assert second.already_stamped == 1
    assert second.blocks[0].id == first.blocks[0].id
    assert second.blocks[0].status == "wontfix"
    assert second.text == edited


def test_restamp_is_idempotent() -> None:
    first = stamp_findings(BLOCK_A + "\n" + "\n" + BLOCK_B, "file")
    assert stamp_findings(first.text, "file").text == first.text


@pytest.mark.parametrize("missing", ["severity", "file", "line", "status"])
def test_missing_required_field_unstamped_counted_and_warned(missing: str, caplog: pytest.LogCaptureFixture) -> None:
    bad = "\n".join(ln for ln in BLOCK_A.splitlines() if not ln.startswith(f"- {missing}:"))
    text = bad + "\n\n" + BLOCK_B + "\n"
    with caplog.at_level(logging.WARNING, logger=lr_findings.logger.name):
        res = stamp_findings(text, "file")
    assert res.unparseable == 1
    assert res.stamped == 1
    assert bad in res.text
    assert "- id:" not in res.blocks[0].text
    assert not res.blocks[0].valid
    assert "missing a required field" in caplog.text


@pytest.mark.parametrize(
    "old,new",
    [
        ("severity: P0", "severity: P3"),
        ("line: 12", "line: twelve"),
        ("status: open", "status: maybe"),
        ("file: src/a.py", "file: "),
    ],
)
def test_invalid_values_are_unparseable(old: str, new: str) -> None:
    res = stamp_findings(BLOCK_A.replace(old, new), "file")
    assert (res.stamped, res.unparseable) == (0, 1)


def test_summary_section_and_prose_are_not_findings_and_preserved() -> None:
    text = "intro\n\n" + BLOCK_A + "\n\n## Summary\nAll fine.\n"
    res = stamp_findings(text, "design")
    assert len(res.blocks) == 1
    assert res.text.endswith("\n\n## Summary\nAll fine.\n")
    assert res.text.startswith("intro\n\n")
    assert res.blocks[0].end_line <= res.text.splitlines().index("## Summary")


def test_heading_inside_code_fence_does_not_split_block() -> None:
    block = BLOCK_A + "\n\n```md\n## Finding: fake\n## Other\n```\nmore"
    res = stamp_findings(block, "file")
    assert len(res.blocks) == 1
    assert res.stamped == 1
    assert res.blocks[0].id == f"file-{sha8(block)}"  # hash over whole original block


def test_no_findings_and_empty_input() -> None:
    assert stamp_findings("", "file").blocks == []
    res = stamp_findings("No findings.\n", "file")
    assert (res.stamped, res.unparseable, res.text) == (0, 0, "No findings.\n")


def test_parse_fields() -> None:
    (blk,) = parse_findings(BLOCK_A)
    assert (blk.title, blk.severity, blk.file, blk.line, blk.status, blk.id, blk.valid) == (
        "Off by one",
        "P0",
        "src/a.py",
        12,
        "open",
        None,
        True,
    )


@pytest.mark.parametrize("status", ["open", "wontfix", "fixed", "declined"])
def test_all_statuses_valid(status: str) -> None:
    assert stamp_findings(BLOCK_A.replace("status: open", f"status: {status}"), "file").stamped == 1


def test_invalid_pass_name() -> None:
    with pytest.raises(ValueError, match="pass_name"):
        stamp_findings(BLOCK_A, "summary")


def test_stamp_file_roundtrip(tmp_path: Path) -> None:
    f = tmp_path / "x.md"
    f.write_text(BLOCK_A + "\n", encoding="utf-8")
    assert stamp_findings_file(f, "file").stamped == 1
    mtime_text = f.read_text(encoding="utf-8")
    assert stamp_findings_file(f, "file").stamped == 0
    assert f.read_text(encoding="utf-8") == mtime_text


# ---- change context -------------------------------------------------------


def _git(cwd: Path, *args: str) -> str:
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],  # noqa: S607
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
        env=env,
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> tuple[Path, LocalReviewTarget]:
    _git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "f.txt").write_text("0\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "base")
    base = _git(tmp_path, "rev-parse", "HEAD")
    _git(tmp_path, "checkout", "-qb", "feat/x")
    return tmp_path, LocalReviewTarget("feat/x", "main", base, base)


def _commit(path: Path, n: int, body: str = "") -> None:
    (path / "f.txt").write_text(f"{n}\n")
    _git(path, "add", ".")
    _git(path, "commit", "-q", "-m", f"commit {n}\n\n{body}" if body else f"commit {n}")


async def test_description_small(repo: tuple[Path, LocalReviewTarget]) -> None:
    path, tgt = repo
    _commit(path, 1, "body one")
    _commit(path, 2)
    desc = await build_change_description(path, tgt)
    assert desc.startswith(f"## Change description\nBranch: feat/x\nBase ref: main\nMerge base: {tgt.base_sha}\n")
    assert desc.index("commit 1") < desc.index("commit 2")
    assert "body one" in desc
    assert "(truncated)" not in desc


async def test_description_commit_cap(repo: tuple[Path, LocalReviewTarget]) -> None:
    path, tgt = repo
    for i in range(1, 53):
        _commit(path, i)
    desc = await build_change_description(path, tgt)
    assert desc.endswith("\n(truncated)")
    assert desc.count(" commit ") == 50
    assert len(desc) <= lr_prompts.MAX_DESCRIPTION_CHARS


async def test_description_char_cap(repo: tuple[Path, LocalReviewTarget]) -> None:
    path, tgt = repo
    for i in range(1, 6):
        _commit(path, i, "x" * 6000)
    desc = await build_change_description(path, tgt)
    assert desc.endswith("\n(truncated)")
    assert len(desc) <= lr_prompts.MAX_DESCRIPTION_CHARS


def test_context_repo_name_and_fallback(repo: tuple[Path, LocalReviewTarget]) -> None:
    path, tgt = repo
    named = build_change_context("my-repo", path, tgt, "## Change description\nx")
    assert "Repo: my-repo\n" in named
    assert f"Commit: {tgt.head_sha}" in named
    assert "PR URL" not in named
    assert "PR number" not in named
    assert f"Repo: {path.name}\n" in build_change_context("", path, tgt, "d")


# ---- prompts / templates --------------------------------------------------


@pytest.mark.parametrize("name", list(lr_prompts.REVIEW_TEMPLATES))
def test_templates_are_local(name: str) -> None:
    text = (KNOWLEDGE / name).read_text(encoding="utf-8")
    assert lr_prompts.OUTPUT_FILE_PLACEHOLDER in text
    assert "dotharness-review-" not in text
    assert "gh api" not in text
    assert "gh pr comment" not in text


@pytest.mark.parametrize("name", [lr_prompts.FILE_TEMPLATE, lr_prompts.DESIGN_TEMPLATE])
def test_finding_templates_spec_format(name: str) -> None:
    text = (KNOWLEDGE / name).read_text(encoding="utf-8")
    assert "## Finding: <short title>\n- severity: P0 | P1\n- file: " in text
    assert "- status: open" in text


def test_prompts_assemble(tmp_path: Path) -> None:
    out = tmp_path / "out.md"
    file_t = (KNOWLEDGE / lr_prompts.FILE_TEMPLATE).read_text(encoding="utf-8")
    p = build_file_prompt(file_t, out, "\n\n## Diff for a\nD", "\n\nRepo: r", "GUIDE", "SONAR")
    assert str(out.resolve()) in p
    assert lr_prompts.OUTPUT_FILE_PLACEHOLDER not in p
    assert "## Additional Review Guide\nGUIDE" in p
    assert "## Static Analysis\nSONAR" in p
    s = build_summary_prompt("S {OUTPUT_FILE}", out, ["a.py", "b.py"], "\n\nRepo: r")
    assert s.endswith("Files reviewed:\na.py\nb.py")
    assert "## Additional Review Guide" not in s
    d = build_design_prompt("D {OUTPUT_FILE}", out, "\n\nDIFFS", "\n\nRepo: r")
    assert str(out.resolve()) in d
    assert "DIFFS" in d


# ---------------------------------------------------------------------------
# Review runner: output layout, manifest, idempotency, mutation guard
# ---------------------------------------------------------------------------

FINDING = "## Finding: Bug\n- severity: P1\n- file: a.py\n- line: 1\n- status: open\n\nBody."


class FakeBackend:
    """Stands in for dotharness.pr_review.backend.Backend; `script(label, calls)` returns a CompletedProcess or raises."""

    def __init__(self, review_dir_fn, script=None) -> None:
        self.labels: list[str] = []
        self.review_dir_fn = review_dir_fn
        self.script = script

    async def run(self, prompt, cwd, opencode_dir=None, context=None):
        label = context or ""
        self.labels.append(label)
        if self.script:
            res = self.script(label, cwd)
            if res is not None:
                return res
        out = self.review_dir_fn()
        if label.startswith("local-review file "):
            path = out / "files" / (label.removeprefix("local-review file ") + ".md")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(FINDING + "\n", encoding="utf-8")
        elif label.endswith("summary"):
            (out / "summary.md").write_text("A summary.\n", encoding="utf-8")
        elif label.endswith("design"):
            (out / "design.md").write_text(FINDING + "\n\n## Summary\nok\n", encoding="utf-8")
        return subprocess.CompletedProcess([], 0, "", "")


@pytest.fixture
async def env(tmp_path: Path):
    repo = (tmp_path / "repo").resolve()
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    (repo / "base.txt").write_text("b")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")
    _git(repo, "checkout", "-b", "feature/x")
    (repo / "a.py").write_text("print(1)\n")
    (repo / "b.py").write_text("print(2)\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "feat")
    kd = tmp_path / "knowledge"
    (kd / "pr-review").mkdir(parents=True)
    for name in lr_prompts.REVIEW_TEMPLATES:
        (kd / "pr-review" / name).write_text("T {OUTPUT_FILE}", encoding="utf-8")
    cfg = HarnessConfig(
        harness=HarnessSection(knowledge_dir=kd),
        repo=RepoConfig(name="o/r", working_dir=repo, name_provided=False),
    )
    target = await lr.check_preconditions(repo, output_root=tmp_path / "out")
    root = tmp_path / "out"
    rdir = review_dir_for(root, cfg.repo_slug, target.branch, target.head_sha)
    return cfg, target, root, rdir, repo


def _m(d: Path) -> dict:
    m = read_manifest(d)
    assert m is not None
    return m


async def _run(env, backend=None, **kw):
    cfg, target, root, rdir, _ = env
    backend = backend or FakeBackend(lambda: rdir)
    return backend, await lr.run(cfg, target, output_root=root, backend=cast(Backend, backend), **kw)


def test_review_dir_keeps_slash_and_rejects_bad_components(tmp_path: Path) -> None:
    assert review_dir_for(tmp_path, "s", "feature/x", "abc") == tmp_path / "s" / "feature" / "x" / "abc"
    for bad in ("a//b", "..", "a/../b", "-x", "a/-b", ".", "a/", "/a"):
        with pytest.raises(LocalReviewError):
            review_dir_for(tmp_path, "s", bad, "abc")


def test_output_root_precedence(tmp_path: Path) -> None:
    cfg = HarnessConfig(
        harness=HarnessSection(),
        repo=RepoConfig(name="o/r", working_dir=tmp_path),
        local_review=LocalReviewConfig(output_dir="~/cfgdir"),
    )
    assert resolve_output_root(cfg, "/x/y") == Path("/x/y")
    assert resolve_output_root(cfg) == Path("~/cfgdir").expanduser()
    cfg.local_review = LocalReviewConfig()
    assert resolve_output_root(cfg) == Path("~/.local/share/dotharness/reviews").expanduser()


def test_manifest_roundtrip_and_invalid_is_absent(tmp_path: Path) -> None:
    assert read_manifest(tmp_path) is None
    write_manifest(tmp_path, {"version": 1, "files": {"a": "done"}})
    assert read_manifest(tmp_path) == {"version": 1, "files": {"a": "done"}}
    assert not list(tmp_path.glob("*.tmp.*"))
    (tmp_path / "manifest.json").write_text("{not json")
    assert read_manifest(tmp_path) is None
    (tmp_path / "manifest.json").write_text(json.dumps({"version": 2, "files": {}}))
    assert read_manifest(tmp_path) is None


def test_manifest_write_is_atomic_on_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_manifest(tmp_path, {"version": 1, "files": {"a": "done"}})

    def boom(src, dst):
        raise OSError("rename failed")  # noqa: TRY003

    monkeypatch.setattr("os.replace", boom)
    with pytest.raises(OSError, match="rename failed"):
        write_manifest(tmp_path, {"version": 1, "files": {"a": "failed"}})
    monkeypatch.undo()
    assert read_manifest(tmp_path) == {"version": 1, "files": {"a": "done"}}


async def test_full_run_writes_layout_manifest_index_and_stamps(env) -> None:
    _cfg, target, root, rdir, _ = env
    backend, res = await _run(env)
    assert res.ok
    assert backend.labels == [
        "local-review file a.py",
        "local-review file b.py",
        "local-review summary",
        "local-review design",
    ]
    m = json.loads((rdir / "manifest.json").read_text())
    assert m == {
        "version": 1,
        "branch": "feature/x",
        "base_ref": "main",
        "base_sha": target.base_sha,
        "head_sha": target.head_sha,
        "files": {"a.py": "done", "b.py": "done"},
        "summary": "done",
        "design": "done",
    }
    assert "- id: file-" in (rdir / "files" / "a.py.md").read_text()
    assert "- id: design-" in (rdir / "design.md").read_text()
    index = (rdir / "index.md").read_text()
    assert "files/a.py.md" in index
    assert target.head_sha in index
    assert rdir == root / "o-r" / "feature" / "x" / target.head_sha


async def test_rerun_skips_done_and_reruns_only_failed(env) -> None:
    def script(label, cwd):
        if label == "local-review file b.py":
            return subprocess.CompletedProcess([], 1, "", "boom")
        return None

    _, first = await _run(env, FakeBackend(lambda: env[3], script))
    assert first.failed == ["file:b.py", "summary"]
    m = _m(env[3])
    assert m["files"] == {"a.py": "done", "b.py": "failed"}
    assert m["summary"] == "failed"
    assert m["design"] == "done"

    backend, second = await _run(env)
    assert second.ok
    assert backend.labels == ["local-review file b.py", "local-review summary"]

    backend, third = await _run(env)
    assert backend.labels == []
    assert len(third.skipped) == 4


async def test_timeout_marks_failed_and_continues(env) -> None:
    def script(label, cwd):
        if label == "local-review file a.py":
            raise subprocess.TimeoutExpired("x", 1)
        return None

    backend, res = await _run(env, FakeBackend(lambda: env[3], script))
    assert res.failed == ["file:a.py", "summary"]
    assert "local-review design" in backend.labels


async def test_repo_identity_error_stops_run_after_first_backend_call(env, capsys: pytest.CaptureFixture[str]) -> None:
    cfg, _target, root, rdir, _ = env

    def script(label, cwd):
        raise RepoIdentityError("wrong repo")  # noqa: TRY003

    backend = FakeBackend(lambda: rdir, script)
    code = await lr.run_local_review(cfg, output_dir=root, backend=cast(Backend, backend))
    assert code == 1
    assert backend.labels == ["local-review file a.py"]
    assert "wrong repo" in capsys.readouterr().err


async def test_missing_file_output_gets_no_findings_line_and_empty_summary_fails(env) -> None:
    def script(label, cwd):
        if label.startswith("local-review file ") or label.endswith("summary"):
            return subprocess.CompletedProcess([], 0, "", "")
        return None

    _, res = await _run(env, FakeBackend(lambda: env[3], script))
    assert (env[3] / "files" / "a.py.md").read_text() == "No P0/P1 findings.\n"
    assert _m(env[3])["files"] == {"a.py": "done", "b.py": "done"}
    assert res.failed == ["summary"]


async def test_force_reruns_everything_and_warns_about_address_statuses(env, caplog: pytest.LogCaptureFixture) -> None:
    await _run(env)
    p = env[3] / "files" / "a.py.md"
    p.write_text(p.read_text().replace("status: open", "status: fixed"))
    with caplog.at_level(logging.WARNING):
        backend, res = await _run(env, force=True)
    assert len(backend.labels) == 4
    assert "1 fixed, 0 declined" in caplog.text
    assert res.ok


async def test_force_without_resolved_findings_does_not_warn(env, caplog: pytest.LogCaptureFixture) -> None:
    await _run(env)
    with caplog.at_level(logging.WARNING):
        await _run(env, force=True)
    assert "--force" not in caplog.text


async def test_guard_head_moved_stops_and_writes_manifest(env) -> None:
    repo = env[4]

    def script(label, cwd):
        if label == "local-review file a.py":
            (repo / "c.py").write_text("x")
            _git(repo, "add", "c.py")
            _git(repo, "commit", "-m", "sneaky")
        return None

    backend = FakeBackend(lambda: env[3], script)
    with pytest.raises(RepoMutatedError, match="HEAD moved"):
        await _run(env, backend)
    assert backend.labels == ["local-review file a.py"]
    m = _m(env[3])
    assert m["files"] == {"a.py": "failed"}
    assert (env[3] / "index.md").is_file()


async def test_guard_tracked_change_stops_but_untracked_is_ignored(env) -> None:
    repo = env[4]

    def untracked(label, cwd):
        (repo / "scratch.txt").write_text("x")
        return None

    _, res = await _run(env, FakeBackend(lambda: env[3], untracked))
    assert res.ok

    def tracked(label, cwd):
        (repo / "a.py").write_text("changed\n")
        return None

    backend = FakeBackend(lambda: env[3], tracked)
    with pytest.raises(RepoMutatedError, match=r"a\.py"):
        await _run(env, backend, force=True)
    assert len(backend.labels) == 1
    assert (repo / "a.py").read_text() == "changed\n"  # nothing was restored


async def test_no_writes_inside_repo(env) -> None:
    repo = env[4]
    await _run(env)
    assert _git(repo, "status", "--porcelain") == ""


async def test_output_dir_inside_repo_refused(env) -> None:
    cfg, target, _, _, repo = env
    with pytest.raises(LocalReviewError):
        await lr.run(cfg, target, output_root=repo / "out", backend=cast(Backend, FakeBackend(lambda: repo)))


# ---------------------------------------------------------------------------
# Package structure: acyclic submodules, isolation of findings/store, patch targets
# ---------------------------------------------------------------------------

SUBMODULES = ("types", "git", "prompts", "findings", "store", "review", "address")
PKG = "dotharness.pr_review.runners.local_review"


def _fresh_python(code: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)


@pytest.mark.parametrize("name", SUBMODULES)
def test_each_submodule_imports_alone_in_a_fresh_interpreter(name: str) -> None:
    proc = _fresh_python(f"import {PKG}.{name}")
    assert proc.returncode == 0, proc.stderr


@pytest.mark.parametrize("name", ["findings", "store"])
def test_findings_and_store_do_not_import_backend_lock_or_orchestrators(name: str) -> None:
    # The package `__init__` eagerly re-exports everything, so load the submodule under a stand-in
    # package (same `__path__`, no `__init__` code) to observe the submodule's own import graph.
    pkg_dir = str(Path(lr.__file__).parent)
    code = (
        f"import importlib, sys, types\n"
        f"pkg = types.ModuleType('{PKG}'); pkg.__path__ = [{pkg_dir!r}]; sys.modules['{PKG}'] = pkg\n"
        f"importlib.import_module('{PKG}.{name}')\n"
        "bad = [m for m in ('dotharness.pr_review.backend', 'dotharness.pr_review.lock', 'dotharness.pr_review.runners.review_prs', "
        "'dotharness.pr_review.runners.self_review', 'dotharness.pr_review.runners.address_comments', 'dotharness.pr_review.runners.focused_review', "
        f"'{PKG}.review', '{PKG}.address', '{PKG}.git', '{PKG}.prompts') if m in sys.modules]\n"
        f"assert '{PKG}.{name}' in sys.modules\n"
        "print(bad)\n"
        "sys.exit(1 if bad else 0)"
    )
    proc = _fresh_python(code)
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_no_bare_subprocess_run_in_package() -> None:
    pkg_dir = Path(lr.__file__).parent
    for path in pkg_dir.glob("*.py"):
        assert "subprocess.run(" not in path.read_text(encoding="utf-8"), path.name


async def test_backend_patch_on_address_module_reaches_review_run(env, monkeypatch: pytest.MonkeyPatch) -> None:
    from dotharness.pr_review.runners.local_review import address

    cfg, target, root, rdir, _ = env
    created: list[object] = []

    class Stub(FakeBackend):
        def __init__(self, *args, **kwargs) -> None:
            super().__init__(lambda: rdir)
            created.append(self)

    monkeypatch.setattr(address, "Backend", Stub)
    result = await lr.run(cfg, target, output_root=root)
    assert created, "patching address.Backend did not reach the backend factory used by review.run"
    assert result.ok


# ---------------------------------------------------------------------------
# Test-layer pass (own backend call before design; findings merged into design.md)
# ---------------------------------------------------------------------------

TL_FINDING = (
    "## Finding: Redundant integration test\n- severity: P1\n- file: tests/test_a.py\n- line: 3\n"
    "- status: open\n\nBody naming tests/test_logic.py::test_x."
)


class TestLayerBackend(FakeBackend):
    """FakeBackend whose test-layers call writes `tl_text` (when not None) to test-layers.md."""

    __test__ = False

    def __init__(self, review_dir_fn, script=None, tl_text: str | None = TL_FINDING + "\n") -> None:
        super().__init__(review_dir_fn, script)
        self.tl_text = tl_text

    async def run(self, prompt, cwd, opencode_dir=None, context=None):
        if context == "local-review test-layers":
            self.labels.append(context)
            if self.script:
                res = self.script(context, cwd)
                if res is not None:
                    return res
            if self.tl_text is not None:
                (self.review_dir_fn() / "test-layers.md").write_text(self.tl_text, encoding="utf-8")
            return subprocess.CompletedProcess([], 0, "", "")
        return await super().run(prompt, cwd, opencode_dir, context)


async def _env_with_test_file(env, enabled: bool = True, with_test: bool = True):
    cfg, _target, root, _rdir, repo = env
    if with_test:
        (repo / "tests").mkdir()
        (repo / "tests" / "test_a.py").write_text("def test_a(): pass\n")
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "tests")
    cfg.test_layer_review = LayerReviewConfig(enabled=enabled)
    target = await lr.check_preconditions(repo, output_root=root)
    rdir = review_dir_for(root, cfg.repo_slug, target.branch, target.head_sha)
    return cfg, target, root, rdir, repo


async def test_test_layers_pass_runs_before_design_and_merges_under_test_layers(env) -> None:
    env = await _env_with_test_file(env)
    backend, res = await _run(env, TestLayerBackend(lambda: env[3]))
    assert res.ok
    assert backend.labels[-3:] == ["local-review summary", "local-review test-layers", "local-review design"]
    design = (env[3] / "design.md").read_text()
    assert "## Test Layers\n\n## Finding: Redundant integration test" in design
    assert design.index("## Summary") < design.index("## Test Layers")
    assert "- id: design-" in design.split("## Test Layers")[1]
    assert not (env[3] / "test-layers.md").exists()
    assert "test-layers" not in _m(env[3])
    assert "test-layers" not in (env[3] / "index.md").read_text()


async def test_test_layers_empty_output_is_omitted_from_design(env) -> None:
    env = await _env_with_test_file(env)
    backend, _ = await _run(env, TestLayerBackend(lambda: env[3], tl_text=None))
    assert "local-review test-layers" in backend.labels
    assert "Test Layers" not in (env[3] / "design.md").read_text()


async def test_test_layers_non_p1_or_invalid_blocks_are_dropped(env) -> None:
    text = TL_FINDING.replace("P1", "P0") + "\n\n## Finding: Broken\n- severity: P1\n"
    env = await _env_with_test_file(env)
    await _run(env, TestLayerBackend(lambda: env[3], tl_text=text))
    assert "Test Layers" not in (env[3] / "design.md").read_text()


@pytest.mark.parametrize(("enabled", "with_test"), [(False, True), (True, False)])
async def test_test_layers_skipped_without_backend_call(env, enabled: bool, with_test: bool) -> None:
    env = await _env_with_test_file(env, enabled=enabled, with_test=with_test)
    backend, res = await _run(env, TestLayerBackend(lambda: env[3]))
    assert res.ok
    assert "local-review test-layers" not in backend.labels
    assert "local-review design" in backend.labels
    assert "Test Layers" not in (env[3] / "design.md").read_text()


@pytest.mark.parametrize("failure", ["exit", "timeout"])
async def test_test_layers_failure_does_not_block_design(env, failure: str) -> None:
    def script(label, cwd):
        if label != "local-review test-layers":
            return None
        if failure == "timeout":
            raise subprocess.TimeoutExpired("x", 1)
        return subprocess.CompletedProcess([], 1, "", "boom")

    env = await _env_with_test_file(env)
    backend, res = await _run(env, TestLayerBackend(lambda: env[3], script))
    assert res.ok
    assert res.failed == []
    assert backend.labels[-1] == "local-review design"
    assert _m(env[3])["design"] == "done"
    assert "Test Layers" not in (env[3] / "design.md").read_text()


async def test_test_layers_not_rerun_when_design_done(env) -> None:
    env = await _env_with_test_file(env)
    await _run(env, TestLayerBackend(lambda: env[3]))
    backend, _ = await _run(env, TestLayerBackend(lambda: env[3]))
    assert backend.labels == []


async def test_old_manifest_without_test_layers_loads_and_resumes(env) -> None:
    env = await _env_with_test_file(env)
    await _run(env, TestLayerBackend(lambda: env[3]))
    m = _m(env[3])
    assert set(m) == {"version", "branch", "base_ref", "base_sha", "head_sha", "files", "summary", "design"}
    m.pop("design")
    write_manifest(env[3], m)
    backend, res = await _run(env, TestLayerBackend(lambda: env[3]))
    assert res.ok
    assert backend.labels == ["local-review test-layers", "local-review design"]


def test_test_layers_prompt_assembles_and_template_is_p1_only(tmp_path: Path) -> None:
    out = tmp_path / "o.md"
    p = lr_prompts.build_test_layers_prompt("T {OUTPUT_FILE}", out, "\n\nDIFFS", "\n\nRepo: r", "GUIDE", "SONAR")
    assert str(out.resolve()) in p
    assert "DIFFS" in p
    assert "## Additional Review Guide\nGUIDE" in p
    assert lr_prompts.TEST_LAYERS_TEMPLATE in lr_prompts.REVIEW_TEMPLATES
    text = (KNOWLEDGE / lr_prompts.TEST_LAYERS_TEMPLATE).read_text(encoding="utf-8")
    assert "- severity: P1\n" in text
    assert "P0" not in text.split("### Findings")[1].split("```")[1]


# ---------------------------------------------------------------------------
# Convention pass (own manifest entry and output file; never merged into design.md)
# ---------------------------------------------------------------------------

CONV_P2 = "## Finding: Rule broken\n- severity: P2\n- file: a.py\n- line: 1\n- status: open\n\nAGENTS.md: 'be tidy'."


class ConventionsBackend(FakeBackend):
    """FakeBackend whose conventions call writes `text` to conventions.md (or nothing when None)."""

    def __init__(self, review_dir_fn, script=None, text: str | None = CONV_P2 + "\n\n## Summary\nx\n") -> None:
        super().__init__(review_dir_fn, script)
        self.text = text
        self.prompts: list[str] = []

    async def run(self, prompt, cwd, opencode_dir=None, context=None):
        if context == "local-review conventions":
            self.labels.append(context)
            self.prompts.append(prompt)
            if self.script:
                res = self.script(context, cwd)
                if res is not None:
                    return res
            if self.text is not None:
                (self.review_dir_fn() / "conventions.md").write_text(self.text, encoding="utf-8")
            return subprocess.CompletedProcess([], 0, "", "")
        return await super().run(prompt, cwd, opencode_dir, context)


async def _env_with_agents_md(env, enabled: bool = True, doc: bool = True):
    cfg, _target, root, _rdir, repo = env
    if doc:
        _git(repo, "checkout", "main")
        (repo / "AGENTS.md").write_text("# Rules\n\nbe tidy\n")
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "agents")
        _git(repo, "checkout", "feature/x")
        _git(repo, "rebase", "main")
    cfg.convention_docs.enabled = enabled
    target = await lr.check_preconditions(repo, output_root=root)
    rdir = review_dir_for(root, cfg.repo_slug, target.branch, target.head_sha)
    return cfg, target, root, rdir, repo


async def test_conventions_pass_is_its_own_entry_after_design_and_not_merged(env) -> None:
    env = await _env_with_agents_md(env)
    backend, res = await _run(env, ConventionsBackend(lambda: env[3]))
    assert res.ok
    assert backend.labels[-2:] == ["local-review design", "local-review conventions"]
    assert "conventions" in res.ran
    m = _m(env[3])
    assert m["conventions"] == "done"
    conv = (env[3] / "conventions.md").read_text()
    assert "- severity: P2" in conv
    assert "- id: conventions-" in conv
    design = (env[3] / "design.md").read_text()
    assert "Rule broken" not in design
    assert "[Conventions](conventions.md): done" in (env[3] / "index.md").read_text()
    prompt = backend.prompts[0]
    assert "## Repository Conventions\n\n### AGENTS.md\n\n# Rules" in prompt
    assert str((env[3] / "conventions.md").resolve()) in prompt
    assert "## Diff" in prompt or "a.py" in prompt


async def test_conventions_pass_skipped_when_done_and_reruns_when_failed(env) -> None:
    env = await _env_with_agents_md(env)
    await _run(env, ConventionsBackend(lambda: env[3]))
    backend, res = await _run(env, ConventionsBackend(lambda: env[3]))
    assert backend.labels == []
    assert "conventions" in res.skipped

    m = _m(env[3])
    m["conventions"] = "failed"
    write_manifest(env[3], m)
    backend, res = await _run(env, ConventionsBackend(lambda: env[3]))
    assert backend.labels == ["local-review conventions"]
    assert res.ran == ["conventions"]
    assert _m(env[3])["conventions"] == "done"


@pytest.mark.parametrize("failure", ["exit", "empty"])
async def test_conventions_failure_is_recorded_failed_and_fails_run(env, failure: str) -> None:
    env = await _env_with_agents_md(env)
    if failure == "exit":
        backend = ConventionsBackend(
            lambda: env[3],
            lambda label, cwd: (
                subprocess.CompletedProcess([], 1, "", "boom") if label.endswith("conventions") else None
            ),
        )
    else:
        backend = ConventionsBackend(lambda: env[3], text=None)
    _, res = await _run(env, backend)
    assert res.failed == ["conventions"]
    assert not res.ok
    m = _m(env[3])
    assert (m["conventions"], m["design"]) == ("failed", "done")
    backend, res = await _run(env, ConventionsBackend(lambda: env[3]))
    assert backend.labels == ["local-review conventions"]
    assert res.ok


@pytest.mark.parametrize(("enabled", "doc"), [(False, True), (True, False)])
async def test_conventions_pass_skipped_without_call_or_manifest_entry(env, enabled: bool, doc: bool) -> None:
    env = await _env_with_agents_md(env, enabled=enabled, doc=doc)
    backend, res = await _run(env, ConventionsBackend(lambda: env[3]))
    assert res.ok
    assert "local-review conventions" not in backend.labels
    assert "conventions" not in _m(env[3])
    assert "conventions" not in res.ran + res.skipped


async def test_conventions_docs_come_from_the_base_not_the_working_tree(env) -> None:
    env = await _env_with_agents_md(env)
    _git(env[4], "checkout", "feature/x")
    (env[4] / "AGENTS.md").write_text("# Rules\n\nEDITED ON HEAD\n")
    _git(env[4], "add", ".")
    _git(env[4], "commit", "-m", "edit docs")
    env = await _env_with_agents_md(env, doc=False)
    backend, _ = await _run(env, ConventionsBackend(lambda: env[3]))
    rules = backend.prompts[0].split("## Repository Conventions")[1].split("\n\n@")[0]
    assert "be tidy" in rules
    assert "EDITED ON HEAD" not in rules


def test_conventions_prompt_assembles(tmp_path: Path) -> None:
    out = tmp_path / "o.md"
    p = lr_prompts.build_conventions_prompt(
        "C {OUTPUT_FILE}", out, "RULES", "\n\nDIFFS", "\n\nRepo: r", "GUIDE", "SONAR"
    )
    assert str(out.resolve()) in p
    assert p.index("## Repository Conventions\n\nRULES") < p.index("DIFFS") < p.index("Repo: r")
    assert "## Additional Review Guide\nGUIDE" in p
    assert "## Static Analysis\nSONAR" in p
    assert lr_prompts.CONVENTIONS_TEMPLATE in lr_prompts.REVIEW_TEMPLATES
