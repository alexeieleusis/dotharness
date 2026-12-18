"""Deterministic Quint analysis step (no backend call, no phase key).

Runs typecheck, invariant search, witness runs and an optional Apalache verify
on one ``.qnt`` spec module (then the integration model) inside a temp dir outside the clone. The
whole analysis counts as one step bounded by ``step_timeout_minutes``.

Everything returned here is data only: raw Quint error text and traces are for
the repair loop / report step and must never be posted verbatim to a PR.
No trace-length statistics are collected (D-27).
"""

from __future__ import annotations

import logging
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable, Generator, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Final, Literal

from dotharness.pr_review.config import QuintConfig
from dotharness.pr_review.runners.quint_env import ApalacheServer, apalache_server

logger = logging.getLogger(__name__)

TEMP_DIR_PREFIX = "harness-pr-quint-"

VERIFY_SKIPPED_NO_JAVA = "skipped: no Java"
VERIFY_SKIPPED_NO_INVARIANTS = "skipped: no invariants"
VERIFY_DID_NOT_FINISH = "did not finish"
VERIFY_OK = "ok"
VERIFY_VIOLATION = "violation"
VERIFY_ERROR = "error"

# `unfinished` is internal: the pass converts it to `incomplete` before it returns.
OUTCOMES = ("reported", "not modelled", "failed", "skipped-unavailable", "unfinished", "incomplete")

# --- O-2 (settled against Quint 0.35.0 / Apalache 0.62.4): CLI flags and output
# markers live here only. All flags take the ``--flag=value`` form. ---
MAX_SAMPLES_FLAG = "--max-samples"
MAX_STEPS_FLAG = "--max-steps"
INVARIANTS_FLAG = "--invariants"  # `run`: space-separated names, all checked together
INVARIANT_FLAG = "--invariant"  # `run`: one name/expression; `verify`: comma-separated names
OBSERVATION_FLAG = "--observation"
SERVER_ENDPOINT_FLAG = "--server-endpoint"  # `verify` only: the per-pass Apalache server (R-6.1)
VERIFY_MAX_STEPS_FLAG = "--max-steps"  # `verify` only; never passed to `run` (FR-6.3)
# `quint run` and `quint verify` print this on a violated invariant (exit code 1).
VIOLATION_MARKER = "[violation]"
# `quint run --observation`: reached -> "[observed]" (exit 0, run stops at the
# first trace that reaches it); not reached -> "[not observed]" (exit 1).
OBSERVED_MARKER = "[observed]"
NOT_OBSERVED_MARKER = "[not observed]"

# P2 limit (not user-settable, DEC-5). Reserved for the initial-state check added by a later phase;
# deliberately not applied to `quint typecheck`, which stays bounded only by the shared deadline.
INIT_CHECK_TIMEOUT_SECONDS = 10

# Check statuses (R-1.3).
STATUS_DONE = "done"
STATUS_REFUSED = "refused"
STATUS_ERROR = "error"
STATUS_DID_NOT_FINISH = "did_not_finish"
CheckStatus = Literal["done", "refused", "error", "did_not_finish"]

# OD-4: which output separates "the solver or Apalache refuses a construct" from a plain error.
# These markers are PLACEHOLDERS: no recorded quint output exists yet. Replace them once the maintainer
# supplies recorded output.
REFUSAL_MARKERS = ("unsupported", "not supported", "unimplemented", "not implemented")

# Model classes (R-1.6). The first is the clean one; the rest are model defects.
ModelClass = Literal["checked", "init-violation", "deadlock", "dead-observation", "solver-refusal"]
MODEL_CHECKED: Final[ModelClass] = "checked"
MODEL_INIT_VIOLATION: Final[ModelClass] = "init-violation"
MODEL_DEADLOCK: Final[ModelClass] = "deadlock"
MODEL_DEAD_OBSERVATION: Final[ModelClass] = "dead-observation"
MODEL_SOLVER_REFUSAL: Final[ModelClass] = "solver-refusal"

