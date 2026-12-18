"""Tests for quint_analysis using recorded CLI fixtures (no live Quint)."""

import contextlib
import logging
import subprocess
from pathlib import Path

import pytest

from dotharness.pr_review.config import QuintConfig
from dotharness.pr_review.runners import quint_analysis as qa
from dotharness.pr_review.runners import quint_prompts as qp
from dotharness.pr_review.runners.quint_env import ApalacheServer

FIX = Path(__file__).parent / "fixtures" / "quint"
VIOLATION = (FIX / "run_violation.txt").read_text()
TC_ERROR = (FIX / "typecheck_error.txt").read_text()
RUN_OK = (FIX / "run_ok.txt").read_text()
OBSERVED = (FIX / "observation_reached.txt").read_text()
NOT_OBSERVED = (FIX / "observation_not_reached.txt").read_text()
VERIFY_OK = (FIX / "verify_ok.txt").read_text()
VERIFY_VIOLATION = (FIX / "verify_violation.txt").read_text()
VERIFY_NO_JAVA = (FIX / "verify_no_java.txt").read_text()


def make_run(script):
    calls = []

    def run(argv, **kw):
        calls.append((argv, kw))
        rc, out = script(argv)
        return subprocess.CompletedProcess(argv, rc, stdout=out, stderr="")

    run.calls = calls  # ty: ignore[missing-attribute]
    return run


def ok_script(argv):
    return 0, RUN_OK


def test_typecheck_pass_and_fail(tmp_path):
    spec = tmp_path / "s.qnt"
    assert qa.typecheck(spec, QuintConfig(), run=make_run(ok_script)).passed
    res = qa.typecheck(spec, QuintConfig(), run=make_run(lambda a: (1, TC_ERROR)))
    assert not res.passed and "QNT404" in res.error_text


def test_typecheck_failure_stops_analysis(tmp_path):
    run = make_run(lambda a: (1, TC_ERROR))
    res = qa.analyse(tmp_path / "s.qnt", QuintConfig(), invariants=["inv"], run=run)
    assert not res.typecheck.passed and res.invariants == [] and len(run.calls) == 1


def test_invariant_trace_only_if_violated(tmp_path):
    def script(argv):
        if "run" in argv and "bad" in argv:
            return 1, VIOLATION.replace("big", "bad")
        return 0, "ok"

    res = qa.analyse(tmp_path / "s.qnt", QuintConfig(verify=False), invariants=["good", "bad"], run=make_run(script))
    good, bad = res.invariants
    assert not good.violated and good.trace is None
    assert bad.violated and bad.trace is not None and "bad" in bad.trace


def test_witnesses_and_no_max_steps(tmp_path):
    def script(argv):
        if "typecheck" in argv:
            return 0, ""
        return (0, OBSERVED) if "--observation=hit" in argv else (1, NOT_OBSERVED)

    run = make_run(script)
    res = qa.analyse(tmp_path / "s.qnt", QuintConfig(verify=False), witnesses=["hit", "miss"], run=run)
    assert [(w.observation, w.reached) for w in res.witnesses] == [("hit", True), ("miss", False)]
    for argv, _ in run.calls[1:]:
        assert not any(a.startswith("--max-steps") for a in argv)


def test_witness_distinct_from_violation_and_errors():
    assert qa.witness_reached(0, OBSERVED) and not qa.parse_violation(0, OBSERVED)
    assert not qa.witness_reached(1, NOT_OBSERVED) and qa.witness_not_reached(1, NOT_OBSERVED)
    assert not qa.witness_reached(1, VIOLATION) and not qa.parse_violation(1, NOT_OBSERVED)


def test_witness_error_flagged_when_neither_signal(tmp_path):
    res = qa.analyse(
        tmp_path / "s.qnt",
        QuintConfig(verify=False),
        witnesses=["w"],
        run=make_run(lambda a: (0, "ok") if "typecheck" in a else (1, "error: crashed")),
    )
    (w,) = res.witnesses
    assert not w.reached and w.error
    res = qa.analyse(
        tmp_path / "s.qnt",
        QuintConfig(verify=False),
        witnesses=["w"],
        run=make_run(lambda a: (0, "") if "typecheck" in a else (1, NOT_OBSERVED)),
    )
    assert not res.witnesses[0].reached and not res.witnesses[0].error


def test_parse_violation_real_output():
    assert qa.parse_violation(1, VIOLATION) and qa.parse_violation(1, VERIFY_VIOLATION)
    assert not qa.parse_violation(0, RUN_OK) and not qa.parse_violation(0, VERIFY_OK)


def test_verify_violation_records_trace(tmp_path):
    def script(argv):
        if "typecheck" in argv:
            return 0, ""
        if "verify" in argv:
            return 1, VERIFY_VIOLATION
        return 0, RUN_OK

    res = qa.analyse(tmp_path / "s.qnt", QuintConfig(), invariants=["i"], run=make_run(script))
    assert res.verify == qa.VERIFY_VIOLATION and res.verify_trace == VERIFY_VIOLATION and res.verify_completed


def test_verify_java_failure_is_error_not_violation(tmp_path):
    def script(argv):
        return (1, VERIFY_NO_JAVA) if "verify" in argv else (0, RUN_OK)

    res = qa.analyse(tmp_path / "s.qnt", QuintConfig(), invariants=["i"], run=make_run(script))
    assert res.verify == qa.VERIFY_ERROR and res.verify_trace is None and not res.verify_completed


def test_invariant_held_real_output(tmp_path):
    res = qa.analyse(
        tmp_path / "s.qnt",
        QuintConfig(verify=False),
        invariants=["small"],
        run=make_run(lambda a: (0, "") if "typecheck" in a else (0, RUN_OK)),
    )
    (inv,) = res.invariants
    assert not inv.violated and not inv.error and inv.trace is None


def test_max_samples_flag_single_place(tmp_path):
    run = make_run(ok_script)
    qa.analyse(tmp_path / "s.qnt", QuintConfig(verify=False, max_samples=7), invariants=["i"], run=run)
    assert f"{qa.MAX_SAMPLES_FLAG}=7" in run.calls[1][0]


