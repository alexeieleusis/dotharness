"""Tests for the Quint triage step and validator, with fake backends (no live Quint or backend)."""

import asyncio
import contextlib
import json
import logging
import os
import subprocess
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from dotharness.code_host.errors import CodeHostError
from dotharness.code_host.prompts import render_prompt
from dotharness.pr_review.config import QuintConfig
from dotharness.pr_review.runners import quint_analysis as qa
from dotharness.pr_review.runners import quint_review as qr
from dotharness.pr_review.runners.common import QUINT_REVIEW_MARKER
from dotharness.pr_review.runners.common.markers import QUINT_INCOMPLETE_MARKER
from dotharness.pr_review.runners.quint_analysis import (
    AnalysisResult,
    CheckRecord,
    InvariantOutcome,
    TypecheckResult,
    WitnessOutcome,
)
from dotharness.pr_review.runners.quint_env import ApalacheServer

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


# --- typecheck repair loop ---


class FakeTypecheck:
    """Fake analysis helper typecheck: passes on the call numbers in ``pass_on`` (1-based)."""

    def __init__(self, pass_on: set[int], timed_out: bool = False):
        self.pass_on, self.calls = pass_on, 0
        self.timed_out = timed_out

    def __call__(self, spec):
        self.calls += 1
        if self.calls in self.pass_on:
            return TypecheckResult(True)
        return TypecheckResult(False, f"QNT404 secret error {self.calls}", self.timed_out)


class RepairEnv:
    def __init__(self, pass_on, agent: FakeBackend | None = None):
        self.tc = FakeTypecheck(pass_on)
        self.agent = agent or FakeBackend()
        self.prompts: list[str] = []

    def build(self, error_text):
        self.prompts.append(error_text)
        return f"repair: {error_text}"

    async def run_agent(self, prompt):
        return await self.agent.run(prompt, "work")

    async def go(self):
        return await qr.typecheck_with_repair(
            Path("work/m.qnt"), typecheck=self.tc, build_repair_prompt=self.build, run_agent=self.run_agent
        )


async def test_repair_passes_first_check_without_agent_call():
    env = RepairEnv({1})
    res = await env.go()
    assert res == qr.RepairResult(True, 0, 1)
    assert env.agent.runs == []


@pytest.mark.parametrize("rounds", [1, 2, 3])
async def test_repair_passes_after_n_rounds(rounds):
    env = RepairEnv({rounds + 1})
    res = await env.go()
    assert res == qr.RepairResult(True, rounds, rounds + 1)
    assert len(env.agent.runs) == rounds
    assert env.tc.calls == rounds + 1


async def test_repair_fails_after_three_rounds_with_no_further_calls():
    env = RepairEnv(set())
    res = await env.go()
    assert res == qr.RepairResult(False, 3, 4)
    assert len(env.agent.runs) == 3
    assert env.tc.calls == 4


async def test_error_text_reaches_prompt_callable_and_agent():
    env = RepairEnv({3})
    await env.go()
    assert env.prompts == ["QNT404 secret error 1", "QNT404 secret error 2"]
    assert env.agent.runs[0][0] == "repair: QNT404 secret error 1"


async def test_failure_result_holds_no_error_text(caplog):
    env = RepairEnv(set())
    with caplog.at_level("DEBUG"):
        res = await env.go()
    assert "QNT404" not in repr(res)
    assert "QNT404" not in caplog.text


async def test_each_call_gets_fresh_rounds():
    env = RepairEnv({2, 6})
    first = await env.go()
    env.tc.calls = 4  # next typecheck is call 5; passes on 6
    second = await env.go()
    assert first.repair_rounds == 1
    assert second.repair_rounds == 1


@pytest.mark.parametrize("agent", [FakeBackend(returncode=1), FakeBackend(exc=subprocess.TimeoutExpired("x", 1))])
async def test_agent_failure_raises_repair_error_without_output(agent):
    env = RepairEnv(set(), agent)
    with pytest.raises(qr.RepairError) as ei:
        await env.go()
    assert "QNT404" not in str(ei.value)
    assert env.tc.calls == 1


# --- per-file spec step ---


def sel(path):
    return qr.SelectedFile(path, True, "why-" + path, "behaviour-" + path)


class SpecBackend:
    """Fake backend: writes the spec named in the prompt (like the agent would), unless told to fail."""

    def __init__(self, fail=None, write=True, exc=None):
        self.fail, self.write, self.exc = fail or {}, write, exc or {}
        self.runs: list[tuple[str, str, str | None]] = []

    async def run(self, instructions, cwd, opencode_dir=None, context=None):
        self.runs.append((instructions, cwd, context))
        for key, e in self.exc.items():
            if key in instructions:
                raise e
        code = next((c for k, c in self.fail.items() if k in instructions), 0)
        for marker in ("Write the spec to exactly this path: ", "Write the contract module to exactly this path: "):
            if self.write and code == 0 and marker in instructions:
                line = next(ln for ln in instructions.splitlines() if marker in ln)
                Path(line.split(marker)[1]).write_text("module m {}")
        return subprocess.CompletedProcess(["fake"], code, b"secret backend output", b"")


class SpecEnv:
    def __init__(self, tmp_path, backend=None, repair_passes=True):
        self.temp = tmp_path / "tmp"
        self.temp.mkdir()
        self.backend = backend or SpecBackend()
        self.phases: list[str] = []
        self.repairs: list[Path] = []
        self.repair_passes = repair_passes

    def backend_for(self, step):
        self.phases.append(step)
        return self.backend

    async def repair(self, spec, *, typecheck, build_repair_prompt, run_agent):
        self.repairs.append(spec)
        return qr.RepairResult(self.repair_passes, 0, 1)

    async def go(self, files, quint=None):
        return await qr.write_specs(
            quint or QuintConfig(),
            self.backend_for,
            knowledge_dir=KNOWLEDGE,
            files=files,
            pr_context="ctx",
            clone_dir="/clone",
            skills_dir=Path("/vendor/quint/skills"),
            temp_dir=self.temp,
            typecheck=lambda p: TypecheckResult(True),
            repair_loop=self.repair,
        )


def test_spec_template_has_required_instructions():
    text = (KNOWLEDGE / qr.SPEC_TEMPLATE).read_text()
    assert render_prompt(text, {}) == text
    for word in ("not ask questions", "ASSUMPTION", "`observation` keyword", "@source", "NOT FROM CODE"):
        assert word in text
    for name in qr.SKILL_NAMES:
        assert name in text


async def test_one_call_per_file_with_spec_phase_and_cap(tmp_path):
    env = SpecEnv(tmp_path)
    out = await env.go([sel("src/a.py"), sel("src/b.py"), sel("src/c.py")], QuintConfig(max_files=2))
    assert env.phases == ["quint_spec"]
    assert len(env.backend.runs) == 2 and len(out) == 2
    assert [o.file.path for o in out] == ["src/a.py", "src/b.py"]
    assert all(o.ok and o.spec and o.spec.is_file() for o in out)


async def test_repair_loop_called_once_per_spec_and_after_write(tmp_path):
    env = SpecEnv(tmp_path)
    out = await env.go([sel("src/a.py"), sel("src/b.py")])
    assert env.repairs == [o.spec for o in out]
    assert all(o.repair == qr.RepairResult(True, 0, 1) for o in out)


async def test_prompt_content_and_confinement(tmp_path):
    env = SpecEnv(tmp_path)
    (out,) = await env.go([sel("../../etc/passwd")])
    prompt, cwd, context = env.backend.runs[0]
    assert cwd == str(env.temp) and context == "ctx"
    assert out.spec is not None and out.spec.parent == env.temp
    assert str(out.spec) in prompt and "behaviour-../../etc/passwd" in prompt
    for name in qr.SKILL_NAMES:
        assert f"/vendor/quint/skills/{name}" in prompt
    assert "Repository checkout (read-only): /clone" in prompt
    assert "ASSUMPTION" in prompt


def test_spec_paths_are_distinct_and_inside_temp_dir(tmp_path):
    a = qr.spec_path_for(tmp_path, 1, "a/b.py")
    b = qr.spec_path_for(tmp_path, 2, "a_b.py")
    assert a != b and a.parent == b.parent == tmp_path and a.suffix == ".qnt"


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"fail": {"src/a.py": 1}}, "spec call failed"),
        ({"exc": {"src/a.py": subprocess.TimeoutExpired("x", 1)}}, "spec call timed out"),
    ],
)
async def test_backend_failure_on_one_file_does_not_stop_the_rest(tmp_path, kwargs, reason):
    env = SpecEnv(tmp_path, SpecBackend(**kwargs))
    out = await env.go([sel("src/a.py"), sel("src/b.py")])
    assert [o.ok for o in out] == [False, True]
    assert out[0].failure == reason and out[0].spec is None and out[0].repair is None
    assert len(env.backend.runs) == 2 and env.repairs == [out[1].spec]
    assert "secret" not in repr(out)


async def test_missing_spec_file_is_a_failure_without_repair(tmp_path):
    env = SpecEnv(tmp_path, SpecBackend(write=False))
    (out,) = await env.go([sel("src/a.py")])
    assert out.failure == "spec call wrote no spec file" and env.repairs == []


async def test_failed_repair_is_recorded_per_file(tmp_path):
    env = SpecEnv(tmp_path, repair_passes=False)
    out = await env.go([sel("src/a.py"), sel("src/b.py")])
    assert [o.failure for o in out] == ["spec did not typecheck after repair"] * 2
    assert len(env.repairs) == 2


async def test_repair_error_on_one_file_does_not_stop_the_rest(tmp_path):
    env = SpecEnv(tmp_path)
    calls = []
    failure = qr.RepairError("repair call failed")

    async def repair(spec, **kw):
        calls.append(spec)
        if len(calls) == 1:
            raise failure
        return qr.RepairResult(True, 0, 1)

    env.repair = repair
    out = await env.go([sel("src/a.py"), sel("src/b.py")])
    assert [o.failure for o in out] == ["repair call failed", None] and len(calls) == 2


