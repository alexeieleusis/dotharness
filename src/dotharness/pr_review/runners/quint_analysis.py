"""Deterministic Quint analysis step (no backend call, no phase key).

Runs typecheck, invariant search, witness runs and an optional Apalache verify
on one consolidated ``.qnt`` spec inside a temp dir outside the clone. The
whole analysis counts as one step bounded by ``step_timeout_minutes``.

Everything returned here is data only: raw Quint error text and traces are for
the repair loop / report step and must never be posted verbatim to a PR.
No trace-length statistics are collected (D-27).
"""

from __future__ import annotations

import logging
import shutil
import subprocess
import tempfile
import time
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from dotharness.pr_review.config import QuintConfig

logger = logging.getLogger(__name__)

TEMP_DIR_PREFIX = "harness-pr-quint-"

VERIFY_SKIPPED_NO_JAVA = "skipped: no Java"
VERIFY_SKIPPED_NO_INVARIANTS = "skipped: no invariants"
VERIFY_DID_NOT_FINISH = "did not finish"
VERIFY_OK = "ok"
VERIFY_VIOLATION = "violation"
VERIFY_ERROR = "error"

OUTCOMES = ("reported", "not modelled", "failed", "skipped-unavailable", "unfinished")

# --- O-2 (settled against Quint 0.35.0 / Apalache 0.62.4): CLI flags and output
# markers live here only. All flags take the ``--flag=value`` form. ---
MAX_SAMPLES_FLAG = "--max-samples"
INVARIANT_FLAG = "--invariant"  # `run`: one name/expression; `verify`: comma-separated names
OBSERVATION_FLAG = "--observation"
VERIFY_MAX_STEPS_FLAG = "--max-steps"  # `verify` only; never passed to `run` (FR-6.3)
# `quint run` and `quint verify` print this on a violated invariant (exit code 1).
VIOLATION_MARKER = "[violation]"
# `quint run --observation`: reached -> "[observed]" (exit 0, run stops at the
# first trace that reaches it); not reached -> "[not observed]" (exit 1).
OBSERVED_MARKER = "[observed]"
NOT_OBSERVED_MARKER = "[not observed]"


def build_typecheck_argv(quint: str, spec: Path) -> list[str]:
    return [quint, "typecheck", str(spec)]


def build_invariant_argv(quint: str, spec: Path, invariant: str, max_samples: int) -> list[str]:
    return [quint, "run", f"{MAX_SAMPLES_FLAG}={max_samples}", f"{INVARIANT_FLAG}={invariant}", str(spec)]


def build_witness_argv(quint: str, spec: Path, observation: str) -> list[str]:
    # Deliberately no --max-steps (D-8).
    return [quint, "run", f"{OBSERVATION_FLAG}={observation}", str(spec)]


def build_verify_argv(quint: str, spec: Path, invariant: str, max_steps: int) -> list[str]:
    return [quint, "verify", f"{VERIFY_MAX_STEPS_FLAG}={max_steps}", f"{INVARIANT_FLAG}={invariant}", str(spec)]


def parse_violation(returncode: int, output: str) -> bool:
    """Whether a `quint run`/`verify` result reports a violation."""
    return returncode != 0 and VIOLATION_MARKER in output


def witness_reached(returncode: int, output: str) -> bool:
    """Whether a witness run reached its observation (single place for O-2)."""
    return returncode == 0 and OBSERVED_MARKER in output


def witness_not_reached(returncode: int, output: str) -> bool:
    """A clean "not reached" verdict, distinct from a crash/usage error."""
    return returncode != 0 and NOT_OBSERVED_MARKER in output


# --- results ---


@dataclass
class TypecheckResult:
    passed: bool
    error_text: str = ""  # repair loop only; never PR-bound
    timed_out: bool = False


@dataclass
class InvariantOutcome:
    name: str
    violated: bool
    trace: str | None = None  # only when violated, produced in this pass (D-4)
    error: bool = False


@dataclass
class WitnessOutcome:
    observation: str
    reached: bool  # not reached is flagged by reached == False
    error: bool = False


@dataclass
class AnalysisResult:
    typecheck: TypecheckResult
    invariants: list[InvariantOutcome] = field(default_factory=list)
    witnesses: list[WitnessOutcome] = field(default_factory=list)
    verify: str | None = None
    verify_trace: str | None = None
    timed_out: bool = False
    durations: dict[str, float] = field(default_factory=dict)

    @property
    def verify_completed(self) -> bool:
        return self.verify in (VERIFY_OK, VERIFY_VIOLATION)


@dataclass
class _Run:
    returncode: int
    output: str
    timed_out: bool = False


class _Deadline:
    def __init__(self, seconds: float, clock=time.monotonic) -> None:
        self._clock = clock
        self._end = clock() + seconds

    def remaining(self) -> float:
        return self._end - self._clock()


def _typecheck_result(res: _Run) -> TypecheckResult:
    return TypecheckResult(
        res.returncode == 0 and not res.timed_out, res.output if res.returncode else "", res.timed_out
    )


def _run(argv: Sequence[str], deadline: _Deadline, cwd: Path, run=subprocess.run) -> _Run:
    remaining = deadline.remaining()
    if remaining <= 0:
        return _Run(-1, "", timed_out=True)
    try:
        proc = run(
            list(argv),
            capture_output=True,
            text=True,
            timeout=remaining,
            check=False,
            cwd=str(cwd),
        )
    except subprocess.TimeoutExpired:  # run() kills the child before raising
        return _Run(-1, "", timed_out=True)
    except OSError as exc:
        return _Run(-1, str(exc))
    return _Run(proc.returncode, (proc.stdout or "") + (proc.stderr or ""))