def test_verify_skipped_no_java_still_runs(tmp_path):
    run = make_run(ok_script)
    res = qa.analyse(tmp_path / "s.qnt", QuintConfig(), invariants=["i"], java_available=False, run=run)
    assert res.verify == qa.VERIFY_SKIPPED_NO_JAVA and len(res.invariants) == 1
    assert not any("verify" in c[0] for c in run.calls)


def test_verify_skipped_when_no_invariants(tmp_path):
    run = make_run(ok_script)
    res = qa.analyse(tmp_path / "s.qnt", QuintConfig(verify=True), invariants=[], java_available=True, run=run)
    assert res.verify == qa.VERIFY_SKIPPED_NO_INVARIANTS and not res.verify_completed
    assert not any("verify" in c[0] for c in run.calls)


def test_verify_disabled(tmp_path):
    res = qa.analyse(tmp_path / "s.qnt", QuintConfig(verify=False), invariants=["i"], run=make_run(ok_script))
    assert res.verify is None


def test_verify_ok_and_bounded(tmp_path):
    run = make_run(lambda a: (0, VERIFY_OK if "verify" in a else RUN_OK))
    res = qa.analyse(tmp_path / "s.qnt", QuintConfig(verify_max_steps=9), invariants=["i"], run=run)
    assert res.verify == qa.VERIFY_OK and res.verify_completed
    assert f"{qa.VERIFY_MAX_STEPS_FLAG}=9" in run.calls[-1][0]


def test_verify_timeout_keeps_earlier_results(tmp_path):
    def run(argv, **kw):
        if "verify" in argv:
            raise subprocess.TimeoutExpired(argv, 1)
        return subprocess.CompletedProcess(argv, 0, stdout=RUN_OK, stderr="")

    res = qa.analyse(tmp_path / "s.qnt", QuintConfig(), invariants=["i"], run=run)
    assert res.verify == qa.VERIFY_DID_NOT_FINISH  # a per-check timeout, not the shared deadline
    assert res.typecheck.passed and len(res.invariants) == 1 and not res.verify_completed


def test_deadline_shared_across_steps(tmp_path):
    t = [0.0]
    seen = []

    def run(argv, **kw):
        seen.append(kw["timeout"])
        t[0] += 400
        return subprocess.CompletedProcess(argv, 0, stdout="ok", stderr="")

    res = qa.analyse(
        tmp_path / "s.qnt",
        QuintConfig(verify=False, step_timeout_minutes=20, simulate_timeout_seconds=10_000),
        invariants=["a"],
        witnesses=["w1", "w2", "w3"],
        run=run,
        clock=lambda: t[0],
    )
    assert seen == [1200, 800, 400]  # typecheck, invariants, w1; then the deadline is gone
    assert res.timed_out and [w.error for w in res.witnesses] == [True, True, True]


def test_invariants_run_in_one_process_with_seed_and_cap(tmp_path):
    run = make_run(ok_script)
    cfg = QuintConfig(verify=False)
    res = qa.analyse(tmp_path / "s.qnt", cfg, invariants=["a", "b", "c"], run=run)
    assert len(run.calls) == 2 and all(not i.violated for i in res.invariants)
    argv, kw = run.calls[1]
    assert argv[-3:] == ["a", "b", "c"] and "--seed=1" in argv and "--max-steps=25" in argv
    assert kw["timeout"] == cfg.simulate_timeout_seconds


def test_check_timeout_does_not_end_analysis(tmp_path):
    def run(argv, **kw):
        if "--observation=slow" in argv:
            raise subprocess.TimeoutExpired(argv, 1)
        return subprocess.CompletedProcess(argv, 0, stdout=OBSERVED, stderr="")

    res = qa.analyse(tmp_path / "s.qnt", QuintConfig(verify=False), witnesses=["slow", "fast"], run=run)
    assert [(w.observation, w.reached, w.error) for w in res.witnesses] == [
        ("slow", False, True),
        ("fast", True, False),
    ]


def test_unreached_witness_settled_by_model_checker(tmp_path):
    def script(argv):
        if "--observation=rare" in argv:
            return 1, NOT_OBSERVED
        if "verify" in argv and "--invariant=not(rare)" in argv:
            return 1, VERIFY_VIOLATION
        return 0, ""

    res = qa.analyse(tmp_path / "s.qnt", QuintConfig(), witnesses=["rare"], run=make_run(script))
    assert res.witnesses[0].reached


def test_verify_is_one_batched_process(tmp_path):
    run = make_run(ok_script)
    res = qa.analyse(tmp_path / "s.qnt", QuintConfig(), invariants=["a", "b"], run=run)
    verifies = [a for a, _ in run.calls if "verify" in a]
    assert len(verifies) == 1 and "--invariant=a,b" in verifies[0] and res.verify == qa.VERIFY_OK


def test_quint_path_used(tmp_path):
    run = make_run(ok_script)
    qa.typecheck(tmp_path / "s.qnt", QuintConfig(quint_path="/opt/quint"), run=run)
    assert run.calls[0][0][0] == "/opt/quint"


def test_analysis_dir_cleanup_and_failure(tmp_path):
    with qa.analysis_dir(base=tmp_path) as d:
        assert d.name.startswith(qa.TEMP_DIR_PREFIX) and d.parent == tmp_path
    assert not d.exists()
    with pytest.raises(RuntimeError), qa.analysis_dir(base=tmp_path) as d2:
        raise RuntimeError("boom")
    assert not d2.exists()


def test_analysis_dir_keep_logs_path(tmp_path, caplog):
    with caplog.at_level(logging.INFO, logger=qa.logger.name), qa.analysis_dir(keep=True, base=tmp_path) as d:
        pass
    assert d.exists() and str(d) in caplog.text


def test_log_pilot(caplog):
    with caplog.at_level(logging.INFO, logger=qa.logger.name):
        line = qa.log_pilot(
            outcome="reported",
            triage_verdict="model",
            triage_reason="state machine",
            typecheck_attempts=[False, True],
            repair_rounds=1,
            durations={"analyse": 3.14},
            verify_completed=False,
        )
    assert "typecheck=fail,pass" in line and "verify_completed=false" in line and "repair_rounds=1" in line
    assert line in caplog.text
    assert "trace" not in line
    with pytest.raises(ValueError):
        qa.log_pilot(outcome="bogus")


