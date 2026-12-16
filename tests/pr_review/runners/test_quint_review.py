"""Tests for the Quint triage step and validator, with fake backends (no live Quint or backend)."""

import json
import os
import subprocess
from pathlib import Path

import pytest

from dotharness.code_host.prompts import render_prompt
from dotharness.pr_review.config import QuintConfig
from dotharness.pr_review.runners import quint_review as qr
from dotharness.pr_review.runners.common import QUINT_REVIEW_MARKER

KNOWLEDGE = Path(qr.__file__).parents[2] / "knowledge" / "pr-review"
CHANGED = ["src/a.py", "src/b.py"]


class FakeBackend:
    def __init__(self, stdout: str = "", returncode: int = 0, exc: Exception | None = None):
        self.stdout, self.returncode, self.exc = stdout, returncode, exc
        self.runs: list[tuple[str, str, str | None]] = []

    async def run(self, instructions, cwd, opencode_dir=None, context=None):
        self.runs.append((instructions, cwd, context))
        if self.exc:
            raise self.exc
        return subprocess.CompletedProcess(["fake"], self.returncode, self.stdout.encode(), b"")


class Env:
    def __init__(self, backend: FakeBackend, existing=("src/a.py", "src/b.py", "src/c.py")):
        self.backend, self.existing = backend, set(existing)
        self.phases: list[str] = []
        self.comments: list[str] = []

    def backend_for(self, step):
        self.phases.append(step)
        return self.backend

    async def path_exists(self, path):
        return path in self.existing

    async def post(self, body):
        self.comments.append(body)

    async def run(self, quint=None, changed=CHANGED):
        return await qr.triage(
            quint or QuintConfig(),
            self.backend_for,
            knowledge_dir=KNOWLEDGE,
            changed_files=changed,
            pr_context="ctx",
            cwd="/clone",
            path_exists=self.path_exists,
            post_comment=self.post,
        )


def entry(path="src/a.py", changed=True, **kw):
    return {"path": path, "changed": changed, "why": "w", "behaviour": "b", **kw}


def model_reply(*files):
    return json.dumps({"verdict": "model", "reason": "r", "files": list(files)})


def test_template_renders_and_says_skip_when_unsure():
    text = render_prompt((KNOWLEDGE / qr.TRIAGE_TEMPLATE).read_text(), {})
    assert "unsure" in text and "`skip`" in text and "dotharness-review" not in text


def test_glob_gate():
    assert qr.is_eligible(["x"], [])
    assert qr.is_eligible(["src/a/b.py"], ["src/**/*.py"])
    assert qr.is_eligible(["src/b.py"], ["src/**/*.py"])
    assert not qr.is_eligible(["docs/a.md", "src/a.txt"], ["src/**/*.py"])
    assert not qr.is_eligible(["src/a/b.py"], ["src/*.py"])


async def test_not_eligible_makes_no_call():
    env = Env(FakeBackend(model_reply(entry())))
    res = await env.run(QuintConfig(paths=["docs/**"]))
    assert res == qr.TriageSkip("no changed file matches the configured paths", eligible=False)
    assert env.phases == [] and env.backend.runs == [] and env.comments == []


async def test_eligible_makes_exactly_one_triage_call():
    env = Env(FakeBackend(model_reply(entry())))
    res = await env.run(QuintConfig(paths=["src/**"]))
    assert env.phases == ["quint_triage"] and len(env.backend.runs) == 1
    assert env.backend.runs[0][1:] == ("/clone", "ctx")
    assert isinstance(res, qr.TriageModel) and res.files == (qr.SelectedFile("src/a.py", True, "w", "b"),)
    assert env.comments == []


async def test_skip_posts_one_marker_comment_and_no_more_calls():
    env = Env(FakeBackend('```json\n{"verdict": "skip", "reason": "docs only"}\n```'))
    res = await env.run()
    assert res == qr.TriageSkip("docs only")
    assert env.comments == [f"not modelled: docs only\n\n{QUINT_REVIEW_MARKER}"]
    assert env.phases == ["quint_triage"] and len(env.backend.runs) == 1


async def test_max_files_keeps_first_n():
    env = Env(FakeBackend(model_reply(entry("src/a.py"), entry("src/b.py"), entry("src/c.py", changed=False))))
    res = await env.run(QuintConfig(max_files=2))
    assert [f.path for f in res.files] == ["src/a.py", "src/b.py"]


async def test_paths_beyond_cap_are_still_validated():
    env = Env(FakeBackend(model_reply(entry("src/a.py"), entry("src/missing.py", changed=False))))
    with pytest.raises(qr.TriageError):
        await env.run(QuintConfig(max_files=1))


@pytest.mark.parametrize(
    "reply",
    [
        {"verdict": "maybe", "reason": "r"},  # verdict rule
        {"reason": "r"},
        {"verdict": "skip"},  # Q-2
        {"verdict": "skip", "reason": "  "},
        {"verdict": "model", "reason": "r", "files": []},  # Q-1
        {"verdict": "model", "reason": "r"},
        {"verdict": "model", "reason": "r", "files": [entry("src/missing.py", changed=False)]},  # exists rule
        {"verdict": "model", "reason": "r", "files": [{"path": "src/a.py", "why": "w", "behaviour": "b"}]},
        {"verdict": "model", "reason": "r", "files": [entry(why="")]},
        {"verdict": "model", "reason": "r", "files": [entry(changed="yes")]},
        {"verdict": "model", "reason": "r", "files": [entry("src/c.py", changed=True)]},  # changed vs diff
        {"verdict": "model", "reason": "r", "files": [entry("src/a.py", changed=False)]},
        {"verdict": "model", "reason": "r", "files": ["src/a.py"]},
    ],
)
async def test_validator_rejects(reply):
    env = Env(FakeBackend(json.dumps(reply)))
    with pytest.raises(qr.TriageError):
        await env.run()
    assert env.comments == []


async def test_validator_accepts_unchanged_context_file():
    env = Env(FakeBackend(model_reply(entry("src/c.py", changed=False))))
    res = await env.run()
    assert res.files[0].path == "src/c.py" and not res.files[0].changed


@pytest.mark.parametrize(
    "backend",
    [FakeBackend("not json"), FakeBackend("", returncode=1), FakeBackend(exc=subprocess.TimeoutExpired("b", 1))],
)
async def test_failed_run_raises(backend):
    with pytest.raises(qr.TriageError):
        await Env(backend).run()


async def test_git_path_exists_is_read_only_and_rejects_odd_paths(tmp_path):
    exists = qr.git_path_exists(str(tmp_path), {})
    assert not await exists("../x") and not await exists("/etc/passwd") and not await exists("-x")
    git = ["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run([*git, "init", "-q"], check=True)
    (tmp_path / "f.txt").write_text("x")
    subprocess.run([*git, "add", "f.txt"], check=True)
    subprocess.run([*git, "commit", "-qm", "m"], check=True)
    exists = qr.git_path_exists(str(tmp_path), {"PATH": os.environ["PATH"]})
    assert await exists("f.txt") and not await exists("nope.txt")