# OD-6 (OPEN): precedence when several defects apply, most important first. Provisional; this tuple is the only place.
MODEL_DEFECT_PRECEDENCE: tuple[ModelClass, ...] = (
    MODEL_INIT_VIOLATION,
    MODEL_SOLVER_REFUSAL,
    MODEL_DEADLOCK,
    MODEL_DEAD_OBSERVATION,
)

# OD-4 (OPEN): output that identifies an initial-state failure and a deadlock. PLACEHOLDERS, matched case-insensitively
# on a nonzero exit; replace once recorded quint 0.35.0 output exists.
INIT_VIOLATION_MARKERS = ("initial state is not valid", "initialization failed")
DEADLOCK_MARKERS = ("deadlock",)

# Escalation states of an observation (R-1.7).
ESCALATION_REACHED = "reached"
ESCALATION_NOT_REACHED = "not reached"
ESCALATION_UNKNOWN = "unknown"
EscalationState = Literal["reached", "not reached", "unknown"]


def build_typecheck_argv(quint: str, spec: Path) -> list[str]:
    return [quint, "typecheck", str(spec)]


def build_init_argv(quint: str, spec: Path, seed: int = 1) -> list[str]:
    """P2: one short run that only has to establish the initial state."""
    return [quint, "run", str(spec), f"{MAX_SAMPLES_FLAG}=1", f"{MAX_STEPS_FLAG}=1", f"--seed={seed}"]


def build_invariant_argv(
    quint: str, spec: Path, invariants: Sequence[str] | str, max_samples: int, *, max_steps: int = 25, seed: int = 1
) -> list[str]:
    """One simulation over all ``invariants`` (combined with AND; the output names the violated ones)."""
    names = [invariants] if isinstance(invariants, str) else list(invariants)
    # The spec comes before --invariants: that flag takes every following word as a name.
    return [
        quint,
        "run",
        str(spec),
        f"{MAX_SAMPLES_FLAG}={max_samples}",
        f"{MAX_STEPS_FLAG}={max_steps}",
        f"--seed={seed}",
        INVARIANTS_FLAG,
        *names,
    ]


def build_witness_argv(
    quint: str, spec: Path, observation: str, *, max_samples: int = 10000, seed: int = 1
) -> list[str]:
    # Deliberately no --max-steps (D-8); the sample count is capped so a miss ends quickly.
    return [
        quint,
        "run",
        f"{OBSERVATION_FLAG}={observation}",
        f"{MAX_SAMPLES_FLAG}={max_samples}",
        f"--seed={seed}",
        str(spec),
    ]


def build_verify_argv(quint: str, spec: Path, invariant: str, max_steps: int, endpoint: str | None = None) -> list[str]:
    """``invariant`` is a comma-separated list of names or one expression."""
    argv = [quint, "verify", f"{VERIFY_MAX_STEPS_FLAG}={max_steps}", f"{INVARIANT_FLAG}={invariant}"]
    if endpoint:
        argv.append(f"{SERVER_ENDPOINT_FLAG}={endpoint}")
    return [*argv, str(spec)]


def violated_names(output: str, candidates: Sequence[str]) -> list[str]:
    """Names from ``candidates`` that the checker marks with a cross in ``output``."""
    marked = {m.strip() for m in re.findall(r"❌\s*(.+)", output)}
    return [c for c in candidates if c in marked]


def parse_violation(returncode: int, output: str) -> bool:
    """Whether a `quint run`/`verify` result reports a violation."""
    return returncode != 0 and VIOLATION_MARKER in output


def witness_reached(returncode: int, output: str) -> bool:
    """Whether a witness run reached its observation (single place for O-2)."""
    return returncode == 0 and OBSERVED_MARKER in output


def witness_not_reached(returncode: int, output: str) -> bool:
    """A clean "not reached" verdict, distinct from a crash/usage error."""
    return returncode != 0 and NOT_OBSERVED_MARKER in output