# --- check records (R-1.3, R-1.5, R-1.8, R-1.14) ---


def _statuses(res):
    return {c.name: c.status for c in res.checks}


def test_records_carry_argv_seed_and_duration(tmp_path):
    t = [0.0]

    def run(argv, **kw):
        t[0] += 2
        return subprocess.CompletedProcess(argv, 0, stdout=RUN_OK, stderr="")

    run_calls = []
    res = qa.analyse(
        tmp_path / "s.qnt",
        QuintConfig(seed=5),
        invariants=["a"],
        witnesses=["w"],
        run=lambda argv, **kw: run_calls.append(argv) or run(argv, **kw),
        clock=lambda: t[0],
    )
    assert [c.argv for c in res.checks] == run_calls  # exact, in execution order
    by_name = {c.name: c for c in res.checks}
    assert by_name["typecheck"].seed is None and by_name["verify"].seed is None
    assert by_name["invariants"].seed == 5 and by_name["witness:w"].seed == 5
    assert all(c.duration == 2 and c.status == "done" for c in res.checks)
    assert res.durations == {c.name: c.duration for c in res.checks}  # durations stays populated


def test_status_done_refused_error_and_cap(tmp_path):
    cases = [
        ((0, RUN_OK), "done"),
        ((1, "error: construct is unsupported by the solver"), "refused"),
        ((1, "error: crashed"), "error"),
        ((1, VIOLATION), "error"),
        ((1, NOT_OBSERVED), "error"),
    ]
    for (rc, out), want in cases:
        res = qa.analyse(
            tmp_path / "s.qnt",
            QuintConfig(verify=False),
            invariants=["i"],
            run=make_run(lambda a, rc=rc, out=out: (0, "") if "typecheck" in a else (rc, out)),
        )
        assert _statuses(res)["invariants"] == want


def test_status_oserror_is_error(tmp_path):
    def run(argv, **kw):
        if "verify" in argv:
            raise OSError
        return subprocess.CompletedProcess(argv, 0, stdout=RUN_OK, stderr="")

    res = qa.analyse(tmp_path / "s.qnt", QuintConfig(), invariants=["i"], run=run)
    assert _statuses(res)["verify"] == "error"


def test_status_did_not_finish_by_cap(tmp_path):
    def run(argv, **kw):
        if "verify" in argv:
            raise subprocess.TimeoutExpired(argv, 1)
        return subprocess.CompletedProcess(argv, 0, stdout=RUN_OK, stderr="")

    res = qa.analyse(tmp_path / "s.qnt", QuintConfig(), invariants=["i"], run=run)
    assert _statuses(res)["verify"] == "did_not_finish" and not res.timed_out


def test_status_did_not_finish_by_deadline(tmp_path):
    t = [0.0]

    def run(argv, **kw):
        t[0] += 2000  # past the 20-minute deadline
        return subprocess.CompletedProcess(argv, 0, stdout=RUN_OK, stderr="")

    res = qa.analyse(
        tmp_path / "s.qnt",
        QuintConfig(verify=False, step_timeout_minutes=20, simulate_timeout_seconds=10_000),
        invariants=["a"],
        witnesses=["w"],
        run=run,
        clock=lambda: t[0],
    )
    assert res.timed_out
    # typecheck ran; the invariants check found the deadline gone and never started a process.
    assert _statuses(res)["invariants"] == "did_not_finish"
    assert res.checks[-1].status == "did_not_finish" and res.checks[-1].status != "error"


def test_errored_check_does_not_stop_later_checks(tmp_path):
    def script(argv):
        if "typecheck" in argv:
            return 0, ""
        if "--observation=w" in argv:
            return 1, NOT_OBSERVED
        return 1, "error: crashed"  # invariants, per-invariant retry, verify

    res = qa.analyse(tmp_path / "s.qnt", QuintConfig(), invariants=["i"], witnesses=["w"], run=make_run(script))
    names = [c.name for c in res.checks]
    assert names[:2] == ["typecheck", "invariants"] and "witness:w" in names and "verify" in names
    assert _statuses(res)["invariants"] == "error"


def test_init_check_timeout_constant_and_witness_cap(tmp_path):
    run = make_run(ok_script)
    cfg = QuintConfig(verify=False)
    qa.analyse(tmp_path / "s.qnt", cfg, witnesses=["w"], run=run)
    assert qa.INIT_CHECK_TIMEOUT_SECONDS == 10  # reserved for a later phase; not applied to the typecheck
    assert run.calls[0][1]["timeout"] > qa.INIT_CHECK_TIMEOUT_SECONDS
    assert run.calls[1][1]["timeout"] == cfg.simulate_timeout_seconds


def test_no_log_line_contains_argv(tmp_path, caplog):
    run = make_run(ok_script)
    with caplog.at_level(logging.DEBUG, logger=qa.logger.name):
        res = qa.analyse(tmp_path / "s.qnt", QuintConfig(), invariants=["a"], witnesses=["w"], run=run)
    assert caplog.records
    for rec in caplog.records:
        msg = rec.getMessage()
        assert str(tmp_path) not in msg and "--seed" not in msg and RUN_OK not in msg
    assert len(res.checks) >= 3


# --- model class and escalation state (phase 02) ---
# OD-4: the deadlock / init-violation / refusal outputs below are made-up placeholders, not recorded quint output.

DEADLOCK_OUT = "error: Deadlock reached after 3 steps"
INIT_OUT = "error: initial state is not valid"
REFUSAL_OUT = "error: unsupported construct in Apalache"


def _analyse(tmp_path, script, *, witnesses=(), invariants=(), cfg=None, **kw):
    def run_script(argv):
        return (0, "") if "typecheck" in argv else script(argv)

    return qa.analyse(
        tmp_path / "s.qnt",
        cfg or QuintConfig(),
        witnesses=witnesses,
        invariants=invariants,
        run=make_run(run_script),
        **kw,
    )


def _prompt_lines(res):
    return qp._describe_witnesses(res), qp.describe_analysis([], [], res, Path("m.qnt"))