async def test_default_repair_loop_runs_real_helper_with_error_text_to_agent_only(tmp_path):
    env = SpecEnv(tmp_path)
    seen = []

    def typecheck(p):
        seen.append(p)
        return TypecheckResult(len(seen) > 1, "QNT404 bad thing")

    out = await qr.write_specs(
        QuintConfig(),
        env.backend_for,
        knowledge_dir=KNOWLEDGE,
        files=[sel("src/a.py")],
        pr_context="ctx",
        clone_dir="/clone",
        skills_dir=Path("/s"),
        temp_dir=env.temp,
        typecheck=typecheck,
    )
    assert out[0].ok and out[0].repair == qr.RepairResult(True, 1, 2)
    assert len(env.backend.runs) == 2 and "QNT404 bad thing" in env.backend.runs[1][0]
    assert str(out[0].spec) in env.backend.runs[1][0] and "QNT404" not in repr(out)


# --- integrate step ---


class IntegrateBackend:
    """Fake backend: writes the model named in the prompt, unless told to fail or to write ``content``."""

    def __init__(self, code=0, write=True, exc=None, content="module m { val inv1 = true\n observation witA = true }"):
        self.code, self.write, self.exc, self.content = code, write, exc, content
        self.runs: list[tuple[str, str, str | None]] = []

    async def run(self, instructions, cwd, opencode_dir=None, context=None):
        self.runs.append((instructions, cwd, context))
        if self.exc:
            raise self.exc
        marker = "Write the integration model to exactly this path, or write nothing if there is no cross-component property: "
        if self.write and self.code == 0 and marker in instructions:
            line = next(ln for ln in instructions.splitlines() if marker in ln)
            Path(line.split(marker)[1]).write_text(self.content)
        return subprocess.CompletedProcess(["fake"], self.code, b"secret backend output", b"")


class IntegrateEnv:
    def __init__(self, tmp_path, backend=None, repair_passes=True):
        self.temp = tmp_path / "tmp"
        self.temp.mkdir()
        self.specs = [self.temp / "01_a.qnt", self.temp / "02_b.qnt"]
        for s in self.specs:
            s.write_text("module x {}")
        self.backend = backend or IntegrateBackend()
        self.phases: list[str] = []
        self.repairs: list[Path] = []
        self.repair_passes = repair_passes

    def backend_for(self, step):
        self.phases.append(step)
        return self.backend

    async def repair(self, spec, *, typecheck, build_repair_prompt, run_agent):
        self.repairs.append(spec)
        return qr.RepairResult(self.repair_passes, 0, 1)

    async def go(self, specs=None, required_names=()):
        return await qr.integrate_specs(
            self.backend_for,
            knowledge_dir=KNOWLEDGE,
            specs=self.specs if specs is None else specs,
            pr_context="ctx",
            clone_dir="/clone",
            skills_dir=Path("/vendor/quint/skills"),
            temp_dir=self.temp,
            typecheck=lambda p: TypecheckResult(True),
            required_names=required_names,
            repair_loop=self.repair,
        )


def test_integrate_template_has_required_instructions():
    text = (KNOWLEDGE / qr.INTEGRATE_TEMPLATE).read_text()
    assert render_prompt(text, {}) == text
    for word in ("not ask questions", "ASSUMPTION", "observation", "invariant", "imports", "write nothing"):
        assert word in text
    for name in qr.SKILL_NAMES:
        assert name in text


async def test_integrate_makes_one_call_with_phase_and_writes_in_temp_dir(tmp_path):
    env = IntegrateEnv(tmp_path)
    out = await env.go()
    assert env.phases == ["quint_integrate"] and len(env.backend.runs) == 1
    prompt, cwd, context = env.backend.runs[0]
    assert cwd == str(env.temp) and context == "ctx"
    assert out.ok and out.model == env.temp / "integration.qnt" and out.model.is_file()
    assert [p.name for p in env.temp.iterdir() if p not in env.specs] == ["integration.qnt"]
    assert str(env.temp / "integration.qnt") in prompt and "/clone" in prompt
    assert all(str(s) in prompt for s in env.specs)
    assert env.repairs == [out.model] and out.repair == qr.RepairResult(True, 0, 1)


async def test_integrate_no_input_makes_no_call(tmp_path):
    env = IntegrateEnv(tmp_path)
    out = await env.go(specs=[])
    assert not out.ok and out.failure == "no specs to integrate"
    assert env.phases == [] and env.backend.runs == []


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"code": 1}, "integrate call failed"),
        ({"exc": subprocess.TimeoutExpired("x", 1)}, "integrate call timed out"),
    ],
)
async def test_integrate_call_failures_are_fixed_reasons(tmp_path, kwargs, reason):
    env = IntegrateEnv(tmp_path, IntegrateBackend(**kwargs))
    out = await env.go()
    assert out.failure == reason and not out.ok and out.repair is None and env.repairs == []
    assert "secret" not in repr(out)


async def test_integrate_without_cross_component_property_writes_nothing_and_is_not_a_failure(tmp_path):
    env = IntegrateEnv(tmp_path, IntegrateBackend(write=False))
    out = await env.go()
    assert out.ok and out.model is None and out.repair is None and env.repairs == []


async def test_integrate_one_module_makes_no_call(tmp_path):
    env = IntegrateEnv(tmp_path)
    out = await env.go(specs=env.specs[:1])
    assert out.ok and out.model is None and env.phases == [] and env.backend.runs == []


def test_integrate_template_is_the_renamed_file_and_the_old_one_is_gone():
    assert qr.INTEGRATE_TEMPLATE == "review-quint-integrate.md"
    assert not (KNOWLEDGE / "review-quint-consolidate.md").exists()


async def test_integrate_failed_repair_is_the_failure_result(tmp_path):
    env = IntegrateEnv(tmp_path, repair_passes=False)
    out = await env.go()
    assert not out.ok and out.failure == "integration model did not typecheck after repair"
    assert out.repair == qr.RepairResult(False, 0, 1)


FAILED = "repair call failed"


async def test_integrate_repair_error_is_recorded(tmp_path):
    env = IntegrateEnv(tmp_path)

    async def repair(spec, **kw):
        raise qr.RepairError(FAILED)

    env.repair = repair
    out = await env.go()
    assert out.failure == "repair call failed" and out.repair is None


async def test_integrate_runs_real_repair_loop_error_text_to_agent_only(tmp_path):
    env = IntegrateEnv(tmp_path)
    seen = []

    def typecheck(p):
        seen.append(p)
        return TypecheckResult(len(seen) > 1, "QNT404 bad thing")

    out = await qr.integrate_specs(
        env.backend_for,
        knowledge_dir=KNOWLEDGE,
        specs=env.specs,
        pr_context="ctx",
        clone_dir="/clone",
        skills_dir=Path("/s"),
        temp_dir=env.temp,
        typecheck=typecheck,
    )
    assert out.ok and out.repair == qr.RepairResult(True, 1, 2)
    assert len(env.backend.runs) == 2 and "QNT404 bad thing" in env.backend.runs[1][0]
    assert str(out.model) in env.backend.runs[1][0] and "QNT404" not in repr(out)


async def test_integrate_fails_after_three_rounds_with_real_loop(tmp_path):
    env = IntegrateEnv(tmp_path)
    out = await qr.integrate_specs(
        env.backend_for,
        knowledge_dir=KNOWLEDGE,
        specs=env.specs,
        pr_context="ctx",
        clone_dir="/clone",
        skills_dir=Path("/s"),
        temp_dir=env.temp,
        typecheck=lambda p: TypecheckResult(False, "QNT404 bad"),
    )
    assert not out.ok and out.repair == qr.RepairResult(False, 3, 4)
    assert len(env.backend.runs) == 1 + 3


async def test_integrate_keeps_required_names(tmp_path):
    env = IntegrateEnv(tmp_path)
    ok = await env.go(required_names=["inv1", "witA"])
    assert ok.ok
    lost = await env.go(required_names=["inv1", "witA", "inv2"])
    assert lost.failure == "integration model lost an invariant or observation"
    assert "inv2" not in repr(lost)


def test_missing_names_matches_whole_words(tmp_path):
    model = tmp_path / "m.qnt"
    model.write_text("val inv10 = true\nobservation witA = true")
    assert qr.missing_names(model, ["inv1", "witA", "inv10"]) == ["inv1"]


# --- report step, failure semantics, timeouts, pilot logging ---

QUINT_ERR = "QNT404 secret quint error text"
SPEC_TEXT = "// ASSUMPTION: queue is bounded\nmodule m {\n val inv1 = true\n observation witA = true\n}"
DISCLOSURE = (
    "These findings come from an agent-written model of the change, not from the code itself or from running it."
)


class ApiDown(Exception):
    pass


class NamedBackend:
    backend_name = "fakebackend"

    def __init__(self, inner):
        self.inner = inner

    async def run(self, *a, **kw):
        return await self.inner.run(*a, **kw)


class SpecWriter(SpecBackend):
    async def run(self, instructions, cwd, opencode_dir=None, context=None):
        done = await super().run(instructions, cwd, opencode_dir, context)
        marker = "Write the spec to exactly this path: "
        if done.returncode == 0 and marker in instructions:
            line = next(ln for ln in instructions.splitlines() if marker in ln)
            Path(line.split(marker)[1]).write_text(SPEC_TEXT)
        return done


class ReportBackend:
    def __init__(self, code=0, post=True, hang=False):
        self.code, self.post, self.hang = code, post, hang
        self.runs: list[tuple[str, str, str | None]] = []
        self.posted = False
        self.cancelled = False

    async def run(self, instructions, cwd, opencode_dir=None, context=None):
        self.runs.append((instructions, cwd, context))
        if self.hang:
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                self.cancelled = True
                raise
        self.posted = self.post and self.code == 0
        return subprocess.CompletedProcess(["fake"], self.code, b"", b"")


class FakeTC:
    def __init__(self, fail_for=None):
        self.fail_for = fail_for

    def __call__(self, path, cfg, binary=None):
        if self.fail_for and self.fail_for in str(path):
            return TypecheckResult(False, QUINT_ERR)
        return TypecheckResult(True)