def is_init_violation(returncode: int, output: str) -> bool:
    """Whether a check's output reports a failed initial state (OD-4: placeholder markers)."""
    lowered = output.lower()
    return returncode != 0 and any(marker in lowered for marker in INIT_VIOLATION_MARKERS)


def is_deadlock(returncode: int, output: str) -> bool:
    """Whether a check's output reports that no action is enabled (OD-4: placeholder markers)."""
    lowered = output.lower()
    return returncode != 0 and any(marker in lowered for marker in DEADLOCK_MARKERS)


def pick_model_class(defects: Sequence[ModelClass]) -> ModelClass:
    """The one class for a module: the first of MODEL_DEFECT_PRECEDENCE present in ``defects``, else checked."""
    for model_class in MODEL_DEFECT_PRECEDENCE:
        if model_class in defects:
            return model_class
    return MODEL_CHECKED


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
    # Exactly one state (R-1.7); derived from reached/error when not given. unknown must never read "not reached".
    escalation: EscalationState | None = None

    def __post_init__(self) -> None:
        if self.escalation is None:
            if self.reached:
                self.escalation = ESCALATION_REACHED
            else:
                self.escalation = ESCALATION_UNKNOWN if self.error else ESCALATION_NOT_REACHED


@dataclass
class CheckRecord:
    """One quint process: what ran, with which seed, for how long, and how it ended (G7)."""

    name: str
    argv: list[str]
    seed: int | None
    duration: float
    status: CheckStatus


@dataclass
class ModuleRecord:
    """What happened to one module (a per-file spec or the integration model) in the per-module loop (R-1.1)."""

    spec: Path
    integration: bool
    result: AnalysisResult
    repair_rounds: int = 0  # 0 or 1: the single init-violation repair round (R-1.10)
    limit: bool = False  # still init-violation after the repair round (or no repair available): a reported limit
    error: str | None = None  # fixed short reason when the module's analysis or repair raised


@dataclass
class AnalysisResult:
    typecheck: TypecheckResult
    invariants: list[InvariantOutcome] = field(default_factory=list)
    witnesses: list[WitnessOutcome] = field(default_factory=list)
    verify: str | None = None
    verify_trace: str | None = None
    timed_out: bool = False
    durations: dict[str, float] = field(default_factory=dict)
    checks: list[CheckRecord] = field(default_factory=list)
    model_class: ModelClass = MODEL_CHECKED  # one per module (R-1.6); stays checked when typecheck fails
    model_defects: list[ModelClass] = field(default_factory=list)  # every defect seen, before precedence
    modules: list[ModuleRecord] = field(
        default_factory=list
    )  # per-module records, in run order (R-1.4: beside the rest)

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


def _has_verdict(output: str) -> bool:
    """Whether the output carries a real check verdict; names/traces echoed in it must not read as model defects."""
    return VIOLATION_MARKER in output or NOT_OBSERVED_MARKER in output or "❌" in output


def classify_ending(res: _Run) -> CheckStatus:
    """Status of one finished process. The only place that maps exit codes and output to a status (OD-4)."""
    if res.timed_out:
        return STATUS_DID_NOT_FINISH
    lowered = res.output.lower()
    if res.returncode != 0 and not _has_verdict(res.output) and any(marker in lowered for marker in REFUSAL_MARKERS):
        return STATUS_REFUSED
    # Only exit 0 is "done". `quint run` exits 1 on a violated invariant ("error: Invariant violated"), so a
    # nonzero exit with a [violation] / [not observed] marker is still "error": the exit code alone cannot
    # separate a violation from another failure, and judging the verdict is model classification.
    return STATUS_DONE if res.returncode == 0 else STATUS_ERROR


def _typecheck_result(res: _Run) -> TypecheckResult:
    return TypecheckResult(
        res.returncode == 0 and not res.timed_out, res.output if res.returncode else "", res.timed_out
    )