def test_class_checked(tmp_path):
    res = _analyse(tmp_path, lambda a: (0, RUN_OK), invariants=["inv"])
    assert res.model_class == qa.MODEL_CHECKED and res.model_defects == []


def test_class_init_violation(tmp_path):
    res = _analyse(tmp_path, lambda a: (1, INIT_OUT), invariants=["inv"])
    assert res.model_class == qa.MODEL_INIT_VIOLATION


def test_class_deadlock(tmp_path):
    res = _analyse(tmp_path, lambda a: (1, DEADLOCK_OUT), invariants=["inv"])
    assert res.model_class == qa.MODEL_DEADLOCK


def test_violated_invariant_named_like_a_deadlock_stays_checked(tmp_path):
    out = "[violation] Found an issue\n❌ no_deadlock\nerror: Invariant violated"
    res = _analyse(tmp_path, lambda a: (1, out), invariants=["no_deadlock"])
    assert res.model_class == qa.MODEL_CHECKED and res.model_defects == []


def test_class_dead_observation(tmp_path):
    def script(argv):
        return (1, NOT_OBSERVED) if "--observation=dead" in argv else (0, VERIFY_OK)

    res = _analyse(tmp_path, script, witnesses=["dead"])
    assert res.model_class == qa.MODEL_DEAD_OBSERVATION
    assert res.witnesses[0].escalation == qa.ESCALATION_NOT_REACHED


def test_class_solver_refusal(tmp_path):
    res = _analyse(tmp_path, lambda a: (1, REFUSAL_OUT) if "verify" in a else (0, RUN_OK), invariants=["inv"])
    assert res.verify == qa.VERIFY_ERROR
    assert res.model_class == qa.MODEL_SOLVER_REFUSAL


def test_one_class_when_several_defects_apply(tmp_path):
    def script(argv):
        if "--observation=dead" in argv:
            return 1, NOT_OBSERVED
        if "verify" in argv and "--invariant=not(dead)" in argv:
            return 0, VERIFY_OK
        return (1, REFUSAL_OUT) if "verify" in argv else (0, RUN_OK)

    res = _analyse(tmp_path, script, witnesses=["dead"], invariants=["inv"])
    assert set(res.model_defects) == {qa.MODEL_DEAD_OBSERVATION, qa.MODEL_SOLVER_REFUSAL}
    assert res.model_class == qa.pick_model_class(res.model_defects) == qa.MODEL_SOLVER_REFUSAL
    assert qa.pick_model_class([]) == qa.MODEL_CHECKED


def test_failed_simulation_not_observed_is_not_a_defect_without_clean_escalation(tmp_path):
    res = _analyse(tmp_path, lambda a: (1, NOT_OBSERVED), witnesses=["w"], cfg=QuintConfig(verify=False))
    assert res.model_class == qa.MODEL_CHECKED


@pytest.mark.parametrize("cause", ["refused", "timed_out", "java_missing", "verify_off"])
def test_unknown_state_for_each_cause(tmp_path, cause):
    def script(argv):
        if "--observation=w" in argv:
            return 1, NOT_OBSERVED
        if cause == "refused":
            return 1, REFUSAL_OUT
        if cause == "timed_out":
            raise subprocess.TimeoutExpired(argv, 1)
        return 0, ""

    cfg = QuintConfig(verify=cause != "verify_off")
    res = _analyse(tmp_path, script, witnesses=["w"], cfg=cfg, java_available=cause != "java_missing")
    (w,) = res.witnesses
    assert w.escalation == qa.ESCALATION_UNKNOWN and not w.reached
    assert qa.MODEL_DEAD_OBSERVATION not in res.model_defects
    lines, text = _prompt_lines(res)
    assert lines == [f"- w: {qp.WITNESS_UNKNOWN_WORDING}"]
    assert "NOT reached" not in text


def test_reached_and_not_reached_wording_unchanged(tmp_path):
    res = _analyse(
        tmp_path,
        lambda a: (0, OBSERVED) if "--observation=hit" in a else (1, NOT_OBSERVED),
        witnesses=["hit", "miss"],
        cfg=QuintConfig(verify=True),
    )
    # miss: simulation not observed, escalation errored (exit 1, no violation marker) -> unknown, never NOT reached
    assert [w.escalation for w in res.witnesses] == [qa.ESCALATION_REACHED, qa.ESCALATION_UNKNOWN]
    clean = qa.WitnessOutcome("c", False, escalation=qa.ESCALATION_NOT_REACHED)
    assert qp._witness_state(clean) == "NOT reached"
    assert qp._witness_state(qa.WitnessOutcome("r", True)) == "reached"
    assert qp._witness_state(qa.WitnessOutcome("e", False, error=True)) == "could not be checked"


def test_model_class_in_report_text(tmp_path):
    res = _analyse(tmp_path, lambda a: (1, DEADLOCK_OUT), invariants=["inv"])
    _, text = _prompt_lines(res)
    assert "Model class: deadlock" in text and "limit of the model" in text
    res = _analyse(tmp_path, lambda a: (1, INIT_OUT), invariants=["inv"])
    _, text = _prompt_lines(res)
    assert "Model class: init-violation" in text and "limit of the model" not in text


# --- per-module loop (R-1.1, R-1.2, R-1.10, R-1.13, R-1.14); analyse_fn / discover / clock injected, no quint ---


def _module_result(model_class=qa.MODEL_CHECKED, *, timed_out=False, invariants=()):
    res = qa.AnalysisResult(
        typecheck=qa.TypecheckResult(True),
        invariants=[qa.InvariantOutcome(n, False) for n in invariants],
        timed_out=timed_out,
    )
    res.model_class = model_class
    return res


def _fake_analyse(script, calls):
    def analyse_fn(spec, cfg, **kw):
        calls.append((spec.name, kw, cfg))
        return script(spec.name, len([c for c in calls if c[0] == spec.name]))

    return analyse_fn


def _discover(spec):
    return [f"inv_{spec.stem}"], [f"obs_{spec.stem}"]