# --- temp dir ---


@contextmanager
def analysis_dir(keep: bool = False, *, base: Path | None = None) -> Generator[Path]:
    """Temp dir outside the clone; removed afterwards (also on failure) unless keep."""
    path = Path(tempfile.mkdtemp(prefix=TEMP_DIR_PREFIX, dir=str(base) if base else None))
    try:
        yield path
    finally:
        if keep:
            logger.info("quint: keeping analysis dir %s", path)
        else:
            shutil.rmtree(path, ignore_errors=True)


# --- steps ---


def quint_binary(cfg: QuintConfig) -> str:
    return cfg.quint_path or "quint"


def typecheck(spec: Path, cfg: QuintConfig, *, binary: str | None = None, run=subprocess.run) -> TypecheckResult:
    """Typecheck callable for the repair loop (FR-6.1)."""
    deadline = _Deadline(cfg.step_timeout_minutes * 60)
    res = _run(build_typecheck_argv(binary or quint_binary(cfg), spec), deadline, spec.parent, run)
    return _typecheck_result(res)


def analyse(
    spec: Path,
    cfg: QuintConfig,
    *,
    invariants: Sequence[str] = (),
    witnesses: Sequence[str] = (),
    java_available: bool = True,
    binary: str | None = None,
    run=subprocess.run,
    clock=time.monotonic,
) -> AnalysisResult:
    """Run the full deterministic analysis on ``spec`` (one step, one deadline)."""
    quint = binary or quint_binary(cfg)
    deadline = _Deadline(cfg.step_timeout_minutes * 60, clock)
    cwd = spec.parent
    durations: dict[str, float] = {}

    def timed(name: str, argv: list[str]) -> _Run:
        start = clock()
        res = _run(argv, deadline, cwd, run)
        durations[name] = clock() - start
        return res

    tc = timed("typecheck", build_typecheck_argv(quint, spec))
    tc_result = _typecheck_result(tc)
    result = AnalysisResult(typecheck=tc_result, durations=durations)
    if not tc_result.passed:
        result.timed_out = tc.timed_out
        return result

    if _run_invariants(quint, spec, invariants, cfg, timed, result) or _run_witnesses(
        quint, spec, witnesses, timed, result
    ):
        return result

    if cfg.verify:
        if not invariants:
            result.verify = VERIFY_SKIPPED_NO_INVARIANTS  # nothing to check: never claim a vacuous "ok"
        elif not java_available:
            result.verify = VERIFY_SKIPPED_NO_JAVA
        else:
            result.verify = _verify(quint, spec, invariants, cfg, timed, result)
    return result


def _run_invariants(quint, spec, invariants, cfg, timed, result: AnalysisResult) -> bool:
    """Run invariant checks; return True if the deadline was hit."""
    for inv in invariants:
        res = timed(f"invariant:{inv}", build_invariant_argv(quint, spec, inv, cfg.max_samples))
        if res.timed_out:
            result.timed_out = True
            return True
        violated = parse_violation(res.returncode, res.output)
        result.invariants.append(
            InvariantOutcome(
                inv, violated, res.output if violated else None, error=res.returncode != 0 and not violated
            )
        )
    return False


def _run_witnesses(quint, spec, witnesses, timed, result: AnalysisResult) -> bool:
    """Run witness checks; return True if the deadline was hit."""
    for obs in witnesses:
        res = timed(f"witness:{obs}", build_witness_argv(quint, spec, obs))
        if res.timed_out:
            result.timed_out = True
            return True
        reached = witness_reached(res.returncode, res.output)
        result.witnesses.append(
            WitnessOutcome(obs, reached, error=not reached and not witness_not_reached(res.returncode, res.output))
        )
    return False


def _verify(quint, spec, invariants, cfg, timed, result: AnalysisResult) -> str:
    outcome = VERIFY_OK
    for inv in invariants:
        res = timed(f"verify:{inv}", build_verify_argv(quint, spec, inv, cfg.verify_max_steps))
        if res.timed_out:
            result.timed_out = True
            return VERIFY_DID_NOT_FINISH
        if parse_violation(res.returncode, res.output):
            result.verify_trace = res.output
            return VERIFY_VIOLATION
        if res.returncode != 0:
            outcome = VERIFY_ERROR
    return outcome


# --- pilot logging (FR-11.1) ---


def log_pilot(
    *,
    outcome: str,
    triage_verdict: str | None = None,
    triage_reason: str | None = None,
    typecheck_attempts: Sequence[bool] = (),
    repair_rounds: int | None = None,
    durations: dict[str, float] | None = None,
    verify_completed: bool | None = None,
    logger_: logging.Logger | None = None,
) -> str:
    """Emit one pilot log line. No trace-length fields. Returns the line."""
    if outcome not in OUTCOMES:
        msg = f"unknown quint outcome: {outcome!r}"
        raise ValueError(msg)
    parts = [f"outcome={outcome}"]
    if triage_verdict is not None:
        parts.append(f"triage_verdict={triage_verdict}")
    if triage_reason is not None:
        parts.append(f"triage_reason={triage_reason}")
    if typecheck_attempts:
        parts.append("typecheck=" + ",".join("pass" if ok else "fail" for ok in typecheck_attempts))
    if repair_rounds is not None:
        parts.append(f"repair_rounds={repair_rounds}")
    if durations:
        parts.append("durations=" + ",".join(f"{k}:{v:.1f}s" for k, v in durations.items()))
    if verify_completed is not None:
        parts.append(f"verify_completed={str(verify_completed).lower()}")
    line = "quint pilot: " + " ".join(parts)
    (logger_ or logger).info(line)
    return line