def _run(argv: Sequence[str], deadline: _Deadline, cwd: Path, run=subprocess.run, *, cap: float | None = None) -> _Run:
    """Run ``argv``; ``cap`` limits this one process. ``timed_out`` is True when it hit ``cap`` or the deadline."""
    remaining = deadline.remaining()
    if remaining <= 0:
        return _Run(-1, "", timed_out=True)
    if cap is not None:
        remaining = min(remaining, cap)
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
    init_check: bool = False,
    server: ApalacheServer | None = None,
) -> AnalysisResult:
    """Run the full deterministic analysis on ``spec`` (one step, one deadline).

    ``init_check`` adds the P2 initial-state check; when it shows an init-violation the later checks are skipped.
    ``server`` is the per-pass Apalache server: its endpoint goes to every ``quint verify`` (also the ``reach:``
    escalations); when it failed to start, verify is recorded as an error and escalations stay unknown.
    """
    endpoint = server.endpoint if server else None
    server_failed = bool(server and server.failed)
    quint = binary or quint_binary(cfg)
    deadline = _Deadline(cfg.step_timeout_minutes * 60, clock)
    cwd = spec.parent
    durations: dict[str, float] = {}
    checks: list[CheckRecord] = []
    defects: list[ModelClass] = []

    def timed(name: str, argv: list[str], cap: float | None = None, seed: int | None = None) -> _Run:
        start = clock()
        res = _run(argv, deadline, cwd, run, cap=cap)
        duration = clock() - start
        durations[name] = duration
        status = classify_ending(res)
        checks.append(CheckRecord(name, list(argv), seed, duration, status))
        _note_defects(name, res, status, defects)
        logger.info("quint: %s: %.1fs", name, duration)  # no argv, env or output in logs (NF-4)
        return res

    tc = timed("typecheck", build_typecheck_argv(quint, spec))
    tc_result = _typecheck_result(tc)
    result = AnalysisResult(typecheck=tc_result, durations=durations, checks=checks, model_defects=defects)
    if not tc_result.passed:
        result.timed_out = tc.timed_out
        return result

    if init_check:
        timed("init", build_init_argv(quint, spec, cfg.seed), INIT_CHECK_TIMEOUT_SECONDS, cfg.seed)
        if MODEL_INIT_VIOLATION in defects:  # simulating a model whose initial state fails says nothing
            result.model_class = pick_model_class(defects)
            result.timed_out = deadline.remaining() <= 0
            return result

    # Cheap checks (simulation) first, then Apalache. A check that times out is recorded and the rest still run;
    # only the shared deadline ends the analysis.
    _run_invariants(quint, spec, invariants, cfg, timed, result, deadline)
    _run_witnesses(quint, spec, witnesses, cfg, timed, result, deadline, java_available and not server_failed, endpoint)

    if cfg.verify and deadline.remaining() > 0:
        if not invariants:
            result.verify = VERIFY_SKIPPED_NO_INVARIANTS  # nothing to check: never claim a vacuous "ok"
        elif not java_available:
            result.verify = VERIFY_SKIPPED_NO_JAVA
        elif server_failed:
            checks.append(CheckRecord("verify", [], None, 0.0, STATUS_ERROR))
            durations["verify"] = 0.0
            result.verify = VERIFY_ERROR
        else:
            result.verify = _verify(quint, spec, invariants, cfg, timed, result, endpoint)
    if deadline.remaining() <= 0:
        result.timed_out = True
    result.model_class = pick_model_class(defects)
    return result


def _note_defects(name: str, res: _Run, status: CheckStatus, defects: list[ModelClass]) -> None:
    """Record the model defect a finished check shows, if any (each class once)."""
    found: list[ModelClass] = []
    if not res.timed_out and not _has_verdict(res.output):  # a genuine violation is a finding, not a model limit
        if is_init_violation(res.returncode, res.output):
            found.append(MODEL_INIT_VIOLATION)
        if is_deadlock(res.returncode, res.output):
            found.append(MODEL_DEADLOCK)
    if status == STATUS_REFUSED and (name == "verify" or name.startswith("reach:")):
        found.append(MODEL_SOLVER_REFUSAL)
    for d in found:
        if d not in defects:
            defects.append(d)