def test_modules_run_per_file_first_then_integration(tmp_path):
    calls = []
    analyse_fn = _fake_analyse(lambda name, n: _module_result(invariants=[name]), calls)
    specs = [tmp_path / "a.qnt", tmp_path / "b.qnt"]
    res = qa.analyse_modules(specs, tmp_path / "all.qnt", QuintConfig(), analyse_fn=analyse_fn, discover=_discover)
    assert [c[0] for c in calls] == ["a.qnt", "b.qnt", "all.qnt"]
    assert [(m.spec.name, m.integration) for m in res.modules] == [
        ("a.qnt", False),
        ("b.qnt", False),
        ("all.qnt", True),
    ]
    assert calls[0][1]["invariants"] == ["inv_a"] and calls[0][1]["witnesses"] == ["obs_a"]
    assert calls[0][1]["init_check"] is True
    # existing fields come from the integration model
    assert [i.name for i in res.invariants] == ["all.qnt"]


def test_modules_without_integration_use_last_module(tmp_path):
    analyse_fn = _fake_analyse(lambda name, n: _module_result(invariants=[name]), [])
    res = qa.analyse_modules(
        [tmp_path / "a.qnt", tmp_path / "b.qnt"], None, QuintConfig(), analyse_fn=analyse_fn, discover=_discover
    )
    assert len(res.modules) == 2 and [i.name for i in res.invariants] == ["b.qnt"]


def test_defective_or_raising_module_does_not_block_next(tmp_path):
    def script(name, n):
        if name == "a.qnt":
            return _module_result(qa.MODEL_SOLVER_REFUSAL)
        if name == "b.qnt":
            msg = "boom"
            raise RuntimeError(msg)
        return _module_result(timed_out=name == "c.qnt")

    calls = []
    specs = [tmp_path / f"{n}.qnt" for n in "abcd"]
    res = qa.analyse_modules(specs, None, QuintConfig(), analyse_fn=_fake_analyse(script, calls), discover=_discover)
    assert [c[0] for c in calls] == ["a.qnt", "b.qnt", "c.qnt", "d.qnt"]
    assert res.modules[0].result.model_class == qa.MODEL_SOLVER_REFUSAL
    assert res.modules[1].error == "analysis raised" and not res.modules[1].result.typecheck.passed
    assert res.timed_out  # partial results still reported, with the flag (R-1.13)
    assert res.modules[3].result.typecheck.passed


def test_init_violation_gets_one_repair_round_then_reanalysed(tmp_path):
    seen = []

    def script(name, n):
        return _module_result(qa.MODEL_INIT_VIOLATION if n == 1 else qa.MODEL_CHECKED)

    calls = []
    res = qa.analyse_modules(
        [tmp_path / "a.qnt"],
        None,
        QuintConfig(),
        analyse_fn=_fake_analyse(script, calls),
        discover=_discover,
        repair_init=lambda spec, first: seen.append((spec.name, first.model_class)),
    )
    assert seen == [("a.qnt", qa.MODEL_INIT_VIOLATION)] and len(calls) == 2
    rec = res.modules[0]
    assert rec.repair_rounds == 1 and not rec.limit and rec.result.model_class == qa.MODEL_CHECKED


def test_init_violation_still_failing_is_reported_as_limit_after_one_round(tmp_path):
    repairs = []
    calls = []
    res = qa.analyse_modules(
        [tmp_path / "a.qnt", tmp_path / "b.qnt"],
        None,
        QuintConfig(),
        analyse_fn=_fake_analyse(lambda name, n: _module_result(qa.MODEL_INIT_VIOLATION), calls),
        discover=_discover,
        repair_init=lambda spec, first: repairs.append(spec.name),
    )
    assert repairs == ["a.qnt", "b.qnt"] and len(calls) == 4  # never a second repair
    assert all(m.limit and m.repair_rounds == 1 for m in res.modules)


def test_repair_failure_keeps_first_analysis_and_continues(tmp_path):
    def repair(spec, first):
        msg = "agent down"
        raise RuntimeError(msg)

    calls = []
    res = qa.analyse_modules(
        [tmp_path / "a.qnt", tmp_path / "b.qnt"],
        None,
        QuintConfig(),
        analyse_fn=_fake_analyse(
            lambda name, n: _module_result(qa.MODEL_INIT_VIOLATION if name == "a.qnt" else qa.MODEL_CHECKED), calls
        ),
        discover=_discover,
        repair_init=repair,
    )
    assert res.modules[0].error == "repair failed" and res.modules[0].limit
    assert [c[0] for c in calls] == ["a.qnt", "b.qnt"]


def test_no_repair_hook_reports_limit_without_repair(tmp_path):
    res = qa.analyse_modules(
        [tmp_path / "a.qnt"],
        None,
        QuintConfig(),
        analyse_fn=_fake_analyse(lambda name, n: _module_result(qa.MODEL_INIT_VIOLATION), []),
        discover=_discover,
    )
    assert res.modules[0].limit and res.modules[0].repair_rounds == 0


def test_shared_deadline_covers_repair_and_later_modules(tmp_path):
    t = [0.0]

    def script(name, n):
        t[0] += 700  # each analysis run burns 700 s of a 1200 s deadline
        return _module_result(qa.MODEL_INIT_VIOLATION if name == "a.qnt" else qa.MODEL_CHECKED)

    def repair(spec, first):
        t[0] += 400  # the repair agent's time counts too

    calls = []
    cfg = QuintConfig(step_timeout_minutes=20)
    res = qa.analyse_modules(
        [tmp_path / "a.qnt", tmp_path / "b.qnt"],
        None,
        cfg,
        analyse_fn=_fake_analyse(script, calls),
        discover=_discover,
        repair_init=repair,
        clock=lambda: t[0],
    )
    # a runs (700), repair (1100): 100 s left for the re-run, which burns the rest; b finds the deadline gone.
    assert [c[0] for c in calls] == ["a.qnt", "a.qnt"]
    assert calls[1][2].step_timeout_minutes == pytest.approx(100 / 60)
    b = res.modules[1]
    assert b.result.timed_out and not b.result.typecheck.passed and b.error is None  # did not finish, not error
    assert res.timed_out