def good_analysis(**kw):
    base: dict[str, Any] = {
        "typecheck": TypecheckResult(True),
        "invariants": [InvariantOutcome("inv1", False)],
        "witnesses": [WitnessOutcome("witA", True)],
        "verify": "ok",
        "durations": {"typecheck": 0.1},
    }
    return AnalysisResult(**{**base, **kw})


class PassEnv:
    def __init__(self, tmp_path, analysis=None, tc=None, triage_reply=None, report=None, **backends):
        self.tmp = tmp_path
        self.comments: list[str] = []
        self.analysis_calls = 0
        self.analysed: list[Path] = []
        self.analyse_kwargs: list[dict[str, Any]] = []
        self.servers: list[bool] = []
        self.analysis = analysis or good_analysis()
        self.tc = tc or FakeTC()
        self.report = report or ReportBackend()
        self.by_phase = {
            "quint_triage": NamedBackend(
                FakeBackend(triage_reply or model_reply(entry("src/a.py"), entry("src/b.py")))
            ),
            "quint_spec": NamedBackend(SpecWriter()),
            "quint_integrate": NamedBackend(IntegrateBackend(content=SPEC_TEXT)),
            "quint_report": NamedBackend(self.report),
        }
        self.by_phase.update({k: NamedBackend(v) for k, v in backends.items()})
        self.phases: list[str] = []

    def backend_for(self, step):
        self.phases.append(step)
        return self.by_phase[step]

    @contextlib.contextmanager
    def apalache(self, cfg, *, java_available):
        self.servers.append(java_available)
        yield ApalacheServer(endpoint="localhost:1")

    def analyse(self, model, cfg, **kw):
        self.analysis_calls += 1
        self.analysed.append(model)
        self.analyse_kwargs.append(kw)
        if isinstance(self.analysis, Exception):
            raise self.analysis
        return self.analysis

    async def post(self, body):
        self.comments.append(body)

    async def has_comment(self):
        return self.report.posted

    async def exists(self, path):
        return True

    async def go(self, quint=None, **kw):
        args: dict[str, Any] = {
            "knowledge_dir": KNOWLEDGE,
            "pr_number": 7,
            "changed_files": CHANGED,
            "pr_context": "ctx",
            "clone_dir": "/clone",
            "skills_dir": Path("/vendor/quint/skills"),
            "java_available": True,
            "path_exists": self.exists,
            "post_comment": self.post,
            "has_comment": self.has_comment,
            "host_variables": {"host-post-comment-cmd": "post-it", "host-post-inline-comment-cmd": "post-inline"},
        }
        hooks: dict[str, Any] = {
            "typecheck_fn": self.tc,
            "analyse_fn": self.analyse,
            "temp_base": self.tmp,
            "apalache": self.apalache,
        }
        for key in (
            "binary",
            "typecheck_fn",
            "analyse_fn",
            "discover",
            "clock",
            "temp_base",
            "apalache",
            "repair_init",
            "mutation_fn",
        ):
            if key in kw:
                hooks[key] = kw.pop(key)
        args.update(kw)
        return await qr.run_quint_pass(
            quint or QuintConfig(), self.backend_for, qr.PassArgs(**args), qr.QuintHooks(**hooks)
        )

    def leftovers(self):
        return [p for p in self.tmp.iterdir() if p.name.startswith("harness-pr-quint-")]


def assert_non_final(env):
    """Exactly one harness comment: the non-final one, with no done marker."""
    (body,) = env.comments
    assert QUINT_INCOMPLETE_MARKER in body and QUINT_REVIEW_MARKER not in body


def pilot_lines(caplog):
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("quint pilot:")]


def test_report_template_requirements():
    text = render_prompt(
        (KNOWLEDGE / qr.REPORT_TEMPLATE).read_text(),
        {"host-post-comment-cmd": "post-it", "host-post-inline-comment-cmd": "post-inline"},
    )
    assert QUINT_REVIEW_MARKER in text and DISCLOSURE in text and "post-it" in text
    assert 'Never write "proved"' in text
    for needle in ("assumptions", "Does not cover", "No Quint source", "checker trace"):
        assert needle in text


def _rendered_report_template() -> str:
    return render_prompt(
        (KNOWLEDGE / qr.REPORT_TEMPLATE).read_text(),
        {"host-post-comment-cmd": "post-it", "host-post-inline-comment-cmd": "post-inline"},
    )


def _example_body_lines() -> list[str]:
    """Return the stripped lines of the example body in the "How to post" section."""
    lines = _rendered_report_template().splitlines()
    start = next(i for i, line in enumerate(lines) if "<<'QUINT_REPORT_EOF'" in line)
    end = next(i for i in range(start + 1, len(lines)) if lines[i].strip() == "QUINT_REPORT_EOF")
    return [line.strip() for line in lines[start + 1 : end]]


def _example_body() -> str:
    return "\n".join(_example_body_lines())


def test_report_example_puts_the_two_lead_sections_before_the_first_details_block():
    body = _example_body()
    for needle in ("## Violations found", "## Invariants and observations", "<details>"):
        assert needle in body, f"The example body has no {needle!r}."
    violations = body.index("## Violations found")
    invariants = body.index("## Invariants and observations")
    first_details = body.index("<details>")
    assert violations < invariants < first_details


def test_report_example_has_the_three_summaries_in_order():
    body = _example_body()
    summaries = [
        "<summary>What was modelled</summary>",
        "<summary>Assumptions</summary>",
        "<summary>Does not cover</summary>",
    ]
    for summary in summaries:
        assert summary in body, f"The example body has no {summary!r}."
    positions = [body.index(summary) for summary in summaries]
    assert positions == sorted(positions)


def test_report_template_puts_the_disclosure_before_the_first_details_block_of_the_example():
    # The example body holds a placeholder; the sentence itself is given in the instruction paragraph.
    assert DISCLOSURE in _rendered_report_template(), "The template does not contain the disclosure sentence."
    body = _example_body()
    for needle in ("## Invariants and observations", "DISCLOSURE PARAGRAPH", "<details>"):
        assert needle in body, f"The example body has no {needle!r}."
    assert body.index("## Invariants and observations") < body.index("DISCLOSURE PARAGRAPH") < body.index("<details>")


def test_report_example_ends_with_the_marker_after_the_last_details_block():
    lines = _example_body_lines()
    assert "</details>" in lines, "The example body has no '</details>'."
    assert QUINT_REVIEW_MARKER in lines, "The example body has no marker line."
    assert lines[-1] == QUINT_REVIEW_MARKER
    last_details_end = max(i for i, line in enumerate(lines) if line == "</details>")
    assert last_details_end < len(lines) - 1


def test_report_template_states_the_zero_violations_line():
    assert "Zero violations found." in _rendered_report_template()


