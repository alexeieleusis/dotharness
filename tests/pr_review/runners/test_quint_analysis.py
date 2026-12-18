"""Tests for quint_analysis using recorded CLI fixtures (no live Quint)."""

import logging
import subprocess
from pathlib import Path

import pytest

from dotharness.pr_review.config import QuintConfig
from dotharness.pr_review.runners import quint_analysis as qa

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