def test_real_init_check_records_check_and_skips_rest_on_init_violation(tmp_path):
    def script(argv):
        if "--max-samples=1" in argv:
            return 1, "error: initialization failed"
        return 0, RUN_OK

    run = make_run(script)
    res = qa.analyse(tmp_path / "s.qnt", QuintConfig(), invariants=["inv"], witnesses=["w"], run=run, init_check=True)
    assert [c.name for c in res.checks] == ["typecheck", "init"]
    assert res.checks[1].status == qa.STATUS_ERROR and res.model_class == qa.MODEL_INIT_VIOLATION
    assert run.calls[1][1]["timeout"] == qa.INIT_CHECK_TIMEOUT_SECONDS


def test_real_init_check_clean_continues_and_is_off_by_default(tmp_path):
    res = qa.analyse(
        tmp_path / "s.qnt", QuintConfig(verify=False), invariants=["inv"], run=make_run(ok_script), init_check=True
    )
    assert [c.name for c in res.checks] == ["typecheck", "init", "invariants"]
    plain = qa.analyse(tmp_path / "s.qnt", QuintConfig(verify=False), invariants=["inv"], run=make_run(ok_script))
    assert [c.name for c in plain.checks] == ["typecheck", "invariants"]


# --- offline entry (R-1.11) ---


@contextlib.contextmanager
def _no_server(cfg, *, java_available):
    yield ApalacheServer()


def test_analyse_directory_runs_every_qnt_file_sorted_without_repair(tmp_path):
    for name in ("b.qnt", "a.qnt", "notes.txt"):
        (tmp_path / name).write_text("module m {}")
    calls = []
    analyse_fn = _fake_analyse(lambda name, n: _module_result(invariants=[name]), calls)
    res = qa.analyse_directory(tmp_path, QuintConfig(), analyse_fn=analyse_fn, discover=_discover, apalache=_no_server)
    assert [c[0] for c in calls] == ["a.qnt", "b.qnt"]
    assert [m.spec.name for m in res.modules] == ["a.qnt", "b.qnt"]
    assert not any(m.integration for m in res.modules)


def test_analyse_directory_empty_directory_gives_empty_result(tmp_path):
    res = qa.analyse_directory(tmp_path, QuintConfig(), discover=_discover)
    assert res.modules == [] and res.typecheck.passed


def test_analyse_directory_uses_seed_and_max_steps_and_records_them(tmp_path):
    (tmp_path / "a.qnt").write_text("module a {\n val inv_ok = true\n}")
    argvs = []

    def run(argv, **kw):
        argvs.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    cfg = QuintConfig(seed=7, max_steps=11, verify=False)
    res = qa.analyse_directory(tmp_path, cfg, run=run, java_available=False)
    sim = [a for a in argvs if a[1] == "run" and any(x.startswith("--invariant") for x in a)]
    assert sim and all("--seed=7" in a and "--max-steps=11" in a for a in sim)
    assert {c.seed for c in res.checks if c.name == "invariants"} == {7}


# --- per-pass Apalache server (R-6.1) ---


def _recording_run(argvs, returncode=0, output=""):
    def run(argv, **kw):
        argvs.append(list(argv))
        return subprocess.CompletedProcess(argv, returncode, stdout=output, stderr="")

    return run


def test_build_verify_argv_adds_endpoint_only_when_given(tmp_path):
    spec = tmp_path / "a.qnt"
    assert not any("server-endpoint" in a for a in qa.build_verify_argv("quint", spec, "inv", 8))
    argv = qa.build_verify_argv("quint", spec, "inv", 8, "localhost:4242")
    assert "--server-endpoint=localhost:4242" in argv and argv[-1] == str(spec)


def test_analyse_passes_endpoint_to_verify_and_reach_escalation(tmp_path):
    spec = tmp_path / "a.qnt"
    spec.write_text("module a {}")
    argvs: list[list[str]] = []

    def run(argv, **kw):
        argvs.append(list(argv))
        out = "[not observed]" if "--observation" in " ".join(argv) else ""
        code = 1 if out else 0
        return subprocess.CompletedProcess(argv, code, stdout=out, stderr="")

    res = qa.analyse(
        spec, QuintConfig(), invariants=["inv"], witnesses=["obs"], run=run, server=ApalacheServer("localhost:4242")
    )
    verifies = [a for a in argvs if a[1] == "verify"]
    assert len(verifies) == 2
    assert all("--server-endpoint=localhost:4242" in a for a in verifies)
    assert res.verify == qa.VERIFY_OK


def test_analyse_without_server_adds_no_endpoint(tmp_path):
    spec = tmp_path / "a.qnt"
    spec.write_text("module a {}")
    argvs: list[list[str]] = []
    qa.analyse(spec, QuintConfig(), invariants=["inv"], run=_recording_run(argvs))
    assert not any("--server-endpoint" in " ".join(a) for a in argvs)


def _obs_run(argvs):
    def run(argv, **kw):
        argvs.append(list(argv))
        if "--observation" in " ".join(argv):
            return subprocess.CompletedProcess(argv, 1, stdout="[not observed]", stderr="")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    return run


def test_analyse_failed_server_records_verify_error_and_runs_no_verify(tmp_path):
    spec = tmp_path / "a.qnt"
    spec.write_text("module a {}")
    argvs: list[list[str]] = []
    res = qa.analyse(
        spec,
        QuintConfig(),
        invariants=["inv"],
        witnesses=["obs"],
        run=_obs_run(argvs),
        server=ApalacheServer(failed=True),
    )
    assert not any(a[1] == "verify" for a in argvs)
    assert res.verify == qa.VERIFY_ERROR
    rec = next(c for c in res.checks if c.name == "verify")
    assert rec.status == qa.STATUS_ERROR
    assert not any(c.name.startswith("reach:") for c in res.checks)
    assert res.witnesses[0].escalation == qa.ESCALATION_UNKNOWN