def _run_invariants(quint, spec, invariants, cfg, timed, result: AnalysisResult, deadline) -> None:
    """One simulation for all invariants; on a violation, attribute it by name, else check each one alone."""
    if not invariants:
        return
    cap = cfg.simulate_timeout_seconds
    argv = build_invariant_argv(quint, spec, invariants, cfg.max_samples, max_steps=cfg.max_steps, seed=cfg.seed)
    res = timed("invariants", argv, cap, cfg.seed)
    if res.timed_out:
        result.timed_out = True
        result.invariants += [InvariantOutcome(inv, False, error=True) for inv in invariants]
        return
    if res.returncode == 0:
        result.invariants += [InvariantOutcome(inv, False) for inv in invariants]
        return
    bad = violated_names(res.output, invariants) if parse_violation(res.returncode, res.output) else []
    if bad:
        result.invariants += [
            InvariantOutcome(inv, inv in bad, res.output if inv in bad else None) for inv in invariants
        ]
        return
    # A usage or runtime error: find out which invariant it belongs to, one process each.
    for inv in invariants:
        if deadline.remaining() <= 0:
            result.invariants.append(InvariantOutcome(inv, False, error=True))
            continue
        one = timed(
            f"invariant:{inv}",
            build_invariant_argv(quint, spec, inv, cfg.max_samples, max_steps=cfg.max_steps, seed=cfg.seed),
            cap,
            cfg.seed,
        )
        violated = parse_violation(one.returncode, one.output)
        result.invariants.append(
            InvariantOutcome(
                inv,
                violated,
                one.output if violated else None,
                error=(one.returncode != 0 or one.timed_out) and not violated,
            )
        )


def _run_witnesses(
    quint, spec, witnesses, cfg, timed, result: AnalysisResult, deadline, java_available, endpoint=None
) -> None:
    for obs in witnesses:
        if deadline.remaining() <= 0:
            result.witnesses.append(WitnessOutcome(obs, False, error=True))
            continue
        res = timed(
            f"witness:{obs}",
            build_witness_argv(quint, spec, obs, max_samples=cfg.max_samples, seed=cfg.seed),
            cfg.simulate_timeout_seconds,
            cfg.seed,
        )
        reached = witness_reached(res.returncode, res.output)
        escalation: EscalationState = ESCALATION_REACHED if reached else ESCALATION_UNKNOWN
        can_escalate = not reached and not res.timed_out and java_available and cfg.verify
        if can_escalate and deadline.remaining() > 0:
            reached, escalation = _escalate_witness(quint, spec, obs, cfg, timed, result, res, endpoint)
        result.witnesses.append(
            WitnessOutcome(
                obs,
                reached,
                error=not reached and (res.timed_out or not witness_not_reached(res.returncode, res.output)),
                escalation=escalation,
            )
        )


def _escalate_witness(
    quint, spec, obs, cfg, timed, result: AnalysisResult, res, endpoint
) -> tuple[bool, EscalationState]:
    """Simulation may have under-sampled: the model checker settles whether the observation is reachable."""
    chk = timed(
        f"reach:{obs}",
        build_verify_argv(quint, spec, f"not({obs})", cfg.verify_max_steps + 4, endpoint),
        cfg.verify_timeout_seconds,
    )
    if parse_violation(chk.returncode, chk.output):
        return True, ESCALATION_REACHED
    if chk.returncode != 0 or chk.timed_out:
        return False, ESCALATION_UNKNOWN  # refused, timed out or errored -> stays unknown
    # clean escalation: the observation is dead
    if witness_not_reached(res.returncode, res.output) and MODEL_DEAD_OBSERVATION not in result.model_defects:
        result.model_defects.append(MODEL_DEAD_OBSERVATION)
    return False, ESCALATION_NOT_REACHED


