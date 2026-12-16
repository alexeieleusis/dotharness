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
from dotharness.pr_review.runners.quint_analysis import TypecheckResult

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
        marker = "Write the spec to exactly this path: "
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
    for word in ("not ask questions", "ASSUMPTION", "observation definition", "@source", "NOT FROM CODE"):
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


# --- consolidate step ---


class ConsolidateBackend:
    """Fake backend: writes the model named in the prompt, unless told to fail or to write ``content``."""

    def __init__(self, code=0, write=True, exc=None, content="module m { val inv1 = true\n val witA = true }"):
        self.code, self.write, self.exc, self.content = code, write, exc, content
        self.runs: list[tuple[str, str, str | None]] = []

    async def run(self, instructions, cwd, opencode_dir=None, context=None):
        self.runs.append((instructions, cwd, context))
        if self.exc:
            raise self.exc
        marker = "Write the merged model to exactly this path: "
        if self.write and self.code == 0 and marker in instructions:
            line = next(ln for ln in instructions.splitlines() if marker in ln)
            Path(line.split(marker)[1]).write_text(self.content)
        return subprocess.CompletedProcess(["fake"], self.code, b"secret backend output", b"")


class ConsolidateEnv:
    def __init__(self, tmp_path, backend=None, repair_passes=True):
        self.temp = tmp_path / "tmp"
        self.temp.mkdir()
        self.specs = [self.temp / "01_a.qnt", self.temp / "02_b.qnt"]
        for s in self.specs:
            s.write_text("module x {}")
        self.backend = backend or ConsolidateBackend()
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
        return await qr.consolidate_specs(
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


def test_consolidate_template_has_required_instructions():
    text = (KNOWLEDGE / qr.CONSOLIDATE_TEMPLATE).read_text()
    assert render_prompt(text, {}) == text
    for word in ("not ask questions", "ASSUMPTION", "exactly its original name", "witness", "invariant"):
        assert word in text
    for name in qr.SKILL_NAMES:
        assert name in text


async def test_consolidate_makes_one_call_with_phase_and_writes_in_temp_dir(tmp_path):
    env = ConsolidateEnv(tmp_path)
    out = await env.go()
    assert env.phases == ["quint_consolidate"] and len(env.backend.runs) == 1
    prompt, cwd, context = env.backend.runs[0]
    assert cwd == str(env.temp) and context == "ctx"
    assert out.ok and out.model == env.temp / "consolidated.qnt" and out.model.is_file()
    assert [p.name for p in env.temp.iterdir() if p not in env.specs] == ["consolidated.qnt"]
    assert str(env.temp / "consolidated.qnt") in prompt and "/clone" in prompt
    assert all(str(s) in prompt for s in env.specs)
    assert env.repairs == [out.model] and out.repair == qr.RepairResult(True, 0, 1)


async def test_consolidate_no_input_makes_no_call(tmp_path):
    env = ConsolidateEnv(tmp_path)
    out = await env.go(specs=[])
    assert not out.ok and out.failure == "no specs to consolidate"
    assert env.phases == [] and env.backend.runs == []


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"code": 1}, "consolidate call failed"),
        ({"exc": subprocess.TimeoutExpired("x", 1)}, "consolidate call timed out"),
        ({"write": False}, "consolidate call wrote no model file"),
    ],
)
async def test_consolidate_call_failures_are_fixed_reasons(tmp_path, kwargs, reason):
    env = ConsolidateEnv(tmp_path, ConsolidateBackend(**kwargs))
    out = await env.go()
    assert out.failure == reason and not out.ok and out.repair is None and env.repairs == []
    assert "secret" not in repr(out)


async def test_consolidate_failed_repair_is_the_failure_result(tmp_path):
    env = ConsolidateEnv(tmp_path, repair_passes=False)
    out = await env.go()
    assert not out.ok and out.failure == "consolidated model did not typecheck after repair"
    assert out.repair == qr.RepairResult(False, 0, 1)


FAILED = "repair call failed"


async def test_consolidate_repair_error_is_recorded(tmp_path):
    env = ConsolidateEnv(tmp_path)

    async def repair(spec, **kw):
        raise qr.RepairError(FAILED)

    env.repair = repair
    out = await env.go()
    assert out.failure == "repair call failed" and out.repair is None


async def test_consolidate_runs_real_repair_loop_error_text_to_agent_only(tmp_path):
    env = ConsolidateEnv(tmp_path)
    seen = []

    def typecheck(p):
        seen.append(p)
        return TypecheckResult(len(seen) > 1, "QNT404 bad thing")

    out = await qr.consolidate_specs(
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


async def test_consolidate_fails_after_three_rounds_with_real_loop(tmp_path):
    env = ConsolidateEnv(tmp_path)
    out = await qr.consolidate_specs(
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


async def test_consolidate_keeps_required_names(tmp_path):
    env = ConsolidateEnv(tmp_path)
    ok = await env.go(required_names=["inv1", "witA"])
    assert ok.ok
    lost = await env.go(required_names=["inv1", "witA", "inv2"])
    assert lost.failure == "consolidated model lost an invariant or witness"
    assert "inv2" not in repr(lost)


def test_missing_names_matches_whole_words(tmp_path):
    model = tmp_path / "m.qnt"
    model.write_text("val inv10 = true\nval witA = true")
    assert qr.missing_names(model, ["inv1", "witA", "inv10"]) == ["inv1"]