def test_analyse_directory_starts_one_server_per_call_and_stops_it(tmp_path):
    for name in ("a.qnt", "b.qnt"):
        (tmp_path / name).write_text("module m {}")
    events: list[str] = []

    @contextlib.contextmanager
    def apalache(cfg, *, java_available):
        events.append(f"start java={java_available}")
        try:
            yield ApalacheServer("localhost:5")
        finally:
            events.append("stop")

    calls: list = []
    analyse_fn = _fake_analyse(lambda name, n: _module_result(invariants=[name]), calls)
    qa.analyse_directory(tmp_path, QuintConfig(), analyse_fn=analyse_fn, discover=_discover, apalache=apalache)
    assert events == ["start java=True", "stop"]
    assert [c[1]["server"].endpoint for c in calls] == ["localhost:5", "localhost:5"]


def test_analyse_directory_stops_server_after_module_failure(tmp_path):
    (tmp_path / "a.qnt").write_text("module m {}")
    events: list[str] = []

    @contextlib.contextmanager
    def apalache(cfg, *, java_available):
        try:
            yield ApalacheServer("localhost:5")
        finally:
            events.append("stop")

    def discover(spec):
        raise RuntimeError("boom")

    qa.analyse_directory(tmp_path, QuintConfig(), discover=discover, apalache=apalache)
    assert events == ["stop"]  # a module failure is contained; the server is still stopped


def test_analyse_directory_with_given_server_starts_none(tmp_path):
    (tmp_path / "a.qnt").write_text("module m {}")

    def apalache(cfg, *, java_available):
        raise AssertionError("must not start a server")  # noqa: TRY003

    calls: list = []
    analyse_fn = _fake_analyse(lambda name, n: _module_result(invariants=[name]), calls)
    given = ApalacheServer("localhost:9")
    qa.analyse_directory(
        tmp_path, QuintConfig(), analyse_fn=analyse_fn, discover=_discover, apalache=apalache, server=given
    )
    assert calls[0][1]["server"] is given


def test_integration_model_is_analysed_last_with_only_its_own_names(tmp_path):
    """R-3.9 with the real name discovery: imported modules keep their names, the integration module adds its own."""
    from dotharness.pr_review.runners.quint_review import discover_names

    mod = tmp_path / "01_lib_helper_go.qnt"
    mod.write_text("module a {\n  val invA = true\n  observation Seen = true\n}\n")
    other = tmp_path / "02_src_App_java.qnt"
    other.write_text("module b {\n  val invB = true\n}\n")
    integ = tmp_path / "integration.qnt"
    integ.write_text(
        "module i {\n  import a.*\n  import b.*\n  val invCross = invA and invB\n  observation Both = true\n}\n"
    )
    calls = []
    analyse_fn = _fake_analyse(lambda name, n: _module_result(), calls)
    res = qa.analyse_modules([mod, other], integ, QuintConfig(), analyse_fn=analyse_fn, discover=discover_names)
    assert [c[0] for c in calls] == [mod.name, other.name, integ.name]
    assert calls[2][1]["invariants"] == ["invCross"] and calls[2][1]["witnesses"] == ["Both"]
    assert calls[0][1]["witnesses"] == ["Seen"]
    assert res.modules[-1].integration and not res.modules[0].integration


def test_describe_analysis_names_each_module_by_label_and_hides_temp_paths(tmp_path):
    a, b, integ = tmp_path / "01_a.qnt", tmp_path / "02_b.qnt", tmp_path / "integration.qnt"
    records = [
        qa.ModuleRecord(a, False, _module_result(invariants=["invA"])),
        qa.ModuleRecord(b, False, _module_result(qa.MODEL_DEADLOCK, invariants=["invB"])),
        qa.ModuleRecord(integ, True, _module_result(invariants=["invCross"])),
    ]
    result = _module_result(invariants=["invCross"])
    result.modules = records
    labels = {a: "lib/a.go", b: "src/B.java", integ: "integration model"}
    text = qp.describe_analysis([], [], result, integ, labels)
    assert "### Module: lib/a.go" in text and "### Module: src/B.java" in text
    assert "### Integration model: integration model" in text and "invCross: no violation found" in text
    assert "01_a.qnt" not in text and "deadlock" in text


# --- mutation check (C7, R-3.10, R-3.11) ---


def _mutation_dir(tmp_path, imp='import A.* from "./01_a"'):
    callee = tmp_path / "01_a.qnt"
    callee.write_text("module A { var n: int }\n")
    contract = tmp_path / "contract_01_a.qnt"
    contract.write_text("module AEnv { var n: int }\n")
    integ = tmp_path / "integration.qnt"
    text = f"module I {{\n  {imp}\n  val invGood = n >= 0\n  val invBad = n < 3\n}}\n"
    integ.write_text(text)
    return callee, contract, integ, text


def _held(*names):
    return [qa.InvariantOutcome(n, False) for n in names]


def _mutant_run(script):
    """Fake process runner: ``script(argv, text_of_spec)`` -> (rc, output); sees the copy's text."""

    def inner(argv):
        spec = next((Path(a) for a in argv if a.endswith(".qnt")), None)
        return script(argv, spec.read_text() if spec and spec.exists() else "")

    return make_run(inner)


def test_mutation_verdict_unchanged_is_listed(tmp_path):
    callee, contract, integ, _ = _mutation_dir(tmp_path)
    seen = []

    def script(argv, text):
        seen.append(text)
        return 0, RUN_OK

    run = _mutant_run(script)
    res = qa.mutation_check(integ, _held("invGood"), {callee: contract}, QuintConfig(), run=run)
    assert [(e.invariant, e.callee, e.status) for e in res.entries] == [("invGood", callee, qa.MUTATION_UNCHANGED)]
    assert res.does_not_cover == res.entries and not res.not_checked
    # the copy imports the contract, runs only the invariant simulation, and is removed again
    assert 'import AEnv.* from "./contract_01_a"' in seen[0]
    assert "--invariants" in run.calls[0][0] and "invGood" in run.calls[0][0]
    assert [c.name for c in res.checks] == ["mutation:invariants"]
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(["01_a.qnt", "contract_01_a.qnt", "integration.qnt"])


def test_mutation_verdict_changed_is_not_listed(tmp_path):
    callee, contract, integ, _ = _mutation_dir(tmp_path)
    run = _mutant_run(lambda argv, text: (1, VIOLATION.replace("big", "invGood")))
    res = qa.mutation_check(integ, _held("invGood"), {callee: contract}, QuintConfig(), run=run)
    assert [e.status for e in res.entries] == [qa.MUTATION_CHANGED]
    assert res.does_not_cover == [] and res.not_checked == []