def _verify(quint, spec, invariants, cfg, timed, result: AnalysisResult, endpoint=None) -> str:
    """One Apalache run for all invariants (the checker binds one port, so runs are sequential anyway)."""
    res = timed(
        "verify",
        build_verify_argv(quint, spec, ",".join(invariants), cfg.verify_max_steps, endpoint),
        cfg.verify_timeout_seconds,
    )
    if res.timed_out:
        return VERIFY_DID_NOT_FINISH
    if parse_violation(res.returncode, res.output):
        result.verify_trace = res.output
        return VERIFY_VIOLATION
    return VERIFY_OK if res.returncode == 0 else VERIFY_ERROR


# --- per-module loop (R-1.1, R-1.2, R-1.10) ---

# Agent that edits ``spec`` in place to fix an init-violation; ``result`` is the failed analysis (its raw text is for
# the repair prompt only). Returns when done; may raise, which leaves the first analysis as the module's result.
RepairInit = Callable[[Path, AnalysisResult], None]


def analyse_modules(
    specs: Sequence[Path],
    integration: Path | None,
    cfg: QuintConfig,
    *,
    analyse_fn: Callable[..., AnalysisResult] = analyse,
    discover: Callable[[Path], tuple[list[str], list[str]]],
    repair_init: RepairInit | None = None,
    clock: Callable[[], float] = time.monotonic,
    **analyse_kwargs,
) -> AnalysisResult:
    """Run P1-P6 for every per-file spec, then for the integration model if any, under one shared deadline.

    A module that is defective, raises, or has checks that do not finish never stops the next module (R-1.2). An
    init-violation gets exactly one repair round through ``repair_init`` and a second full run (R-1.10); its time
    counts against the shared deadline. The returned result keeps the existing fields' meaning (R-1.4): they come
    from the integration model when there is one, else from the last module, skipping modules that raised or whose
    typecheck did not finish (the last module if none ran), except ``timed_out``, which is true when
    any module hit the deadline or a check cap. All modules are in ``modules``.
    """
    deadline = _Deadline(cfg.step_timeout_minutes * 60, clock)
    records: list[ModuleRecord] = []
    jobs = [(s, False) for s in specs] + ([(integration, True)] if integration is not None else [])
    for index, (spec, is_integration) in enumerate(jobs):
        # A module gets an equal share of what is left, so one slow module cannot starve the rest (R-1.2).
        share = max(deadline.remaining(), 0) / (len(jobs) - index)
        records.append(
            _analyse_module(
                spec, is_integration, cfg, deadline, analyse_fn, discover, repair_init, clock, analyse_kwargs, share
            )
        )
    if not records:
        return AnalysisResult(typecheck=TypecheckResult(True))
    # Top-level fields come from the last module that actually ran, so a starved or raising module does not mask
    # the others as a typecheck failure; if none ran, from the last module.
    ran = [r for r in records if r.error is None and not r.result.typecheck.timed_out]
    combined = replace((ran or records)[-1].result, modules=records)
    combined.timed_out = any(r.result.timed_out for r in records)
    return combined


def _run_one(spec, cfg, deadline, analyse_fn, discover, clock, kwargs, share=float("inf")) -> AnalysisResult:
    remaining = min(deadline.remaining(), share)
    if remaining <= 0:  # the deadline wins: did not finish, not error
        return AnalysisResult(typecheck=TypecheckResult(False, timed_out=True), timed_out=True)
    invariants, observations = discover(spec)
    limited = replace(cfg, step_timeout_minutes=remaining / 60)
    return analyse_fn(
        spec, limited, invariants=invariants, witnesses=observations, clock=clock, init_check=True, **kwargs
    )