async def test_happy_path_runs_steps_in_order_and_reports(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    env = PassEnv(tmp_path)
    result = await env.go()
    assert result == qr.QuintPassResult("reported", True)
    assert env.phases == ["quint_triage", "quint_spec", "quint_integrate", "quint_report"]
    prompt, cwd, ctx = env.report.runs[0]
    assert QUINT_REVIEW_MARKER in prompt and DISCLOSURE in prompt and "post-it" in prompt
    assert "queue is bounded" in prompt and "inv1: no violation found" in prompt and "witA: reached" in prompt
    assert "module m" not in prompt and "[State" not in prompt
    assert cwd != "/clone" and "Quint review" in (ctx or "")
    assert env.leftovers() == [] and env.comments == []
    assert len(pilot_lines(caplog)) == 1


async def test_every_step_prompt_carries_the_pr_section(tmp_path):
    env = PassEnv(tmp_path)
    await env.go(pr_title="Fix the retry", base_branch="main")
    for phase in ("quint_triage", "quint_spec", "quint_integrate", "quint_report"):
        prompt, _, ctx = env.by_phase[phase].inner.runs[0]
        assert "## Pull request" in prompt and "#7" in prompt and "Fix the retry" in prompt
        assert "- src/a.py" in prompt and "- src/b.py" in prompt and "git diff main...HEAD" in prompt
        assert "Fix the retry" not in (ctx or "")


def test_pr_section_is_optional_and_capped(tmp_path):
    assert qr.render_triage_prompt(KNOWLEDGE) == qr.render_triage_prompt(KNOWLEDGE, "")
    assert "Title" not in qr.describe_pr(3, "", "", ["a"]) and "Base branch" not in qr.describe_pr(3, "", "", ["a"])
    many = [f"f{i}" for i in range(qr.MAX_LISTED_FILES + 3)]
    assert qr.describe_pr(3, "t", "main", many).count("\n- f") == qr.MAX_LISTED_FILES
    assert "... and 3 more" in qr.describe_pr(3, "t", "main", many)
    assert "## Pull request" not in qr.render_report_prompt(
        KNOWLEDGE, {"host-post-comment-cmd": "x", "host-post-inline-comment-cmd": "y"}, "ANALYSIS"
    )


def test_report_example_heading_is_not_framed_in_terms_of_quint():
    prompt = qr.render_report_prompt(
        KNOWLEDGE, {"host-post-comment-cmd": "post", "host-post-inline-comment-cmd": "inline"}, "ANALYSIS"
    )
    lines = prompt.splitlines()
    start = next(i for i, line in enumerate(lines) if "<<'QUINT_REPORT_EOF'" in line)
    assert "quint" not in lines[start + 1].lower()


async def test_violation_trace_reaches_the_report_prompt_only_when_produced(tmp_path):
    bad = good_analysis(invariants=[InvariantOutcome("inv1", True, "[State 0] boom-trace")])
    env = PassEnv(tmp_path, analysis=bad)
    await env.go()
    assert "VIOLATED" in env.report.runs[0][0] and "boom-trace" in env.report.runs[0][0]
    env2 = PassEnv(tmp_path)
    await env2.go()
    assert "VIOLATED" not in env2.report.runs[0][0]


def test_describe_analysis_truncates_long_traces(tmp_path):
    model = tmp_path / "m.qnt"
    bad = good_analysis(invariants=[InvariantOutcome("i", True, "x" * 10000)], verify="did not finish")
    text = qr.describe_analysis([sel("src/a.py")], [], bad, model)
    assert "[trace truncated]" in text and len(text) < 6000 and "did not finish" in text


def test_discover_names_and_assumptions(tmp_path):
    model = tmp_path / "m.qnt"
    model.write_text(
        "// ASSUMPTION: a\n  val invOne = true\n pure observation Done = x\nobservation Other = y\nval observed2 = 1\nval wit3 = 1\nval other = 1\n// ASSUMPTION: b\n"
    )
    assert qr.discover_names(model) == (["invOne"], ["Done", "Other"])
    assert qr.extract_assumptions(model) == ["ASSUMPTION: a", "ASSUMPTION: b"]


async def test_skip_is_not_modelled_and_marked(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    reply = json.dumps({"verdict": "skip", "reason": "docs only"})
    env = PassEnv(tmp_path, triage_reply=reply)
    result = await env.go()
    assert result == qr.QuintPassResult("not modelled", True)
    assert env.phases == ["quint_triage"] and len(env.comments) == 1
    assert QUINT_REVIEW_MARKER in env.comments[0]
    (line,) = pilot_lines(caplog)
    assert "outcome=not modelled" in line and "triage_verdict=skip" in line and "triage_reason=docs only" in line


async def test_not_eligible_makes_no_call_and_no_comment(tmp_path):
    env = PassEnv(tmp_path)
    result = await env.go(QuintConfig(paths=["lib/**/*.py"]))
    assert result.outcome == "not modelled" and env.phases == [] and env.comments == []


async def test_triage_failure_is_unmarked_and_names_step_and_backend(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    env = PassEnv(tmp_path, quint_triage=FakeBackend(returncode=1, stdout="secret backend output"))
    result = await env.go()
    assert result.outcome == "failed" and not result.marked and result.attempted
    assert_non_final(env)
    assert "triage" in result.failure and "fakebackend" in result.failure and "secret" not in result.failure
    (line,) = pilot_lines(caplog)
    assert "outcome=failed" in line


async def test_invalid_triage_reply_is_unmarked(tmp_path):
    env = PassEnv(tmp_path, triage_reply="not json")
    result = await env.go()
    assert not result.marked and result.outcome == "failed"
    assert_non_final(env)


async def test_no_backend_fallback_only_phase_keys_are_requested(tmp_path):
    env = PassEnv(tmp_path)
    await env.go()
    assert set(env.phases) == {"quint_triage", "quint_spec", "quint_integrate", "quint_report"}
    env = PassEnv(tmp_path, quint_spec=SpecBackend(fail={"": 1}))
    result = await env.go()
    assert not result.marked and "spec" in result.failure and "fakebackend" in result.failure
    assert env.phases == ["quint_triage", "quint_spec"]


async def test_all_specs_failing_without_exhaustion_is_unmarked(tmp_path):
    env = PassEnv(tmp_path, quint_spec=SpecBackend(write=False))
    result = await env.go()
    assert result.outcome == "failed" and not result.marked
    assert_non_final(env)


async def test_d15_spec_repair_exhausted_posts_fixed_comment_and_marks(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    env = PassEnv(tmp_path, tc=FakeTC(fail_for=".qnt"), triage_reply=model_reply(entry("src/a.py")))
    result = await env.go()
    assert result.outcome == "failed" and result.marked
    assert env.comments == [qr.failure_comment_body()]
    body = env.comments[0]
    assert body.endswith(QUINT_REVIEW_MARKER) and QUINT_ERR not in body and "QNT" not in body
    assert env.phases == ["quint_triage", "quint_spec"] and env.report.runs == []
    assert QUINT_ERR not in result.failure and env.leftovers() == []
    (line,) = pilot_lines(caplog)
    assert "outcome=failed" in line and "repair_rounds=3" in line and "typecheck=fail,fail,fail,fail" in line


async def test_d15_integrate_repair_exhausted(tmp_path):
    env = PassEnv(tmp_path, tc=FakeTC(fail_for="integration"))
    result = await env.go()
    assert result.marked and env.comments == [qr.failure_comment_body()]
    assert env.report.runs == [] and env.analysis_calls == 0


async def test_failure_comment_post_error_leaves_pr_unmarked(tmp_path):
    env = PassEnv(tmp_path, tc=FakeTC(fail_for=".qnt"))

    async def boom(body):
        raise ApiDown

    result = await env.go(post_comment=boom)
    assert not result.marked and result.outcome == "failed"


async def test_integrate_call_failure_is_unmarked_without_comment(tmp_path):
    env = PassEnv(tmp_path, quint_integrate=IntegrateBackend(code=1))
    result = await env.go()
    assert not result.marked and "integrate" in result.failure
    assert_non_final(env)


@pytest.mark.parametrize("status", [False, None])
async def test_report_comment_not_confirmed_is_unmarked(tmp_path, status):
    env = PassEnv(tmp_path)

    async def has_comment():
        return status

    result = await env.go(has_comment=has_comment)
    assert result.outcome == "failed" and not result.marked and "report" in result.failure


async def test_report_backend_failure_is_unmarked(tmp_path):
    env = PassEnv(tmp_path, report=ReportBackend(code=1))
    result = await env.go()
    assert not result.marked and result.outcome == "failed"
    assert_non_final(env)


async def test_step_timeout_kills_backend_and_leaves_unmarked(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    hang = ReportBackend(hang=True)
    env = PassEnv(tmp_path, report=hang)
    result = await env.go(replace(QuintConfig(), step_timeout_minutes=cast("int", 0.002)))
    assert result.outcome == "incomplete" and not result.marked
    assert_non_final(env)
    assert hang.cancelled and "report" in result.failure and env.leftovers() == []
    (line,) = pilot_lines(caplog)
    assert "outcome=incomplete" in line and "report:" in line


async def test_pass_budget_exhausted_is_unfinished(tmp_path):
    ticks = iter(range(0, 10_000, 100))
    env = PassEnv(tmp_path)
    result = await env.go(QuintConfig(budget_minutes=1), clock=lambda: float(next(ticks)))
    assert result.outcome == "incomplete" and not result.marked and env.phases == []
    assert_non_final(env)


async def test_budget_caps_the_quint_step_timeout(tmp_path):
    seen: list[float] = []

    def tc(path, cfg, binary=None):
        seen.append(cfg.step_timeout_minutes)
        return TypecheckResult(True)

    env = PassEnv(tmp_path, tc=tc)
    await env.go(QuintConfig(budget_minutes=5, step_timeout_minutes=20))
    assert seen and max(seen) <= 5


async def test_partial_analysis_is_reported_with_a_note(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    partial = good_analysis(timed_out=True, verify="did not finish", witnesses=[])
    env = PassEnv(tmp_path, analysis=partial)
    result = await env.go()
    assert result == qr.QuintPassResult("reported", True)
    assert "results above are partial" in env.report.runs[0][0]
    (line,) = pilot_lines(caplog)
    assert "verify_completed=false" in line


async def test_analysis_timeout_with_no_result_is_unfinished(tmp_path):
    empty = AnalysisResult(typecheck=TypecheckResult(True), timed_out=True)
    env = PassEnv(tmp_path, analysis=empty)
    result = await env.go()
    assert result.outcome == "incomplete" and not result.marked and env.report.runs == []
    assert_non_final(env)


async def test_analysis_typecheck_failure_is_unmarked(tmp_path):
    env = PassEnv(tmp_path, analysis=AnalysisResult(typecheck=TypecheckResult(False, QUINT_ERR)))
    result = await env.go()
    assert result.outcome == "failed" and not result.marked and QUINT_ERR not in result.failure
    assert_non_final(env)


async def test_unexpected_error_is_unmarked_and_cleans_up(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    env = PassEnv(tmp_path, analysis=RuntimeError("secret detail"))
    result = await env.go()
    assert result.outcome == "failed" and not result.marked and "secret detail" not in result.failure
    assert env.leftovers() == [] and len(pilot_lines(caplog)) == 1


async def test_pilot_record_has_the_fr_11_1_fields_and_no_trace_length(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    env = PassEnv(tmp_path)
    await env.go()
    (line,) = pilot_lines(caplog)
    for field in (
        "outcome=reported",
        "triage_verdict=model",
        "triage_reason=r",
        "typecheck=pass,pass",
        "repair_rounds=0",
        "durations=",
        "triage:",
        "report:",
        "verify_completed=true",
    ):
        assert field in line
    assert "trace" not in line and "moving" not in line


def test_log_skipped_unavailable_uses_the_fixed_vocabulary(caplog):
    caplog.set_level(logging.INFO)
    line = qr.log_skipped_unavailable("quint binary not found")
    assert "outcome=skipped-unavailable" in line and line in pilot_lines(caplog)
    assert set(qr.quint_analysis.OUTCOMES) == {
        qr.OUTCOME_REPORTED,
        qr.OUTCOME_NOT_MODELLED,
        qr.OUTCOME_FAILED,
        qr.OUTCOME_SKIPPED_UNAVAILABLE,
        qr.OUTCOME_UNFINISHED,
        qr.OUTCOME_INCOMPLETE,
    }


@pytest.mark.asyncio
async def test_spec_timeout_is_per_file_so_other_files_still_run(tmp_path):
    class SlowFirst(SpecBackend):
        calls = 0

        async def run(self, instructions, cwd, opencode_dir=None, context=None):
            SlowFirst.calls += 1
            if SlowFirst.calls == 1:
                await asyncio.sleep(5)
            return await super().run(instructions, cwd, opencode_dir, context)

    h = SpecEnv(tmp_path, backend=SlowFirst())
    q = QuintConfig(step_timeout_minutes=0.01)
    out = await h.go([sel("a.py"), sel("b.py")], quint=q)
    assert [o.ok for o in out] == [False, True]


async def test_only_triage_backend_gets_the_repo_identity_check():
    """Spec, integrate and report run in a scratch temp dir that is not a git repo, so only triage may carry the
    repo-identity check (it would raise RepoIdentityError for the others)."""
    from unittest.mock import AsyncMock, MagicMock, patch

    cfg = MagicMock()
    cfg.quint.enabled = True
    availability = MagicMock(active=True)
    load_inputs = AsyncMock(return_value=({}, {}))
    with (
        patch("dotharness.pr_review.runners.quint_review.check_quint_availability", return_value=availability),
        patch("dotharness.pr_review.runners.quint_review.repo_identity_check", return_value="CHECK"),
        patch("dotharness.pr_review.runners.quint_review.build_backend") as build,
    ):
        cycle = await qr.prepare_quint_cycle(cfg, MagicMock(), MagicMock(), load_inputs)
        assert cycle is not None
        for phase in ("quint_triage", "quint_spec", "quint_integrate", "quint_report"):
            cycle.backend_for(phase)
    checks = {c.args[1]: c.kwargs["identity_check"] for c in build.call_args_list}
    assert checks == {
        "quint_triage": "CHECK",
        "quint_spec": None,
        "quint_integrate": None,
        "quint_report": None,
    }


def test_fill_post_placeholders_gives_report_agent_the_repo_and_number():
    filled = qr._fill_post_placeholders(
        {"host-post-comment-cmd": "gh pr comment {PR_NUMBER} --repo {REPO} --body"}, 366, "o/r"
    )
    assert filled["host-post-comment-cmd"] == "gh pr comment 366 --repo o/r --body"
    assert "- Repository: o/r" in qr.describe_pr(366, "", "", ["a"], "o/r")


# --- bounded outcome and attempts (#371 A-2) ---


def _check(name, status):
    return CheckRecord(name=name, argv=["quint", "x"], seed=None, duration=1.0, status=status)


def test_non_final_marker_is_distinct_from_the_done_marker():
    assert QUINT_REVIEW_MARKER not in QUINT_INCOMPLETE_MARKER
    assert QUINT_INCOMPLETE_MARKER not in QUINT_REVIEW_MARKER


def test_incomplete_comment_lists_finished_and_unfinished_checks_and_elapsed():
    checks = [_check("typecheck", "done"), _check("verify", "did_not_finish"), _check("reach:w", "refused")]
    body = qr.incomplete_comment_body(checks, 125.0, attempt=1, final=False)
    assert "Checks that finished: typecheck" in body
    assert "Checks that did not finish: verify, reach:w" in body
    assert "Elapsed time: 2m 5s" in body and DISCLOSURE in body
    assert body.endswith(QUINT_INCOMPLETE_MARKER) and QUINT_REVIEW_MARKER not in body
    assert "quint" not in body.replace("Quint review", "").lower().replace(QUINT_INCOMPLETE_MARKER, "")


def test_final_comment_carries_only_the_done_marker():
    body = qr.incomplete_comment_body([], 3.0, attempt=2, final=True)
    assert body.endswith(QUINT_REVIEW_MARKER) and QUINT_INCOMPLETE_MARKER not in body
    assert "could not complete after 2 attempts" in body
    assert "Checks that finished: none" in body and "Elapsed time: 3s" in body


async def test_first_unfinished_run_posts_non_final_comment_and_asks_to_be_counted(tmp_path):
    empty = AnalysisResult(
        typecheck=TypecheckResult(True),
        timed_out=True,
        checks=[_check("typecheck", "done"), _check("verify", "did_not_finish")],
    )
    env = PassEnv(tmp_path, analysis=empty)
    result = await env.go()
    assert result == qr.QuintPassResult("incomplete", False, result.failure, attempted=True)
    assert_non_final(env)
    assert "Checks that finished: typecheck" in env.comments[0]
    assert "Checks that did not finish: verify" in env.comments[0]


async def test_second_failed_run_posts_final_comment_and_marks(tmp_path):
    env = PassEnv(tmp_path, quint_triage=FakeBackend(returncode=1))
    result = await env.go(prior_attempts=1)
    assert result.outcome == "failed" and result.marked and not result.attempted
    (body,) = env.comments
    assert body.endswith(QUINT_REVIEW_MARKER) and QUINT_INCOMPLETE_MARKER not in body


async def test_unfinished_second_run_is_incomplete_and_marked(tmp_path):
    env = PassEnv(tmp_path, analysis=AnalysisResult(typecheck=TypecheckResult(True), timed_out=True))
    result = await env.go(prior_attempts=1)
    assert result.outcome == "incomplete" and result.marked
    assert env.comments[0].endswith(QUINT_REVIEW_MARKER)


async def test_comment_post_failure_on_final_attempt_still_marks_the_pr(tmp_path):
    env = PassEnv(tmp_path, quint_triage=FakeBackend(returncode=1))

    async def boom(body):
        raise ApiDown

    result = await env.go(prior_attempts=1, post_comment=boom)
    assert result.marked and not result.attempted


async def test_reported_and_skipped_runs_are_never_counted_or_given_the_incomplete_comment(tmp_path):
    env = PassEnv(tmp_path)
    result = await env.go(prior_attempts=1)
    assert result == qr.QuintPassResult("reported", True) and env.comments == []


async def test_d15_exhaustion_is_unchanged_by_attempts(tmp_path):
    env = PassEnv(tmp_path, tc=FakeTC(fail_for=".qnt"))
    result = await env.go()
    assert result.marked and not result.attempted and env.comments == [qr.failure_comment_body()]


async def test_pass_reserves_budget_for_the_incomplete_comment(tmp_path):
    """Steps stop POST_RESERVE_SECONDS before budget_minutes, so the comment is posted inside the budget."""
    now = [0.0]
    stamps: list[float] = []
    env = PassEnv(tmp_path)

    async def post(body):
        stamps.append(now[0])
        env.comments.append(body)

    triage = env.by_phase["quint_triage"]
    orig_run = triage.run

    async def slow_triage(*a, **k):
        done = await orig_run(*a, **k)
        now[0] = 545.0  # 55 s of a 600 s budget left, less than the 60 s reserve
        return done

    triage.run = slow_triage  # type: ignore[method-assign]
    result = await env.go(QuintConfig(budget_minutes=10), clock=lambda: now[0], post_comment=post)
    assert result.outcome == "incomplete" and not result.marked
    assert env.phases == ["quint_triage"] and stamps == [545.0] and stamps[0] <= 600.0
    assert_non_final(env)


async def test_non_final_comment_is_posted_when_wait_for_cut_the_analysis(tmp_path):
    """The analysis result is lost when wait_for cancels it; the non-final comment still goes out, checks 'none'."""
    env = PassEnv(tmp_path, analysis=AnalysisResult(typecheck=TypecheckResult(True), timed_out=True, checks=[]))
    result = await env.go()
    assert result.attempted and not result.marked
    (body,) = env.comments
    assert QUINT_INCOMPLETE_MARKER in body and "Checks that finished: none" in body


# --- depends_on: ordered generation, dependency specs in the prompt, analyse before building on (R-3.2 to R-3.4) ---


def dsel(path, *deps):
    return qr.SelectedFile(path, True, "why-" + path, "behaviour-" + path, tuple(deps))


def spec_prompts(env):
    return [r[0] for r in env.backend.runs]


async def test_specs_are_generated_in_dependency_order_with_names_by_triage_index(tmp_path):
    env = SpecEnv(tmp_path)
    out = await env.go([dsel("src/a.py", "src/b.py"), dsel("src/b.py", "src/c.py"), dsel("src/c.py"), dsel("src/d.py")])
    assert [o.file.path for o in out] == ["src/c.py", "src/d.py", "src/b.py", "src/a.py"]
    assert [o.spec.name for o in out if o.spec] == [
        "03_src_c_py.qnt",
        "04_src_d_py.qnt",
        "02_src_b_py.qnt",
        "01_src_a_py.qnt",
    ]


async def test_spec_prompt_lists_dependency_specs_by_absolute_path_in_the_same_directory(tmp_path):
    env = SpecEnv(tmp_path)
    out = await env.go([dsel("src/a.py", "src/b.py"), dsel("src/b.py")])
    first, second = spec_prompts(env)
    assert "Dependency specs" not in first.split("## Task")[1]
    section = second.split("## Task")[1]
    assert f"`src/b.py`: {out[0].spec}" in section and out[0].spec is not None
    assert out[0].spec.is_absolute() and out[0].spec.parent == out[1].spec.parent == env.temp


async def test_no_dependency_section_without_depends_on(tmp_path):
    env = SpecEnv(tmp_path)
    await env.go([sel("src/a.py"), sel("src/b.py")])
    assert all("Dependency specs" not in p.split("## Task")[1] for p in spec_prompts(env))


async def test_edge_to_a_file_dropped_by_max_files_is_ignored(tmp_path):
    env = SpecEnv(tmp_path)
    out = await env.go([dsel("src/a.py", "src/b.py"), dsel("src/b.py")], QuintConfig(max_files=1))
    assert [o.file.path for o in out] == ["src/a.py"]
    assert "Dependency specs" not in spec_prompts(env)[0].split("## Task")[1]


async def test_failed_dependency_is_left_out_and_the_caller_still_runs(tmp_path):
    env = SpecEnv(tmp_path, backend=SpecBackend(fail={"src/b.py": 1}))
    out = await env.go([dsel("src/a.py", "src/b.py"), dsel("src/b.py")])
    assert [o.ok for o in out] == [False, True]
    assert "Dependency specs" not in spec_prompts(env)[1].split("## Task")[1]


async def _go_analysed(env, files, classes, contract_for=None):
    analysed: list[Path] = []

    def analyse_module(spec):
        analysed.append(spec)
        return good_analysis(model_class=classes[spec.name.split("_", 1)[1]])

    out = await qr.write_specs(
        QuintConfig(),
        env.backend_for,
        knowledge_dir=KNOWLEDGE,
        files=files,
        pr_context="ctx",
        clone_dir="/clone",
        skills_dir=Path("/s"),
        temp_dir=env.temp,
        typecheck=lambda p: TypecheckResult(True),
        repair_loop=env.repair,
        analyse_module=analyse_module,
        contract_for=contract_for,
    )
    return out, analysed


async def test_only_modules_that_a_caller_builds_on_are_analysed_before_the_caller(tmp_path):
    env = SpecEnv(tmp_path)
    files = [dsel("src/a.py", "src/b.py"), dsel("src/b.py"), dsel("src/c.py")]
    out, analysed = await _go_analysed(env, files, {"src_b_py.qnt": "checked"})
    assert [p.name for p in analysed] == ["02_src_b_py.qnt"]
    assert [(o.file.path, o.model_class) for o in out] == [
        ("src/b.py", "checked"),
        ("src/c.py", None),
        ("src/a.py", None),
    ]
    assert len(env.backend.runs) == 3


async def test_defective_dependency_uses_the_contract_seam_when_given(tmp_path):
    env = SpecEnv(tmp_path)
    contract = tmp_path / "contract.qnt"
    seen: list[qr.SpecOutcome] = []

    async def contract_for(outcome):
        seen.append(outcome)
        return contract

    files = [dsel("src/a.py", "src/b.py"), dsel("src/b.py")]
    await _go_analysed(env, files, {"src_b_py.qnt": "deadlock"}, contract_for)
    assert [o.file.path for o in seen] == ["src/b.py"] and seen[0].model_class == "deadlock"
    assert f"`src/b.py`: {contract}" in spec_prompts(env)[1]


async def _fail_contract(outcome):
    pytest.fail("contract requested for a checked module")


async def test_checked_dependency_never_asks_for_a_contract(tmp_path):
    env = SpecEnv(tmp_path)
    out, _ = await _go_analysed(
        env,
        [dsel("src/a.py", "src/b.py"), dsel("src/b.py")],
        {"src_b_py.qnt": "checked"},
        _fail_contract,
    )
    assert f"`src/b.py`: {out[0].spec}" in spec_prompts(env)[1]


def contract_prompts(env):
    return [p for p in spec_prompts(env) if "## Task: contract module" in p]


async def test_defective_dependency_gets_a_contract_written_by_the_spec_agent(tmp_path):
    env = SpecEnv(tmp_path)
    out, _ = await _go_analysed(
        env, [dsel("src/a.py", "src/b.py"), dsel("src/b.py")], {"src_b_py.qnt": "init-violation"}
    )
    contract = env.temp / "contract_02_src_b_py.qnt"
    assert contract.is_file() and env.phases == ["quint_spec"]
    prompts = spec_prompts(env)
    assert len(prompts) == 3 and len(contract_prompts(env)) == 1
    assert f"to exactly this path: {contract}" in contract_prompts(env)[0]
    assert f"{out[0].spec}" in contract_prompts(env)[0] and "init-violation" in contract_prompts(env)[0]
    assert f"`src/b.py`: {contract}" in prompts[2] and str(out[0].spec) not in prompts[2].split("## Task")[1]
    assert env.repairs == [out[0].spec, contract, out[1].spec]


async def test_contract_is_not_written_for_a_checked_dependency(tmp_path):
    env = SpecEnv(tmp_path)
    await _go_analysed(env, [dsel("src/a.py", "src/b.py"), dsel("src/b.py")], {"src_b_py.qnt": "checked"})
    assert contract_prompts(env) == [] and len(env.backend.runs) == 2


@pytest.mark.parametrize("mode", ["call-fails", "not-written", "repair-fails", "raises"])
async def test_a_contract_that_cannot_be_produced_falls_back_to_the_full_spec(tmp_path, mode):
    marker = "## Task: contract module"
    backend = SpecBackend(
        fail={marker: 1} if mode == "call-fails" else None,
        exc={marker: RuntimeError("x")} if mode == "raises" else None,
    )
    env = SpecEnv(tmp_path, backend)
    if mode == "not-written":
        real = backend.run

        async def run(instructions, cwd, opencode_dir=None, context=None):
            if marker in instructions:
                backend.runs.append((instructions, cwd, context))
                return subprocess.CompletedProcess(["fake"], 0, b"", b"")
            return await real(instructions, cwd, opencode_dir, context)

        backend.run = run
    if mode == "repair-fails":

        async def repair(spec, *, typecheck, build_repair_prompt, run_agent):
            return qr.RepairResult("contract_" not in spec.name, 0, 1)

        env.repair = repair
    out, _ = await _go_analysed(env, [dsel("src/a.py", "src/b.py"), dsel("src/b.py")], {"src_b_py.qnt": "deadlock"})
    assert len(contract_prompts(env)) == 1
    assert [o.ok for o in out] == [True, True]
    assert f"`src/b.py`: {out[0].spec}" in spec_prompts(env)[-1]


async def test_a_raising_analysis_does_not_stop_the_caller(tmp_path):
    env = SpecEnv(tmp_path)

    def boom(spec):
        raise RuntimeError

    out = await qr.write_specs(
        QuintConfig(),
        env.backend_for,
        knowledge_dir=KNOWLEDGE,
        files=[dsel("src/a.py", "src/b.py"), dsel("src/b.py")],
        pr_context="ctx",
        clone_dir="/clone",
        skills_dir=Path("/s"),
        temp_dir=env.temp,
        typecheck=lambda p: TypecheckResult(True),
        repair_loop=env.repair,
        analyse_module=boom,
    )
    assert [o.ok for o in out] == [True, True] and out[0].model_class is None


def dep_triage_reply():
    return model_reply(entry("src/a.py", depends_on=["src/b.py"]), entry("src/b.py"))


async def test_pass_orders_specs_analyses_the_dependency_and_hands_the_server_to_analyse(tmp_path):
    env = PassEnv(tmp_path, triage_reply=dep_triage_reply())
    result = await env.go()
    assert result == qr.QuintPassResult("reported", True)
    prompts = [r[0] for r in env.by_phase["quint_spec"].inner.runs]
    assert "`src/b.py`" in prompts[1].split("## Task")[1] and "Dependency specs" not in prompts[0].split("## Task")[1]
    # one early analysis of the dependency, then both modules and the integration model; all get the per-pass server
    assert env.analysis_calls == 4
    assert all(kw["server"] == ApalacheServer(endpoint="localhost:1") for kw in env.analyse_kwargs)
    assert env.analyse_kwargs[0]["init_check"] is True and env.servers == [True]
    assert env.leftovers() == []


async def test_pass_without_dependencies_runs_no_extra_analysis(tmp_path):
    env = PassEnv(tmp_path, triage_reply=model_reply(entry("src/a.py")))
    await env.go()
    assert env.analysis_calls == 1


async def test_server_is_not_started_for_a_skip_and_is_stopped_after_the_pass(tmp_path):
    started: list[str] = []

    @contextlib.contextmanager
    def apalache(cfg, *, java_available):
        started.append("start")
        try:
            yield ApalacheServer()
        finally:
            started.append("stop")

    skip = PassEnv(tmp_path, triage_reply=json.dumps({"verdict": "skip", "reason": "r"}))
    await skip.go(apalache=apalache)
    assert started == []
    env = PassEnv(tmp_path)
    await env.go(apalache=apalache)
    assert started == ["start", "stop"]


def test_spec_template_documents_dependency_specs_and_triage_template_depends_on():
    assert "Dependency specs" in (KNOWLEDGE / qr.SPEC_TEMPLATE).read_text()
    triage_text = (KNOWLEDGE / qr.TRIAGE_TEMPLATE).read_text()
    assert "depends_on" in triage_text and "cycle" in triage_text


# --- integration analysed after the modules, init repair bridge, non-Python fixture (R-3.7 to R-3.9, R-4.2) ---


def spec_names(env):
    return [p.name for p in env.analysed]


async def test_modules_are_analysed_first_then_the_integration_model(tmp_path):
    env = PassEnv(tmp_path)
    result = await env.go()
    assert result == qr.QuintPassResult("reported", True)
    assert env.phases.count("quint_integrate") == 1
    assert spec_names(env) == ["01_src_a_py.qnt", "02_src_b_py.qnt", "integration.qnt"]
    prompt = env.report.runs[0][0]
    assert "Integration model: integration model" in prompt and "Module: src/a.py" in prompt
    assert str(tmp_path) not in prompt.split("The model file")[0]


async def test_one_module_has_no_integration_model(tmp_path):
    env = PassEnv(tmp_path, triage_reply=model_reply(entry("src/a.py")))
    assert (await env.go()).outcome == "reported"
    assert "quint_integrate" not in env.phases and spec_names(env) == ["01_src_a_py.qnt"]


async def test_no_cross_component_property_means_modules_only(tmp_path):
    env = PassEnv(tmp_path, quint_integrate=IntegrateBackend(write=False))
    assert (await env.go()).outcome == "reported"
    assert spec_names(env) == ["01_src_a_py.qnt", "02_src_b_py.qnt"]


async def test_integration_model_with_nothing_of_its_own_is_not_analysed(tmp_path):
    env = PassEnv(tmp_path, quint_integrate=IntegrateBackend(content="module i { import a.* }"))
    assert (await env.go()).outcome == "reported"
    assert "integration.qnt" not in spec_names(env)


async def test_integration_does_not_require_the_names_of_the_modules(tmp_path):
    # the integration module only has its own invariant; names of the imported modules need not appear (OD-9)
    env = PassEnv(tmp_path, quint_integrate=IntegrateBackend(content="module i {\n val invCross = true\n}"))
    assert (await env.go()).outcome == "reported"
    assert spec_names(env)[-1] == "integration.qnt"


def init_violation(**kw):
    return good_analysis(model_class="init-violation", **kw)


async def test_init_violation_is_repaired_once_by_the_default_agent_bridged_to_the_analysis_thread(tmp_path):
    env = PassEnv(tmp_path, triage_reply=model_reply(entry("src/a.py")))
    first = init_violation()
    seen: list[str] = []

    def analyse(model, cfg, **kw):
        seen.append(model.name)
        return first if len(seen) == 1 else good_analysis()

    result = await env.go(analyse_fn=analyse)
    assert result.outcome == "reported" and seen == ["01_src_a_py.qnt"] * 2
    repair_prompts = [r[0] for r in env.by_phase["quint_spec"].inner.runs if "initial state" in r[0]]
    assert len(repair_prompts) == 1 and "01_src_a_py.qnt" in repair_prompts[0]


async def test_init_violation_in_the_integration_model_is_repaired_by_the_integrate_agent(tmp_path):
    env = PassEnv(tmp_path)

    def analyse(model, cfg, **kw):
        return init_violation() if model.name == "integration.qnt" and len(env.analysed) < 5 else good_analysis()

    env.analysis = None
    calls: list[str] = []

    def counting(model, cfg, **kw):
        calls.append(model.name)
        return analyse(model, cfg, **kw)

    await env.go(analyse_fn=counting)
    integrate_runs = [r[0] for r in env.by_phase["quint_integrate"].inner.runs]
    assert sum("initial state" in r for r in integrate_runs) == 1
    assert calls.count("integration.qnt") == 2


async def test_repair_init_hook_replaces_the_default_agent(tmp_path):
    env = PassEnv(tmp_path, triage_reply=model_reply(entry("src/a.py")))
    hooked: list[Path] = []

    async def repair(spec, result):
        hooked.append(spec)

    calls = []

    def analyse(model, cfg, **kw):
        calls.append(1)
        return init_violation() if len(calls) == 1 else good_analysis()

    await env.go(analyse_fn=analyse, repair_init=repair)
    assert [p.name for p in hooked] == ["01_src_a_py.qnt"]
    assert not any("initial state" in r[0] for r in env.by_phase["quint_spec"].inner.runs)


async def test_failed_init_repair_keeps_the_first_analysis_and_the_pass_goes_on(tmp_path):
    env = PassEnv(tmp_path, triage_reply=model_reply(entry("src/a.py")))

    async def repair(spec, result):
        raise qr.RepairError(FAILED)

    result = await env.go(analyse_fn=lambda m, c, **kw: init_violation(), repair_init=repair)
    assert result.outcome == "reported"


JAVA_CHANGED = ["src/main/java/App.java", "src/main/java/Util.java", "lib/helper.go", "README.md"]


async def test_non_python_repository_runs_triage_ordering_analysis_and_integration(tmp_path):
    """G8 (R-4.2): files in other languages, a depends_on edge, injected hooks, no real quint."""
    reply = model_reply(
        entry("src/main/java/App.java", depends_on=["src/main/java/Util.java", "lib/helper.go"]),
        entry("src/main/java/Util.java"),
        entry("lib/helper.go"),
    )
    env = PassEnv(tmp_path, triage_reply=reply)
    cfg = QuintConfig(enabled=True, paths=["**/*.java", "**/*.go"])
    result = await env.go(quint=cfg, changed_files=JAVA_CHANGED)
    assert result == qr.QuintPassResult("reported", True)
    spec_runs = [r[0] for r in env.by_phase["quint_spec"].inner.runs]
    order = [next(ln for ln in r.splitlines() if "File to model" in ln) for r in spec_runs]
    assert [("Util.java" in o, "helper.go" in o, "App.java" in o) for o in order] == [
        (True, False, False),
        (False, True, False),
        (False, False, True),
    ]
    app_task = spec_runs[2].split("## Task")[1]
    assert "Dependency specs" in app_task and "02_src_main_java_Util_java.qnt" not in app_task.split("File to model")[0]
    assert env.phases.count("quint_integrate") == 1
    # three modules, then the integration model, analysed in generation order
    assert spec_names(env)[-4:] == [
        "02_src_main_java_Util_java.qnt",
        "03_lib_helper_go.qnt",
        "01_src_main_java_App_java.qnt",
        "integration.qnt",
    ]
    assert env.leftovers() == []


# --- mutation check (C7, R-3.10, R-3.11) ---


class MutationEnv(PassEnv):
    """PassEnv whose analysis writes the contract module of the first spec, as the spec agent would (OD-13)."""

    def __init__(self, tmp_path, result=None, exc=None, **kw):
        super().__init__(tmp_path, **kw)
        self.calls: list[tuple[Path, list[str], dict[Path, Path], dict[str, Any]]] = []
        self.result, self.exc = result, exc

    def analyse(self, model, cfg, **kw):
        if model.name == "integration.qnt":
            (model.parent / "contract_01_src_a_py.qnt").write_text("module AEnv {}")
        return super().analyse(model, cfg, **kw)

    def mutate(self, integration, baseline, contracts, cfg, **kw):
        self.calls.append((integration, [o.name for o in baseline], dict(contracts), kw))
        if self.exc:
            raise self.exc
        callee = next(iter(contracts))
        return self.result(callee) if callable(self.result) else self.result

    async def go(self, quint=None, **kw):
        return await super().go(quint, mutation_fn=self.mutate, **kw)


def mutation_section(env):
    prompt = env.report.runs[0][0]
    return prompt.split(qr.MUTATION_HEADING)[1].split("The model file")[0] if qr.MUTATION_HEADING in prompt else None


def entries_for(env, status):
    return lambda callee: qa.MutationResult([qa.MutationEntry("inv1", callee, status)])


async def test_mutation_unchanged_is_fed_to_the_report_as_does_not_cover(tmp_path):
    env = MutationEnv(tmp_path)
    env.result = entries_for(env, qa.MUTATION_UNCHANGED)
    result = await env.go()
    assert result == qr.QuintPassResult("reported", True)
    (integration, names, contracts, _kw) = env.calls[0]
    assert integration.name == "integration.qnt" and names == ["inv1"]
    assert [(c.name, k.name) for c, k in contracts.items()] == [("01_src_a_py.qnt", "contract_01_src_a_py.qnt")]
    section = mutation_section(env)
    assert section is not None and "inv1: does not cover src/a.py" in section and '"Does not cover"' in section
    assert str(tmp_path) not in section


async def test_mutation_changed_is_not_listed(tmp_path):
    env = MutationEnv(tmp_path)
    env.result = entries_for(env, qa.MUTATION_CHANGED)
    assert (await env.go()).outcome == "reported"
    section = mutation_section(env)
    assert section is not None and "inv1: constrains src/a.py" in section and "does not cover" not in section


async def test_mutation_not_checked_is_reported_as_such_and_outcome_unchanged(tmp_path):
    env = MutationEnv(tmp_path)
    env.result = entries_for(env, qa.MUTATION_NOT_CHECKED)
    assert await env.go() == qr.QuintPassResult("reported", True)
    section = mutation_section(env)
    assert section is not None and "inv1: not mutation-checked against src/a.py" in section


async def test_mutation_error_does_not_alter_the_outcome(tmp_path):
    env = MutationEnv(tmp_path, exc=RuntimeError("boom"))
    assert await env.go() == qr.QuintPassResult("reported", True)
    section = mutation_section(env)
    assert section is not None and "inv1: not mutation-checked" in section and "boom" not in section
    assert len(env.comments) == 0


async def test_no_mutation_step_without_an_integration_model(tmp_path):
    env = MutationEnv(tmp_path, triage_reply=model_reply(entry("src/a.py")))
    assert (await env.go()).outcome == "reported"
    assert env.calls == [] and mutation_section(env) is None


async def test_no_mutation_step_when_the_integration_model_has_no_invariants(tmp_path):
    env = MutationEnv(tmp_path, analysis=good_analysis(invariants=[]))
    assert (await env.go()).outcome == "reported"
    assert env.calls == [] and mutation_section(env) is None


async def test_mutation_runs_after_all_analysis_and_receives_the_pass_limits(tmp_path):
    env = MutationEnv(tmp_path)
    env.result = entries_for(env, qa.MUTATION_UNCHANGED)
    await env.go(QuintConfig(step_timeout_minutes=3))
    assert spec_names(env)[-1] == "integration.qnt"  # the last analysis ran before the one mutation call
    assert len(env.calls) == 1 and env.calls[0][3]["binary"] is None


async def test_mutation_budget_exhausted_skips_the_check(tmp_path):
    env = MutationEnv(tmp_path)
    p = SimpleNamespace(
        remaining=lambda: 0, mutation_fn=env.mutate, limited=lambda: QuintConfig(), binary=None, clock=lambda: 0.0
    )
    integration = tmp_path / "integration.qnt"
    (tmp_path / "contract_01_a.qnt").write_text("module E {}")
    analysis = good_analysis()
    analysis.modules = [qa.ModuleRecord(integration, True, good_analysis())]
    modules = [(qr.SelectedFile("src/a.py", True, "w", "b"), tmp_path / "01_a.qnt")]
    out = await qr._mutation_check(cast(Any, p), modules, integration, analysis)
    assert out is not None and [(e.invariant, e.status) for e in out.entries] == [("inv1", "not checked")]
    assert env.calls == []


# --- @source anchoring (read, resolve, validate) ---

from dotharness.pr_review.runners.common.git_diff import commentable_lines  # noqa: E402

_DIFF = """diff --git a/src/a.py b/src/a.py
index 111..222 100644
--- a/src/a.py
+++ b/src/a.py
@@ -1,3 +1,4 @@
 ctx
-old
+new
+added
 tail
\\ No newline at end of file
@@ -20,2 +21,2 @@
 c2
+n2
"""


def test_commentable_lines_hunks_added_and_context():
    assert commentable_lines(_DIFF) == {1, 2, 3, 4, 21, 22}


def test_commentable_lines_ignores_non_newline_separators():
    diff = "@@ -1,1 +1,4 @@\n+a\x0c\n+x = 1\x0c# sec\n+b\u2028 c\n+d\n"
    assert commentable_lines(diff) == {1, 2, 3, 4}


def test_commentable_lines_no_diff():
    assert commentable_lines("") == set()


def _model(tmp_path: Path, body: str) -> tuple[Path, tuple[list[str], list[str]]]:
    model = tmp_path / "m.qnt"
    model.write_text(body)
    return model, qr.discover_names(model)


def test_read_source_map_forms_and_blocks(tmp_path):
    model, names = _model(
        tmp_path,
        "// @source: src/a.py:run\nval inv_one = true\n"
        "// @source: src/a.py:10-20\n// NOT FROM CODE: x\nval inv_two = true\n"
        "// NOT FROM CODE: y\n// @source: src/b.py:7\nobservation obs = 1\n"
        "// @source: src/a.py:bad ref!\nval inv_bad = true\n"
        "// @source: src/a.py:run\naction step = true\n"
        "val inv_none = true\n"
        "// @source: src/a.py:run\n\nval inv_gap = true\n",
    )
    assert qr.read_source_map(model, names) == {
        "inv_one": "src/a.py:run",
        "inv_two": "src/a.py:10-20",
        "obs": "src/b.py:7",
    }


_PY = "import x\n\n\ndef f():\n    a = 1\n    return a\n\n\nclass C:\n    def g(self):\n        return 1\n\n\ndef dup():\n    pass\n\n\ndef dup():\n    pass\n"


def test_resolve_symbol_commentable_and_outside_hunks():
    assert qr.resolve_ref_line("a.py", "f", _PY, {4, 5}) == 4
    # definition outside the hunks, body inside
    assert qr.resolve_ref_line("a.py", "f", _PY, {6}) == 6
    assert qr.resolve_ref_line("a.py", "g", _PY, {11}) == 11
    assert qr.resolve_ref_line("a.py", "f", _PY, {1}) is None


def test_resolve_missing_or_ambiguous_symbol():
    assert qr.resolve_ref_line("a.py", "nope", _PY, {4, 5, 6}) is None
    assert qr.resolve_ref_line("a.py", "dup", _PY, set(range(1, 30))) is None
    assert qr.resolve_ref_line("a.py", "f", "def (:", {1}) is None


def test_resolve_regex_language():
    js = "function a() {\n  1\n}\nfunction b() {\n  2\n}\n"
    assert qr.resolve_ref_line("x.js", "a", js, {2, 5}) == 2
    assert qr.resolve_ref_line("x.js", "b", js, {2}) is None


def test_resolve_regex_ignores_form_feed_and_unicode_separators():
    go = "package x\n\x0c\nfunc Foo() {\n  1\n}\n\u2028\nfunc Bar() {\n  2\n}\n"
    assert qr.resolve_ref_line("x.go", "Foo", go, {4}) == 4
    assert qr.resolve_ref_line("x.go", "Foo", go, {8}) is None
    assert qr.resolve_ref_line("x.go", "Bar", go, {8}) == 8


def test_resolve_line_and_range():
    assert qr.resolve_ref_line("a.py", "5", _PY, {5}) == 5
    assert qr.resolve_ref_line("a.py", "6", _PY, {5}) is None
    assert qr.resolve_ref_line("a.py", "5-9", _PY, {5, 7}) == 5
    assert qr.resolve_ref_line("a.py", "6-9", _PY, {5, 7}) is None


def test_validate_origin():
    def exists(p):
        return asyncio.sleep(0, p == "src/a.py")

    def boom(p):
        raise RuntimeError("git")

    def run(path, line, pe=exists):
        return asyncio.run(qr.validate_origin(path, line, path_exists=pe, changed_files=["src/a.py"], commentable={3}))

    assert run("src/a.py", 3) == ("src/a.py", 3)
    assert run("src/a.py", 4) is None
    assert run("src/b.py", 3) is None
    assert run("src/a.py", 3, boom) is None


def test_resolve_origins_end_to_end(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null"}

    def git(*args):
        subprocess.run(["git", *args], cwd=repo, env=env, check=True, capture_output=True)  # noqa: S607

    git("init", "-b", "main")
    git("config", "user.email", "a@b.c")
    git("config", "user.name", "t")
    (repo / "src").mkdir()
    (repo / "src" / "a.py").write_text("def f():\n    a = 1\n    b = 2\n    return a + b\n\n\ndef g():\n    return 1\n")
    git("add", ".")
    git("commit", "-m", "base")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    (repo / "src" / "a.py").write_text("def f():\n    a = 1\n    b = 3\n    return a + b\n\n\ndef g():\n    return 1\n")
    git("commit", "-am", "change")

    def exists(p):
        return asyncio.sleep(0, p == "src/a.py")

    a = SimpleNamespace(changed_files=["src/a.py"], path_exists=exists, clone_dir=str(repo), base_branch="main")
    got = asyncio.run(
        qr.resolve_origins(
            {"i1": "src/a.py:f", "i2": "src/a.py:g", "i3": "src/a.py:3", "i4": "src/z.py:1", "i5": "src/a.py:8"},
            cast(Any, a),
            env,
        )
    )
    assert got["i1"] == ("src/a.py", 1)
    assert got["i3"] == ("src/a.py", 3)
    assert set(got) == {"i1", "i3"}


# --- inline anchoring wiring (#382 A.2) ---


def _inline_pass(tmp_path, *, variables=None, flagged=None, env=None):
    """A stand-in for ``_QuintPass`` with just what ``_inline_origins`` reads."""
    model = tmp_path / "m.qnt"
    model.write_text("// @source: src/a.py:3\nval inv1 = true\n// @source: src/b.py:4\nval inv2 = true\n")
    args = SimpleNamespace(
        host_variables={"host-post-inline-comment-cmd": "post-inline"} if variables is None else variables,
        env=env or {},
        clone_dir=str(tmp_path),
        pr_number=7,
        flagged_locations=flagged,
    )
    return SimpleNamespace(args=args, discover=qr.discover_names), model


def _violations(*names):
    return good_analysis(invariants=[InvariantOutcome(n, True, "trace") for n in names])


@pytest.fixture
def anchored(monkeypatch):
    from unittest.mock import AsyncMock

    monkeypatch.setattr(qr, "get_head_sha", AsyncMock(return_value="abc123"))
    monkeypatch.setattr(
        qr, "resolve_origins", AsyncMock(return_value={"inv1": ("src/a.py", 3), "inv2": ("src/b.py", 4)})
    )


async def test_inline_origins_empty_sha_means_everything_in_the_general_comment(tmp_path, monkeypatch, anchored):
    from unittest.mock import AsyncMock

    monkeypatch.setattr(qr, "get_head_sha", AsyncMock(return_value=""))
    p, model = _inline_pass(tmp_path)
    assert await qr._inline_origins(p, [model], _violations("inv1")) == ({}, "")


async def test_inline_origins_pass_validated_violations_with_the_sha(tmp_path, anchored):
    p, model = _inline_pass(tmp_path)
    origins, commit = await qr._inline_origins(p, [model], _violations("inv1"))
    assert commit == "abc123" and origins == {"inv1": ("src/a.py", 3), "inv2": ("src/b.py", 4)}


async def test_inline_origins_exclude_already_commented_locations(tmp_path, anchored):
    from unittest.mock import AsyncMock

    flagged = AsyncMock(return_value=[("src/a.py", 3)])
    p, model = _inline_pass(tmp_path, flagged=flagged)
    origins, _ = await qr._inline_origins(p, [model], _violations("inv1", "inv2"))
    assert origins == {"inv2": ("src/b.py", 4)}


async def test_inline_origins_unreadable_flagged_locations_do_not_block(tmp_path, anchored):
    async def boom():
        raise RuntimeError

    p, model = _inline_pass(tmp_path, flagged=boom)
    origins, _ = await qr._inline_origins(p, [model], _violations("inv1"))
    assert "inv1" in origins


async def test_get_pr_level_flagged_locations_failure_is_an_empty_list():
    from unittest.mock import AsyncMock, MagicMock

    from dotharness.pr_review.runners.common import get_pr_level_flagged_locations

    host = MagicMock()
    host.discussion.review_threads = AsyncMock(side_effect=CodeHostError("rate limit"))
    assert await get_pr_level_flagged_locations(host, MagicMock(), QUINT_REVIEW_MARKER, 7, "me") == []


async def test_inline_origins_host_without_inline_variable(tmp_path, anchored):
    p, model = _inline_pass(tmp_path, variables={"host-post-comment-cmd": "post-it"})
    assert await qr._inline_origins(p, [model], _violations("inv1")) == ({}, "")


async def test_inline_origins_only_for_violations(tmp_path, anchored):
    p, model = _inline_pass(tmp_path)
    assert await qr._inline_origins(p, [model], good_analysis()) == ({}, "")


def test_fill_post_placeholders_fills_commit():
    cmd = {
        "host-post-inline-comment-cmd": 'gh api repos/{REPO}/pulls/{PR_NUMBER}/comments -f commit_id="{COMMIT}" -f path="<PATH>" -F line=<N>'
    }
    filled = qr._fill_post_placeholders(cmd, 7, "o/r", "abc123")["host-post-inline-comment-cmd"]
    assert 'commit_id="abc123"' in filled and "repos/o/r/pulls/7" in filled
    assert "<PATH>" in filled and "<N>" in filled
    assert "{COMMIT}" in qr._fill_post_placeholders(cmd, 7, "o/r")["host-post-inline-comment-cmd"]


async def test_inline_comment_does_not_close_the_pass():
    from unittest.mock import AsyncMock, MagicMock

    from dotharness.pr_review.runners.common import check_pr_level_pass_comment_status

    host = MagicMock()
    host.discussion.comments = AsyncMock(return_value=[])
    host.discussion.review_threads = AsyncMock(side_effect=AssertionError("inline threads must not be read"))
    assert await check_pr_level_pass_comment_status(host, MagicMock(), QUINT_REVIEW_MARKER, 7, "me") is False


def test_describe_analysis_shows_only_validated_origins_of_violations(tmp_path):
    model = tmp_path / "m.qnt"
    analysis = good_analysis(
        invariants=[
            InvariantOutcome("inv1", True, "t1"),
            InvariantOutcome("inv2", True, "t2"),
            InvariantOutcome("ok", False),
        ]
    )
    text = qr.describe_analysis(
        [sel("src/a.py")], [], analysis, model, None, {"inv1": ("src/a.py", 3), "ok": ("x.py", 9)}
    )
    assert "- inv1: VIOLATED. Validated origin (path, line): (src/a.py, 3)." in text
    assert "- inv2: VIOLATED. Checker trace" in text
    assert "x.py" not in text and "9)" not in text
    assert "Validated origin" not in qr.describe_analysis([sel("src/a.py")], [], analysis, model)