def test_mutation_only_unchanged_invariants_are_listed(tmp_path):
    callee, contract, integ, _ = _mutation_dir(tmp_path)
    run = _mutant_run(lambda argv, text: (1, VIOLATION.replace("big", "invBad")))
    res = qa.mutation_check(integ, _held("invGood", "invBad"), {callee: contract}, QuintConfig(), run=run)
    assert {e.invariant: e.status for e in res.entries} == {
        "invGood": qa.MUTATION_UNCHANGED,
        "invBad": qa.MUTATION_CHANGED,
    }


def test_mutation_budget_exhausted_skips_without_running(tmp_path):
    callee, contract, integ, _ = _mutation_dir(tmp_path)
    ticks = iter(range(0, 10**6, 10_000))
    run = _mutant_run(lambda argv, text: (0, RUN_OK))
    res = qa.mutation_check(
        integ, _held("invGood"), {callee: contract}, QuintConfig(), run=run, clock=lambda: next(ticks)
    )
    assert [e.status for e in res.entries] == [qa.MUTATION_NOT_CHECKED] and res.does_not_cover == []
    assert run.calls == []


@pytest.mark.parametrize("script", [lambda argv, text: (1, "error: crashed"), lambda argv, text: (2, "")])
def test_mutation_recheck_error_is_not_listed_and_not_claimed(tmp_path, script):
    callee, contract, integ, _ = _mutation_dir(tmp_path)
    res = qa.mutation_check(integ, _held("invGood"), {callee: contract}, QuintConfig(), run=_mutant_run(script))
    assert [e.status for e in res.entries] == [qa.MUTATION_NOT_CHECKED] and res.does_not_cover == []


def test_mutation_recheck_timeout_is_not_checked(tmp_path):
    callee, contract, integ, _ = _mutation_dir(tmp_path)

    def run(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 1)

    res = qa.mutation_check(integ, _held("invGood"), {callee: contract}, QuintConfig(), run=run)
    assert [e.status for e in res.entries] == [qa.MUTATION_NOT_CHECKED]
    assert [c.status for c in res.checks] == [qa.STATUS_DID_NOT_FINISH]


def test_mutation_without_contract_or_import_is_not_checked(tmp_path):
    callee, contract, integ, _ = _mutation_dir(tmp_path, imp='import Other.* from "./03_other"')
    run = _mutant_run(lambda argv, text: (0, RUN_OK))
    for contracts in ({}, {callee: contract}):
        res = qa.mutation_check(integ, _held("invGood"), contracts, QuintConfig(), run=run)
        assert [(e.callee, e.status) for e in res.entries] == [(None, qa.MUTATION_NOT_CHECKED)]
    assert run.calls == []


def test_mutation_no_held_invariants_means_no_step(tmp_path):
    callee, contract, integ, _ = _mutation_dir(tmp_path)
    run = _mutant_run(lambda argv, text: (0, RUN_OK))
    baseline = [qa.InvariantOutcome("invGood", True, "t"), qa.InvariantOutcome("invBad", False, error=True)]
    res = qa.mutation_check(integ, baseline, {callee: contract}, QuintConfig(), run=run)
    assert res.entries == [] and run.calls == []
    assert qa.mutation_check(integ, [], {callee: contract}, QuintConfig(), run=run).entries == []


def test_mutation_leaves_the_integration_model_and_callee_untouched(tmp_path):
    callee, contract, integ, text = _mutation_dir(tmp_path)
    qa.mutation_check(
        integ, _held("invGood"), {callee: contract}, QuintConfig(), run=_mutant_run(lambda a, t: (0, RUN_OK))
    )
    assert integ.read_text() == text and callee.read_text() == "module A { var n: int }\n"


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ('import A.* from "./01_a"', 'import AEnv.* from "./contract_01_a"'),
        ('import A.* from "./01_a.qnt"', 'import AEnv.* from "./contract_01_a"'),
        ('import A as X from "./01_a"', 'import AEnv as X from "./contract_01_a"'),
        ('import A from "./01_a"', 'import AEnv as A from "./contract_01_a"'),
        ('import B.* from "./02_b"', None),
    ],
)
def test_substitute_import_is_textual_on_the_import_line(tmp_path, line, expected):
    callee, contract, _, _ = _mutation_dir(tmp_path)
    text = f'module I {{\n  {line}\n  import B.* from "./02_b"\n  val inv = true\n}}\n'
    out = qa.substitute_import(text, callee, contract)
    if expected is None:
        assert out is None
    else:
        assert out is not None and expected in out and 'import B.* from "./02_b"' in out


def test_substitute_import_needs_a_module_in_the_contract(tmp_path):
    callee, contract, _, text = _mutation_dir(tmp_path)
    contract.write_text("// no module here\n")
    assert qa.substitute_import(text, callee, contract) is None


def test_raising_last_module_does_not_mask_earlier_result(tmp_path):
    def script(name, n):
        if name == "b.qnt":
            msg = "boom"
            raise RuntimeError(msg)
        return _module_result(invariants=[name])

    res = qa.analyse_modules(
        [tmp_path / "a.qnt", tmp_path / "b.qnt"],
        None,
        QuintConfig(),
        analyse_fn=_fake_analyse(script, []),
        discover=_discover,
    )
    assert res.typecheck.passed and [i.name for i in res.invariants] == ["a.qnt"]
    assert res.modules[1].error == "analysis raised"


def test_each_module_gets_a_share_of_the_deadline(tmp_path):
    limits = []

    def analyse_fn(spec, cfg, **kwargs):
        limits.append(cfg.step_timeout_minutes)
        return _module_result()

    cfg = QuintConfig(step_timeout_minutes=10)
    qa.analyse_modules(
        [tmp_path / "a.qnt", tmp_path / "b.qnt"],
        None,
        cfg,
        analyse_fn=analyse_fn,
        discover=_discover,
        clock=lambda: 0.0,
    )
    assert limits == [5, 10]  # frozen clock: the first took nothing, so the last gets all that remains