def _analyse_module(
    spec, is_integration, cfg, deadline, analyse_fn, discover, repair_init, clock, kwargs, share=float("inf")
):
    try:
        first = _run_one(spec, cfg, deadline, analyse_fn, discover, clock, kwargs, share)
    except Exception:
        logger.exception("quint: analysis of a module raised; continuing with the next")
        failed = AnalysisResult(typecheck=TypecheckResult(False))
        return ModuleRecord(spec, is_integration, failed, error="analysis raised")
    if first.model_class != MODEL_INIT_VIOLATION:
        return ModuleRecord(spec, is_integration, first)
    if repair_init is None:
        return ModuleRecord(spec, is_integration, first, limit=True)
    try:
        repair_init(spec, first)
        second = _run_one(spec, cfg, deadline, analyse_fn, discover, clock, kwargs, share)
    except Exception:
        logger.exception("quint: init-violation repair failed; keeping the first analysis")
        return ModuleRecord(spec, is_integration, first, repair_rounds=1, limit=True, error="repair failed")
    return ModuleRecord(spec, is_integration, second, repair_rounds=1, limit=second.model_class == MODEL_INIT_VIOLATION)


# --- mutation check (C7, R-3.10) ---

MUTATION_UNCHANGED = "unchanged"  # same verdict with the callee replaced: the invariant does not constrain it
MUTATION_CHANGED = "changed"
MUTATION_NOT_CHECKED = "not checked"  # budget gone, no contract, or the re-check did not settle
MutationStatus = Literal["unchanged", "changed", "not checked"]

_IMPORT_RE = re.compile(
    r"^(?P<head>[ \t]*import[ \t]+)(?P<module>\w+)(?P<tail>\.\*|[ \t]+as[ \t]+\w+)?"
    r'(?P<mid>[ \t]+from[ \t]+)"(?P<path>[^"\n]*)"',
    re.MULTILINE,
)
_MODULE_RE = re.compile(r"^\s*module\s+(\w+)", re.MULTILINE)


@dataclass
class MutationEntry:
    """One cross-component invariant against one callee (None: no callee could be substituted)."""

    invariant: str
    callee: Path | None
    status: MutationStatus


@dataclass
class MutationResult:
    entries: list[MutationEntry] = field(default_factory=list)
    checks: list[CheckRecord] = field(default_factory=list)

    @property
    def does_not_cover(self) -> list[MutationEntry]:
        return [e for e in self.entries if e.status == MUTATION_UNCHANGED]

    @property
    def not_checked(self) -> list[MutationEntry]:
        return [e for e in self.entries if e.status == MUTATION_NOT_CHECKED]


def substitute_import(text: str, spec: Path, contract: Path) -> str | None:
    """``text`` with the import of ``spec`` pointed at ``contract`` (textual, on the import line), else None.

    The contract has its own module name, so the imported name changes too: ``import M.* from`` becomes
    ``import C.* from``, ``import M as A from`` keeps its alias, and a plain ``import M from`` becomes
    ``import C as M from`` so qualified uses keep resolving. None when no import line names ``spec`` or the contract
    declares no module.
    """
    found = _MODULE_RE.search(contract.read_text(encoding="utf-8"))
    if found is None:
        return None
    new_module = found.group(1)
    done = False

    def swap(m: re.Match[str]) -> str:
        nonlocal done
        name = Path(m.group("path")).name.removesuffix(".qnt")
        if name != spec.name.removesuffix(".qnt"):
            return m.group(0)
        done = True
        tail = m.group("tail") or f" as {m.group('module')}"
        return f'{m.group("head")}{new_module}{tail}{m.group("mid")}"./{contract.name.removesuffix(".qnt")}"'

    out = _IMPORT_RE.sub(swap, text)
    return out if done else None


def mutation_check(
    integration: Path,
    baseline: Sequence[InvariantOutcome],
    contracts: dict[Path, Path],
    cfg: QuintConfig,
    *,
    binary: str | None = None,
    run=subprocess.run,
    clock=time.monotonic,
) -> MutationResult:
    """Does each cross-component invariant of ``integration`` constrain the callees it imports? (R-3.10)

    For every callee in ``contracts`` (spec path -> contract path, both in the integration model's directory) the
    import is replaced by the contract in a copy beside the integration model, never in the reviewed clone, and the
    invariants are re-checked with the same simulation as the main analysis. A verdict equal to the baseline means the
    invariant does not constrain that callee. Only invariants that held in the baseline are checked. Budget gone, a
    re-check that errors or times out, or a copy that cannot be written gives ``not checked``; nothing raises and
    nothing here changes the pass outcome.
    """
    result = MutationResult()
    held = {o.name: o for o in baseline if not o.violated and not o.error}
    names = list(held)
    if not names:
        return result
    quint = binary or quint_binary(cfg)
    deadline = _Deadline(cfg.step_timeout_minutes * 60, clock)
    cwd = integration.parent

    def timed(name: str, argv: list[str], cap: float | None = None, seed: int | None = None) -> _Run:
        start = clock()
        res = _run(argv, deadline, cwd, run, cap=cap)
        result.checks.append(CheckRecord(f"mutation:{name}", list(argv), seed, clock() - start, classify_ending(res)))
        return res

    try:
        text = integration.read_text(encoding="utf-8")
    except OSError:
        text = ""
    attempted = False
    for index, (callee, contract) in enumerate(contracts.items()):
        try:
            mutated = substitute_import(text, callee, contract)
        except OSError:
            mutated = None
        if mutated is None:
            continue
        attempted = True
        verdicts = _recheck(integration, mutated, index, names, quint, cfg, timed, deadline)
        result.entries += [MutationEntry(n, callee, _mutation_status(held[n], verdicts.get(n))) for n in names]
    if not attempted:
        result.entries = [MutationEntry(name, None, MUTATION_NOT_CHECKED) for name in names]
    return result


def _mutation_status(before: InvariantOutcome, after: InvariantOutcome | None) -> MutationStatus:
    if after is None or after.error:
        return MUTATION_NOT_CHECKED
    return MUTATION_UNCHANGED if after.violated == before.violated else MUTATION_CHANGED


def _recheck(integration, mutated, index, names, quint, cfg, timed, deadline) -> dict[str, InvariantOutcome]:
    """Invariant verdicts for the mutated copy; empty when the budget is gone or the copy cannot be written."""
    if deadline.remaining() <= 0:
        return {}
    copy = integration.with_name(f"mutation{index}_{integration.name}")
    scratch = AnalysisResult(typecheck=TypecheckResult(True))
    try:
        copy.write_text(mutated, encoding="utf-8")
        _run_invariants(quint, copy, names, cfg, timed, scratch, deadline)
    except OSError:
        return {}
    finally:
        copy.unlink(missing_ok=True)
    return {o.name: o for o in scratch.invariants}


# --- offline entry (R-1.11, R-1.12) ---


def analyse_directory(
    directory: Path,
    cfg: QuintConfig,
    *,
    discover: Callable[[Path], tuple[list[str], list[str]]] | None = None,
    apalache: Callable[..., AbstractContextManager[ApalacheServer]] = apalache_server,
    **kwargs,
) -> AnalysisResult:
    """Re-analyse a directory of ``.qnt`` files offline: no backend call, no PR access.

    Every ``*.qnt`` file directly in ``directory`` (sorted by name) is analysed as its own module through
    ``analyse_modules`` (P1-P6, shared deadline, ``cfg.seed`` and ``cfg.max_steps`` for the simulation). With more
    than one file there is no integration model: the result's top-level fields come from the last file. There is no
    repair round (``repair_init`` is not passed). ``discover`` defaults to the review's own name discovery. Extra
    keyword arguments go to ``analyse_modules`` (``analyse_fn``, ``clock``, ``binary``, ``java_available``, ...).
    One Apalache server runs for the whole call (``apalache``, injectable; skipped when a ``server`` is passed in,
    when ``cfg.verify`` is off or Java is missing, or when there is nothing to analyse).
    """
    if discover is None:
        from dotharness.pr_review.runners.quint_review import discover_names

        discover = discover_names
    specs = sorted(directory.glob("*.qnt"))
    if not specs or "server" in kwargs:
        return analyse_modules(specs, None, cfg, discover=discover, **kwargs)
    with apalache(cfg, java_available=kwargs.get("java_available", True)) as server:
        return analyse_modules(specs, None, cfg, discover=discover, server=server, **kwargs)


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
