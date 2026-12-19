"""Quint review: triage step and its reply validator, the per-file spec step, the shared typecheck repair loop, and
the pass orchestration (report step, failure semantics, timeouts, pilot logging).

Prompt building lives in ``quint_prompts`` and the triage contracts and reply validation in ``quint_triage``; both are
re-exported here so this module stays the public surface.

The triage step decides whether a PR is worth modelling (``model``) or not (``skip``) with one backend call under the
``quint_triage`` phase key, and validates the untrusted reply in Python before any later step uses it. A failed
validation or a failed run raises :class:`TriageError`; whether that is a failed pass is decided by the caller
(FR-9.1). The step never writes to the clone.

The spec step writes one ``.qnt`` per selected file under the ``quint_spec`` phase key, then runs the shared repair
loop once on each. One file failing never stops the others.

``run_quint_pass`` runs triage, spec, integrate, analyse and report in order (FR-9.1 to FR-9.3). A D-15 failure
(repair rounds exhausted) posts the harness failure comment and marks the PR. Every other failure or unfinished
ending posts a harness comment too: a non-final one (``QUINT_INCOMPLETE_MARKER``, PR left unmarked, retried) until
``MAX_ATTEMPTS`` runs have been made, then the final one (``QUINT_REVIEW_MARKER``, PR marked).
"""

from __future__ import annotations

import ast
import asyncio
import logging
import re
import subprocess
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractContextManager, ExitStack
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, cast

from dotharness.code_host.prompts import HOST_POST_INLINE_COMMENT_CMD
from dotharness.pr_review.backend import Backend
from dotharness.pr_review.config import QuintConfig
from dotharness.pr_review.runners import quint_analysis
from dotharness.pr_review.runners.common import (
    QUINT_REVIEW_MARKER,
    _matching_comments,
    check_pr_level_pass_comment_status,
    get_pr_level_flagged_locations,
    repo_identity_check,
    run_cmd,
    run_pr_level_pass,
)
from dotharness.pr_review.runners.common.git_diff import get_commentable_lines, get_head_sha
from dotharness.pr_review.runners.common.markers import QUINT_INCOMPLETE_MARKER
from dotharness.pr_review.runners.phase_backend import build_backend
from dotharness.pr_review.runners.pr_context import PrContext
from dotharness.pr_review.runners.quint_analysis import AnalysisResult, TypecheckResult
from dotharness.pr_review.runners.quint_comments import (  # noqa: F401  (re-exported: tests and callers use these via this module)
    _INVARIANT_RE,
    _OBSERVATION_RE,
    FAILURE_COMMENT,
    MAX_ATTEMPTS,
    MUTATION_HEADING,
    POST_RESERVE_SECONDS,
    _fill_post_placeholders,
    describe_mutation,
    discover_names,
    extract_assumptions,
    failure_comment_body,
    incomplete_comment_body,
)
from dotharness.pr_review.runners.quint_env import (
    ApalacheServer,
    QuintAvailability,
    apalache_server,
    check_quint_availability,
)
from dotharness.pr_review.runners.quint_prompts import (  # noqa: F401  (re-exported: tests and callers use these via this module)
    INTEGRATE_TEMPLATE,
    MAX_LISTED_FILES,
    MAX_TRACE_CHARS,
    REPORT_TEMPLATE,
    SKILL_NAMES,
    SPEC_TEMPLATE,
    TRIAGE_TEMPLATE,
    build_init_repair_prompt,
    build_integrate_repair_prompt,
    build_spec_repair_prompt,
    describe_analysis,
    describe_pr,
    render_contract_prompt,
    render_integrate_prompt,
    render_report_prompt,
    render_spec_prompt,
    render_triage_prompt,
)
from dotharness.pr_review.runners.quint_triage import (  # noqa: F401  (re-exported: tests and callers use these via this module)
    SKIP_PREFIX,
    VERDICT_MODEL,
    VERDICT_SKIP,
    PathExists,
    SelectedFile,
    TriageError,
    TriageModel,
    TriageResult,
    TriageSkip,
    dependency_order,
    is_eligible,
    parse_reply,
    skip_comment_body,
    validate_reply,
)

logger = logging.getLogger(__name__)

TRIAGE_PHASE = "quint_triage"

_TIMEOUT_GIT = 60

_ERR_TRIAGE_CALL_TIMED_OUT = "triage call timed out"
_ERR_CALL_FAILED = "triage call failed"

BackendFor = Callable[[str], Backend]
PostComment = Callable[[str], Awaitable[None]]


def git_path_exists(cwd: str, env: dict[str, str]) -> PathExists:
    """Read-only check that a path is a file at the PR head: ``git cat-file -e HEAD:<path>`` (Q-3, NG4)."""

    async def exists(path: str) -> bool:
        if path.startswith(("/", "-")) or ".." in path.split("/"):
            return False
        result = await run_cmd(
            ["git", "cat-file", "-e", f"HEAD:{path}"], cwd=cwd, env=env, timeout=_TIMEOUT_GIT, check=False
        )
        return result.returncode == 0

    return exists


# --- @source anchoring: read the annotation, resolve it to a line, validate (path, line) ---

_SOURCE_RE = re.compile(r"^\s*//\s*@source:\s*(?P<path>\S+):(?P<ref>[^\s:]+)\s*$")
_REF_RE = re.compile(r"^(?:[A-Za-z_]\w*|\d+|\d+-\d+)$", re.ASCII)
_DEF_RE = re.compile(
    r"^\s*(?:(?:export|default|public|private|protected|static|async|abstract|final|pub)\s+)*"
    r"(?:function|def|class|fn|func|interface|struct|enum|trait|type)\s+(\w+)"
)


def read_source_map(model: Path, names: tuple[list[str], list[str]]) -> dict[str, str]:
    """Element name to ``path:<ref>`` for the ``val inv*`` and ``observation`` elements of ``model`` that carry a
    ``// @source: <path>:<ref>`` line in the contiguous comment block right above their definition. ``<ref>`` is a
    symbol, a line number or ``start-end``; any other form, and elements without a result, are left out."""
    wanted = set(names[0]) | set(names[1])
    try:
        lines = model.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return {}
    out: dict[str, str] = {}
    for index, line in enumerate(lines):
        match = _INVARIANT_RE.match(line) or _OBSERVATION_RE.match(line)
        if not match or match.group(1) not in wanted or match.group(1) in out:
            continue
        source = _source_above(lines, index)
        if source:
            out[match.group(1)] = source
    return out


def _source_above(lines: list[str], index: int) -> str | None:
    """The ``path:<ref>`` of the nearest valid ``@source`` line in the comment block right above ``lines[index]``."""
    above = index - 1
    while above >= 0 and lines[above].strip().startswith("//"):
        found = _SOURCE_RE.match(lines[above])
        if found and _REF_RE.match(found.group("ref")):
            return f"{found.group('path')}:{found.group('ref')}"
        above -= 1
    return None


def _python_symbol_range(content: str, symbol: str) -> tuple[int, int] | None:
    try:
        tree = ast.parse(content)
    except (SyntaxError, ValueError):
        return None
    found = [
        (n.lineno, n.end_lineno or n.lineno)
        for n in ast.walk(tree)
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n.name == symbol
    ]
    return found[0] if len(found) == 1 else None


def _regex_symbol_range(content: str, symbol: str) -> tuple[int, int] | None:
    # Split only on "\n" like git does; str.splitlines() also breaks on \x0c, \x85, \u2028, etc.
    lines = content.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    defs = [(i + 1, m.group(1)) for i, ln in enumerate(lines) if (m := _DEF_RE.match(ln))]
    starts = [n for n, name in defs if name == symbol]
    if len(starts) != 1:
        return None
    later = [n for n, _ in defs if n > starts[0]]
    return starts[0], (later[0] - 1 if later else len(lines))


def resolve_ref_line(path: str, ref: str, content: str, commentable: set[int]) -> int | None:
    """Candidate line for ``ref`` in ``content`` (the file at HEAD), or None to drop the annotation.

    A line number must itself be commentable; a range uses its start. A symbol anchors on the first commentable
    line inside its range (its definition line is often outside the hunks); an unknown or ambiguous symbol drops."""
    if re.fullmatch(r"\d+(?:-\d+)?", ref):
        line = int(ref.split("-")[0])
        return line if line in commentable else None
    if not _REF_RE.match(ref):
        return None
    span = (_python_symbol_range if path.endswith(".py") else _regex_symbol_range)(content, ref)
    if span is None:
        return None
    return next((n for n in sorted(commentable) if span[0] <= n <= span[1]), None)


async def validate_origin(
    path: str,
    line: int,
    *,
    path_exists: PathExists,
    changed_files: Sequence[str],
    commentable: set[int],
) -> tuple[str, int] | None:
    """The validated ``(path, line)``, or None. The path must exist at HEAD and be in the PR, the line commentable.
    Never raises."""
    try:
        ok = path in changed_files and await path_exists(path) and line in commentable
    except Exception:
        logger.warning("quint origin validation failed for %s:%s", path, line, exc_info=True)
        return None
    return (path, line) if ok else None


async def _head_content(path: str, cwd: str, env: dict[str, str]) -> str | None:
    result = await run_cmd(["git", "show", f"HEAD:{path}"], cwd=cwd, env=env, timeout=_TIMEOUT_GIT, check=False)
    return result.stdout.decode("utf-8", errors="replace") if result.returncode == 0 else None


async def resolve_origins(
    source_map: Mapping[str, str], a: PassArgs, env: dict[str, str]
) -> dict[str, tuple[str, int]]:
    """Validated ``(path, line)`` per element of ``source_map``; elements that fail any step are omitted.
    Never raises, so a bad annotation never changes the pass result."""
    out: dict[str, tuple[str, int]] = {}
    cache: dict[str, tuple[str, set[int]] | None] = {}
    for name, source in source_map.items():
        try:
            path, _, ref = source.rpartition(":")
            if not path or path.startswith(("/", "-")) or ".." in path.split("/"):
                continue
            if path not in a.changed_files or not await a.path_exists(path):
                continue
            if path not in cache:
                content = await _head_content(path, a.clone_dir, env)
                lines = await get_commentable_lines(path, a.base_branch, a.clone_dir, env)
                cache[path] = None if content is None else (content, lines)
            entry = cache[path]
            if entry is None:
                continue
            line = resolve_ref_line(path, ref, *entry)
            if line is None:
                continue
            origin = await validate_origin(
                path, line, path_exists=a.path_exists, changed_files=a.changed_files, commentable=entry[1]
            )
            if origin is not None:
                out[name] = origin
        except Exception:
            logger.warning("quint origin for %s could not be resolved", name, exc_info=True)
    return out


async def triage(
    quint: QuintConfig,
    backend_for: BackendFor,
    *,
    knowledge_dir: Path,
    changed_files: Sequence[str],
    pr_context: str,
    cwd: str,
    path_exists: PathExists,
    post_comment: PostComment,
    pr_section: str = "",
) -> TriageResult:
    """Run the triage step (FR-3.1 to FR-3.6).

    Not eligible: no call, no comment, returns ``TriageSkip(eligible=False)``. Otherwise one ``quint_triage`` call;
    ``skip`` posts one marker-carrying comment and returns; ``model`` returns the validated selection. A failed run or
    reply raises TriageError.
    """
    if not is_eligible(changed_files, quint.paths):
        return TriageSkip("no changed file matches the configured paths", eligible=False)
    backend = backend_for(TRIAGE_PHASE)
    try:
        completed = await backend.run(render_triage_prompt(knowledge_dir, pr_section), cwd, context=pr_context)
    except subprocess.TimeoutExpired as e:
        raise TriageError(_ERR_TRIAGE_CALL_TIMED_OUT) from e
    if completed.returncode != 0:
        raise TriageError(_ERR_CALL_FAILED)
    reply = parse_reply(completed.stdout.decode("utf-8", errors="replace"))
    result = await validate_reply(reply, changed_files, path_exists, max_files=quint.max_files)
    if isinstance(result, TriageSkip):
        await post_comment(skip_comment_body(result.reason))
    return result


# --- typecheck repair loop (shared by the spec and integrate steps, G-1) ---

MAX_REPAIR_ROUNDS = 3

_ERR_REPAIR_CALL_TIMED_OUT = "repair call timed out"
_ERR_REPAIR_CALL_FAILED = "repair call failed"

Typecheck = Callable[[Path], TypecheckResult]
BuildRepairPrompt = Callable[[str], str]
RunAgent = Callable[[str], Awaitable["subprocess.CompletedProcess[bytes]"]]


class RepairError(Exception):
    """A repair agent call failed or timed out. Carries a short reason, never backend output or Quint text."""


@dataclass(frozen=True)
class RepairResult:
    """Outcome of the repair loop. ``passed`` False is the terminal failure result (round 3 still failed).

    Holds counts only: no Quint error text, so a caller cannot post it (FR-5, D-13).
    """

    passed: bool
    repair_rounds: int
    typecheck_runs: int


async def typecheck_with_repair(
    spec: Path,
    *,
    typecheck: Typecheck,
    build_repair_prompt: BuildRepairPrompt,
    run_agent: RunAgent,
    max_rounds: int = MAX_REPAIR_ROUNDS,
) -> RepairResult:
    """Typecheck ``spec``, repairing it with the agent for at most ``max_rounds`` rounds (FR-1 to FR-4).

    ``typecheck`` is the analysis helper's typecheck bound to its config (it runs ``quint``; this loop never does).
    ``build_repair_prompt`` turns the error text into the calling step's prompt; ``run_agent`` runs the agent from
    ``backend_for(step)`` on it, editing ``spec`` in the temp dir. The error text only travels to the prompt callable.
    Returns success at the first passing check; after the last round still failing, returns the terminal failure
    result with no further call. A failed agent call raises :class:`RepairError`. The round counter starts at zero on
    every call, so each attempt gets its own rounds (O-2).
    """
    runs = 1
    result = await asyncio.to_thread(typecheck, spec)
    for rounds in range(max_rounds + 1):
        if result.passed:
            return RepairResult(True, rounds, runs)
        if rounds == max_rounds:
            break
        prompt = build_repair_prompt(result.error_text)
        try:
            completed = await run_agent(prompt)
        except subprocess.TimeoutExpired as e:
            raise RepairError(_ERR_REPAIR_CALL_TIMED_OUT) from e
        if completed.returncode != 0:
            raise RepairError(_ERR_REPAIR_CALL_FAILED)
        result = await asyncio.to_thread(typecheck, spec)
        runs += 1
    logger.info("quint typecheck repair failed after %d rounds", max_rounds)
    return RepairResult(False, max_rounds, runs)


# --- per-file spec step (FR-4.1 to FR-4.4) ---

SPEC_PHASE = "quint_spec"

_ERR_SPEC_CALL_TIMED_OUT = "spec call timed out"
_ERR_SPEC_CALL_FAILED = "spec call failed"
_ERR_SPEC_NOT_WRITTEN = "spec call wrote no spec file"
_ERR_REPAIR_FAILED = "spec did not typecheck after repair"

RepairLoop = Callable[..., Awaitable[RepairResult]]


@dataclass(frozen=True)
class SpecOutcome:
    """Result for one selected file. ``spec`` is the written ``.qnt`` or None when the call itself failed.

    ``failure`` is a fixed short reason (never backend output or Quint text) when the file produced no typechecking
    spec; ``repair`` is the repair-loop result when it ran. ``model_class`` is the class of the per-module analysis
    (R-3.4), set only when a caller depends on this file and an analysis hook ran; None otherwise.
    """

    file: SelectedFile
    spec: Path | None
    repair: RepairResult | None
    failure: str | None
    model_class: str | None = None

    @property
    def ok(self) -> bool:
        return self.failure is None


def spec_path_for(temp_dir: Path, index: int, source_path: str) -> Path:
    """The ``.qnt`` path for a selected file: always directly inside ``temp_dir`` whatever the source path says."""
    stem = re.sub(r"[^A-Za-z0-9]+", "_", source_path).strip("_") or "file"
    return temp_dir / f"{index:02d}_{stem}.qnt"


async def _spec_one(
    backend: Backend,
    selected: SelectedFile,
    spec: Path,
    *,
    knowledge_dir: Path,
    pr_context: str,
    clone_dir: str,
    skills_dir: Path,
    temp_dir: Path,
    typecheck: Typecheck,
    repair_loop: RepairLoop,
    pr_section: str,
    dependencies: Mapping[str, Path] | None = None,
) -> SpecOutcome:
    prompt = render_spec_prompt(
        knowledge_dir,
        selected,
        spec=spec,
        clone_dir=clone_dir,
        skills_dir=skills_dir,
        pr_section=pr_section,
        dependencies=dependencies,
    )
    try:
        completed = await backend.run(prompt, str(temp_dir), context=pr_context)
    except subprocess.TimeoutExpired:
        return SpecOutcome(selected, None, None, _ERR_SPEC_CALL_TIMED_OUT)
    if completed.returncode != 0:
        return SpecOutcome(selected, None, None, _ERR_SPEC_CALL_FAILED)
    if not spec.is_file():
        return SpecOutcome(selected, None, None, _ERR_SPEC_NOT_WRITTEN)

    async def run_agent(repair_prompt: str) -> subprocess.CompletedProcess[bytes]:
        return await backend.run(repair_prompt, str(temp_dir), context=pr_context)

    try:
        repair = await repair_loop(
            spec,
            typecheck=typecheck,
            build_repair_prompt=lambda error_text: build_spec_repair_prompt(spec, error_text),
            run_agent=run_agent,
        )
    except RepairError as e:
        return SpecOutcome(selected, spec, None, str(e))
    return SpecOutcome(selected, spec, repair, None if repair.passed else _ERR_REPAIR_FAILED)


async def write_specs(
    quint: QuintConfig,
    backend_for: BackendFor,
    *,
    knowledge_dir: Path,
    files: Sequence[SelectedFile],
    pr_context: str,
    clone_dir: str,
    skills_dir: Path,
    temp_dir: Path,
    typecheck: Typecheck,
    repair_loop: RepairLoop = typecheck_with_repair,
    pr_section: str = "",
    file_timeout: Callable[[], float] | None = None,
    analyse_module: AnalyseModule | None = None,
    contract_for: ContractFor | None = None,
) -> list[SpecOutcome]:
    """Write one spec per selected file, up to ``quint.max_files``, then repair-loop each once (FR-4.1, FR-4.3).

    Generation is in dependency order (R-3.2): a file after the files it ``depends_on``, ties by list order. The
    finished spec of each dependency is named by absolute path in the prompt (R-3.3); it sits in ``temp_dir`` so the
    typecheck sees it. Outcomes come back in generation order. A ``depends_on`` entry naming a file that the
    ``max_files`` cut dropped is ignored (OD-15, provisional).

    ``analyse_module`` (R-3.4) analyses a finished spec that a caller builds on; its model class goes on the outcome.
    A dependency without a spec is left out of the caller's prompt and the caller still runs (OD-16, provisional).
    When the dependency is defective (class other than ``checked``) the caller gets a contract module instead of the
    full spec (OD-13). By default the same ``quint_spec`` agent writes it in one extra call to
    ``contract_<spec name>.qnt`` in ``temp_dir``, typechecked by the same repair loop. ``contract_for`` (async) replaces
    that. If the contract cannot be produced the caller gets the full spec.

    The backend comes only from ``backend_for("quint_spec")``. It runs with ``temp_dir`` as its working directory and
    is told the one path it may write; the clone is only named as a read-only source (NG4, O-5). A failed or timed-out
    call, a missing spec, or a failed repair is recorded on that file's outcome and the remaining files still run
    (Q-1): the caller decides what the failures mean for the pass.

    The step timeout applies to each file, not to the whole loop: ``file_timeout`` returns the seconds the next file may
    take (default ``quint.step_timeout_minutes``), and a file that exceeds it is a failed outcome so the others still run.
    """
    selected = list(files)[: max(quint.max_files, 0)]
    indexes = {item.path: i for i, item in enumerate(selected, start=1)}
    dependents = {dep for item in selected for dep in item.depends_on if dep in indexes}
    backend = backend_for(SPEC_PHASE)
    outcomes: list[SpecOutcome] = []
    done: dict[str, SpecOutcome] = {}
    contracts: dict[str, Path | None] = {}
    if contract_for is None:

        async def contract_for(outcome: SpecOutcome) -> Path | None:
            timeout = file_timeout() if file_timeout is not None else quint.step_timeout_minutes * 60
            if timeout <= 0:
                return None
            try:
                async with asyncio.timeout(timeout):
                    return await _write_contract(
                        backend,
                        outcome,
                        knowledge_dir=knowledge_dir,
                        pr_context=pr_context,
                        skills_dir=skills_dir,
                        temp_dir=temp_dir,
                        typecheck=typecheck,
                        repair_loop=repair_loop,
                        pr_section=pr_section,
                    )
            except TimeoutError:
                return None

    for item in dependency_order(selected):
        index = indexes[item.path]
        limit = file_timeout() if file_timeout is not None else quint.step_timeout_minutes * 60
        if limit <= 0:
            outcomes.append(SpecOutcome(item, None, None, _ERR_SPEC_CALL_TIMED_OUT))
            continue
        try:
            outcome = await asyncio.wait_for(
                _spec_one(
                    backend,
                    item,
                    spec_path_for(temp_dir, index, item.path),
                    knowledge_dir=knowledge_dir,
                    pr_context=pr_context,
                    clone_dir=clone_dir,
                    skills_dir=skills_dir,
                    temp_dir=temp_dir,
                    typecheck=typecheck,
                    repair_loop=repair_loop,
                    pr_section=pr_section,
                    dependencies=await _dependency_specs(item, done, contract_for, contracts),
                ),
                timeout=limit,
            )
        except TimeoutError:
            outcome = SpecOutcome(item, None, None, _ERR_SPEC_CALL_TIMED_OUT)
        if outcome.ok and outcome.spec is not None and item.path in dependents and analyse_module is not None:
            outcome = replace(outcome, model_class=await _classify(analyse_module, outcome.spec))
        outcomes.append(outcome)
        done[item.path] = outcome
    return outcomes


AnalyseModule = Callable[[Path], AnalysisResult]
ContractFor = Callable[[SpecOutcome], Awaitable[Path | None]]


async def _classify(analyse_module: AnalyseModule, spec: Path) -> str | None:
    """The model class of a finished dependency spec, or None when the analysis could not run (never raises)."""
    try:
        return (await asyncio.to_thread(analyse_module, spec)).model_class
    except Exception:
        logger.warning("quint: dependency analysis failed; the caller builds on the full spec")
        return None


async def _write_contract(
    backend: Backend,
    outcome: SpecOutcome,
    *,
    knowledge_dir: Path,
    pr_context: str,
    skills_dir: Path,
    temp_dir: Path,
    typecheck: Typecheck,
    repair_loop: RepairLoop,
    pr_section: str,
) -> Path | None:
    """One extra spec-agent call that writes ``contract_<spec name>.qnt`` for a defective dependency (OD-13).

    The contract is typechecked by the same repair loop. Any failure returns None so the caller builds on the full
    spec instead; this never raises.
    """
    full = outcome.spec
    if full is None:
        return None
    contract = temp_dir / f"contract_{full.name}"
    prompt = render_contract_prompt(
        knowledge_dir,
        outcome.file,
        full_spec=full,
        contract=contract,
        model_class=outcome.model_class or "",
        skills_dir=skills_dir,
        pr_section=pr_section,
    )

    async def run_agent(repair_prompt: str) -> subprocess.CompletedProcess[bytes]:
        return await backend.run(repair_prompt, str(temp_dir), context=pr_context)

    async def attempt() -> bool:
        completed = await backend.run(prompt, str(temp_dir), context=pr_context)
        if completed.returncode != 0 or not contract.is_file():
            return False
        repair = await repair_loop(
            contract,
            typecheck=typecheck,
            build_repair_prompt=lambda error_text: build_spec_repair_prompt(contract, error_text),
            run_agent=run_agent,
        )
        return repair.passed

    try:
        return contract if await attempt() else None
    except (TimeoutError, subprocess.TimeoutExpired, RepairError):
        return None
    except Exception:
        logger.warning("quint: contract module call failed; the caller builds on the full spec")
        return None


async def _dependency_specs(
    item: SelectedFile,
    done: Mapping[str, SpecOutcome],
    contract_for: ContractFor | None,
    contracts: dict[str, Path | None],
) -> dict[str, Path]:
    """Source path -> absolute spec path for each dependency of ``item`` that has a spec (R-3.3, R-3.4)."""
    specs: dict[str, Path] = {}
    for dep in item.depends_on:
        outcome = done.get(dep)
        if outcome is None or not outcome.ok or outcome.spec is None:
            continue  # OD-16 (provisional): no spec to build on, the caller runs without it
        defective = outcome.model_class not in (None, quint_analysis.MODEL_CHECKED)
        contract: Path | None = None
        if defective and contract_for is not None:
            # One contract per dependency: a rewrite would replace a file an earlier dependent already imports.
            if dep not in contracts:
                contracts[dep] = await contract_for(outcome)
            contract = contracts[dep]
        specs[dep] = contract or outcome.spec
    return specs


# --- integrate step (R-3.7) ---

INTEGRATE_PHASE = "quint_integrate"
INTEGRATION_NAME = "integration.qnt"

_ERR_INTEGRATE_NO_INPUT = "no specs to integrate"
_ERR_INTEGRATE_CALL_TIMED_OUT = "integrate call timed out"
_ERR_INTEGRATE_CALL_FAILED = "integrate call failed"
_ERR_INTEGRATE_REPAIR_FAILED = "integration model did not typecheck after repair"
_ERR_INTEGRATE_LOST_NAMES = "integration model lost an invariant or observation"


@dataclass(frozen=True)
class IntegrateOutcome:
    """Result of the integrate step. ``model`` is the integration model, or None when there is none: one module only,
    or the agent found no cross-component property and wrote nothing. That is not a failure.

    ``failure`` is a fixed short reason (never backend output or Quint text); the step posts nothing (FR-7.4 is the
    report child's). ``repair`` is the repair-loop result when it ran.
    """

    model: Path | None
    repair: RepairResult | None
    failure: str | None

    @property
    def ok(self) -> bool:
        return self.failure is None


def integrate_path(temp_dir: Path) -> Path:
    """The fixed integration model path, directly inside ``temp_dir`` (OD-2)."""
    return temp_dir / INTEGRATION_NAME


def missing_names(model: Path, names: Sequence[str]) -> list[str]:
    """The ``names`` that do not appear as a whole word in ``model`` (the FR-5.2 check)."""
    text = model.read_text(encoding="utf-8", errors="replace")
    return [n for n in names if not re.search(rf"(?<![A-Za-z0-9_]){re.escape(n)}(?![A-Za-z0-9_])", text)]


async def integrate_specs(
    backend_for: BackendFor,
    *,
    knowledge_dir: Path,
    specs: Sequence[Path],
    pr_context: str,
    clone_dir: str,
    skills_dir: Path,
    temp_dir: Path,
    typecheck: Typecheck,
    required_names: Sequence[str] = (),
    repair_loop: RepairLoop = typecheck_with_repair,
    pr_section: str = "",
) -> IntegrateOutcome:
    """Build an integration model that imports the module ``specs`` and may state a cross-component property.

    One module has nothing to integrate: no call, no model. With two or more, one backend call from
    ``backend_for("quint_integrate")`` runs with ``temp_dir`` as its working directory, told the one path it may write;
    the clone is only named as a read-only source (NG4, O-5). An agent that finds no cross-component property writes
    nothing: no model, not a failure. A written model goes through the shared repair loop once. Any failure (no input,
    call failed or timed out, repair failed or errored, or a name in ``required_names`` missing from the model, OD-9:
    only the integration module's own names are required, the imported modules keep theirs) is returned as a
    fixed-reason outcome; nothing is posted.
    """
    if not specs:
        return IntegrateOutcome(None, None, _ERR_INTEGRATE_NO_INPUT)
    if len(specs) == 1:
        return IntegrateOutcome(None, None, None)
    model = integrate_path(temp_dir)
    backend = backend_for(INTEGRATE_PHASE)
    prompt = render_integrate_prompt(
        knowledge_dir, specs, model=model, clone_dir=clone_dir, skills_dir=skills_dir, pr_section=pr_section
    )
    try:
        completed = await backend.run(prompt, str(temp_dir), context=pr_context)
    except subprocess.TimeoutExpired:
        return IntegrateOutcome(None, None, _ERR_INTEGRATE_CALL_TIMED_OUT)
    if completed.returncode != 0:
        return IntegrateOutcome(None, None, _ERR_INTEGRATE_CALL_FAILED)
    if not model.is_file():
        logger.info("quint: the integrate step wrote no model; no cross-component property")
        return IntegrateOutcome(None, None, None)

    async def run_agent(repair_prompt: str) -> subprocess.CompletedProcess[bytes]:
        return await backend.run(repair_prompt, str(temp_dir), context=pr_context)

    try:
        repair = await repair_loop(
            model,
            typecheck=typecheck,
            build_repair_prompt=lambda error_text: build_integrate_repair_prompt(model, error_text),
            run_agent=run_agent,
        )
    except RepairError as e:
        return IntegrateOutcome(model, None, str(e))
    if not repair.passed:
        return IntegrateOutcome(model, repair, _ERR_INTEGRATE_REPAIR_FAILED)
    if missing_names(model, required_names):
        return IntegrateOutcome(model, repair, _ERR_INTEGRATE_LOST_NAMES)
    return IntegrateOutcome(model, repair, None)


# --- report step, failure semantics, timeouts and pilot logging (FR-7.1, FR-7.2, FR-7.4, FR-9.1 to FR-9.3, FR-11.1) ---

REPORT_PHASE = "quint_report"
REPORT_LABEL = "Quint review"

OUTCOME_REPORTED = "reported"
OUTCOME_NOT_MODELLED = "not modelled"
OUTCOME_FAILED = "failed"
OUTCOME_SKIPPED_UNAVAILABLE = "skipped-unavailable"
OUTCOME_UNFINISHED = "unfinished"  # internal: converted to OUTCOME_INCOMPLETE before the pass returns
OUTCOME_INCOMPLETE = "incomplete"

_FAIL_UNEXPECTED = "unexpected error"
_FAIL_ALL_SPECS = "no spec could be written"
_FAIL_ANALYSIS_TYPECHECK = "analysed model failed its final typecheck"
_FAIL_REPORT = "report call failed or its comment was not confirmed"
_FAIL_TIMEOUT = "step exceeded its time limit"
_FAIL_BUDGET = "pass exceeded its time budget"
_FAIL_ANALYSIS_NO_RESULT = "analysis timed out before any result"
INTEGRATION_LABEL = "integration model"


async def count_incomplete_comments(host: Any, repo: Any, pr_number: int, current_user: str) -> int | None:
    """Attempts already made, for runners that keep no state: the current user's non-final comments on this PR.
    None when the host read was inconclusive."""
    matches = await _matching_comments(
        host, repo, pr_number, current_user, lambda body: QUINT_INCOMPLETE_MARKER in body
    )
    return None if matches is None else len(matches)


async def prior_attempts(host: Any, repo: Any, pr_number: int, current_user: str, from_state: int) -> int:
    """OD-7: max(state count, the PR's non-final quint comments), so a lost comment (failed post, deleted, other bot
    identity) cannot reset the attempt cap. A failed comment read falls back to the state count."""
    try:
        from_comments = await count_incomplete_comments(host, repo, pr_number, current_user)
    except Exception:
        logger.warning("PR #%d: could not count quint comments; using the state count", pr_number, exc_info=True)
        return from_state
    if from_comments is None:
        logger.warning("PR #%d: could not count quint comments; using the state count", pr_number)
        return from_state
    return max(from_state, from_comments)


@dataclass(frozen=True)
class QuintPassResult:
    """What the pass did. ``marked`` is True when the PR is done and must not be retried (a result, skip or D-15
    failure comment carries the marker). ``failure`` is a fixed reason naming step, backend and cause (FR-9.2); it
    goes to logs only, never to the PR."""

    outcome: str
    marked: bool
    failure: str | None = None
    # True when this run failed and the non-final comment was posted: the runner counts it as one attempt.
    attempted: bool = False


def _attempts(repairs: Sequence[RepairResult]) -> list[bool]:
    """Typecheck pass/fail per attempt, derived from the repair loop results (counts only)."""
    attempts: list[bool] = []
    for r in repairs:
        attempts += [False] * max(r.typecheck_runs - 1, 0) + [r.passed]
    return attempts


def log_skipped_unavailable(reason: str) -> str:
    """Log the pilot record for a pass skipped because Quint is unavailable (FR-11.1). One record per run."""
    return quint_analysis.log_pilot(outcome=OUTCOME_SKIPPED_UNAVAILABLE, triage_reason=reason)


class _StepTimeout(Exception):
    """A step or the whole pass ran out of time."""


class _Stop(Exception):
    """End the pass with this result."""

    def __init__(self, result: QuintPassResult):
        super().__init__(result.outcome)
        self.result = result


@dataclass
class _Pilot:
    triage_verdict: str | None = None
    triage_reason: str | None = None
    verify_completed: bool | None = None
    repairs: list[RepairResult] = field(default_factory=list)
    durations: dict[str, float] = field(default_factory=dict)


class _QuintPass:
    """State of one pass. Each ``_step_*`` raises :class:`_Stop` to end the pass early."""

    def __init__(self, quint, backend_for, args, clock, binary, typecheck_fn, analyse_fn, discover):
        self.quint, self.args, self.clock, self.binary = quint, args, clock, binary
        self.typecheck_fn, self.analyse_fn, self.discover = typecheck_fn, analyse_fn, discover
        self._backend_for = backend_for
        self.started = clock()
        self.pilot = _Pilot()
        self.backends: dict[str, Backend] = {}
        self.analysis: AnalysisResult | None = None
        self.server: ApalacheServer | None = None
        self.stack: ExitStack | None = None  # closes the per-pass Apalache server when the pass ends
        self.apalache: Callable[..., AbstractContextManager[ApalacheServer]] = apalache_server
        self.repair_init_hook: RepairInitAsync | None = None
        self.mutation_fn: Callable[..., quint_analysis.MutationResult] = quint_analysis.mutation_check
        self.integration: Path | None = None  # the integration model, once built (picks the repair agent)

    def backend_for(self, phase: str) -> Backend:
        self.backends[phase] = self._backend_for(phase)
        return self.backends[phase]

    def budget_left(self) -> float:
        return self.quint.budget_minutes * 60 - (self.clock() - self.started)

    def remaining(self) -> float:
        """Budget left for the steps: what is left of the pass budget minus the reserve for the incomplete comment."""
        return self.budget_left() - min(POST_RESERVE_SECONDS, self.quint.budget_minutes * 6)

    def limited(self) -> QuintConfig:
        """Config whose step timeout is capped by what is left of the pass budget (so Quint children get killed)."""
        step = min(self.quint.step_timeout_minutes, self.remaining() / 60)
        limited: QuintConfig = replace(self.quint, step_timeout_minutes=max(step, 0.0))
        return limited

    def typecheck(self, path: Path) -> TypecheckResult:
        return self.typecheck_fn(path, self.limited(), binary=self.binary)

    def analyse_module(self, spec: Path) -> AnalysisResult:
        """One module's analysis (R-3.4); runs in a worker thread, bounded by what is left of the pass budget."""
        invariants, witnesses = self.discover(spec)
        return self.analyse_fn(
            spec,
            self.limited(),
            invariants=invariants,
            witnesses=witnesses,
            java_available=self.args.java_available,
            binary=self.binary,
            init_check=True,
            server=self.server,
        )

    async def repair_init(self, spec: Path, result: AnalysisResult) -> None:
        """Default init repair (R-1.10): one agent call, then a typecheck. Raises when it fails, so the first
        analysis is kept. The result's Quint text goes nowhere: the agent re-derives the problem from the file."""
        if self.repair_init_hook is not None:
            await self.repair_init_hook(spec, result)
            return
        phase = INTEGRATE_PHASE if spec == self.integration else SPEC_PHASE
        backend = self.backend_for(phase)
        completed = await asyncio.wait_for(
            backend.run(build_init_repair_prompt(spec), str(spec.parent), context=self.args.pr_context),
            timeout=max(self.limited().step_timeout_minutes * 60, 1.0),
        )
        if completed.returncode != 0:
            raise RepairError(_ERR_REPAIR_CALL_FAILED)
        checked = await asyncio.to_thread(self.typecheck, spec)
        if not checked.passed:
            raise RepairError(_ERR_REPAIR_FAILED)

    def bridge_repair_init(self, loop: asyncio.AbstractEventLoop) -> quint_analysis.RepairInit:
        """The sync ``RepairInit`` for the analysis worker thread: runs :meth:`repair_init` on the pass's loop."""

        def bridge(spec: Path, result: AnalysisResult) -> None:
            future = asyncio.run_coroutine_threadsafe(self.repair_init(spec, result), loop)
            try:
                future.result(timeout=max(self.limited().step_timeout_minutes * 60, 1.0) + 5)
            except BaseException:
                future.cancel()
                raise

        return bridge

    def _text(self, step: str, cause: str) -> str:
        backend = self.backends.get(f"quint_{step}")
        name = getattr(backend, "backend_name", "unknown") if backend is not None else "unknown"
        return f"quint {step} step failed on backend {name}: {cause}"

    def failed(self, step: str, cause: str) -> _Stop:
        return _Stop(QuintPassResult(OUTCOME_FAILED, False, self._text(step, cause)))

    def unfinished(self, step: str, cause: str) -> _Stop:
        return _Stop(QuintPassResult(OUTCOME_UNFINISHED, False, self._text(step, cause)))

    async def exhausted(self, step: str) -> _Stop:
        """D-15: the harness (never the agent) posts the fixed failure comment, and the PR is marked."""
        try:
            await self.args.post_comment(failure_comment_body())
        except Exception:
            logger.exception("PR #%d: could not post the quint failure comment", self.args.pr_number)
            return self.failed(step, "failure comment could not be posted")
        return _Stop(QuintPassResult(OUTCOME_FAILED, True, self._text(step, "repair rounds exhausted")))

    async def timed(self, step: str, make: Callable[[], Awaitable[Any]]) -> Any:
        step_limit = self.quint.step_timeout_minutes * 60
        limit = min(step_limit, self.remaining())
        if limit <= 0:
            raise self.unfinished(step, _FAIL_BUDGET)
        begin = self.clock()
        try:
            return await asyncio.wait_for(make(), timeout=limit)
        except TimeoutError as e:
            raise self.unfinished(step, _FAIL_TIMEOUT if limit >= step_limit else _FAIL_BUDGET) from e
        finally:
            self.pilot.durations[step] = self.clock() - begin


async def _end_attempt(p: _QuintPass, result: QuintPassResult) -> QuintPassResult:
    """A failed or unfinished model run ends in a marked comment within the budget (G1, G2). The run that makes
    ``MAX_ATTEMPTS`` posts the final comment (marker, ends the pass); an earlier one posts the non-final comment and
    asks the runner to count it. An unfinished result becomes ``incomplete``."""
    attempt = p.args.prior_attempts + 1
    final = attempt >= MAX_ATTEMPTS
    outcome = OUTCOME_INCOMPLETE if result.outcome == OUTCOME_UNFINISHED else result.outcome
    elapsed = p.clock() - p.started
    body = incomplete_comment_body(p.analysis.checks if p.analysis else (), elapsed, attempt=attempt, final=final)
    try:
        await asyncio.wait_for(p.args.post_comment(body), timeout=max(p.budget_left(), 1.0))
    except Exception:
        logger.exception("PR #%d: could not post the quint incomplete comment", p.args.pr_number)
        # Non-final: ``attempted`` makes the runner count the attempt in state, so ``prior_attempts`` still advances
        # without a comment. Final: mark the PR anyway, or every cycle would re-run the whole pass and post nothing.
        return QuintPassResult(outcome, final, result.failure, attempted=not final)
    return QuintPassResult(outcome, final, result.failure, attempted=not final)


@dataclass(frozen=True)
class PassArgs:
    knowledge_dir: Path
    pr_number: int
    changed_files: Sequence[str]
    pr_context: str
    clone_dir: str
    skills_dir: Path
    java_available: bool
    path_exists: PathExists
    post_comment: PostComment
    has_comment: Callable[[], Awaitable[bool | None]]
    host_variables: Mapping[str, str]
    pr_title: str = ""
    base_branch: str = ""
    repo_name: str = ""
    pr_section: str = ""
    prior_attempts: int = 0  # failed runs of this PR already counted by the runner
    env: Mapping[str, str] = field(default_factory=dict)  # git environment for the clone (HEAD sha, origins)
    # Locations (path, line) already carrying a marked inline comment; never raises. None: nothing is known.
    flagged_locations: Callable[[], Awaitable[list[tuple[str, int]]]] | None = None


RepairInitAsync = Callable[[Path, AnalysisResult], Awaitable[None]]


@dataclass(frozen=True)
class QuintHooks:
    """Optional collaborators of a pass; tests replace them."""

    binary: str | None = None
    typecheck_fn: Callable[..., TypecheckResult] = quint_analysis.typecheck
    analyse_fn: Callable[..., AnalysisResult] = quint_analysis.analyse
    discover: Callable[[Path], tuple[list[str], list[str]]] = discover_names
    clock: Callable[[], float] = time.monotonic
    temp_base: Path | None = None
    apalache: Callable[..., AbstractContextManager[ApalacheServer]] = apalache_server  # one server per pass (R-6.1)
    # Repairs a module whose initial state is invalid (R-1.10), by editing the file in place; async, bridged to the
    # sync analysis thread. None: the default, one call to the module's own step agent.
    repair_init: RepairInitAsync | None = None
    # The mutation check (C7): re-checks cross-component invariants with a callee swapped for its contract module.
    mutation_fn: Callable[..., quint_analysis.MutationResult] = quint_analysis.mutation_check


async def _mutation_check(
    p: _QuintPass, modules: Sequence[tuple[SelectedFile, Path]], integration: Path | None, analysis: AnalysisResult
) -> quint_analysis.MutationResult | None:
    """Last analysis step (R-3.10): a reporting aid only. Never raises and never changes the outcome.

    Runs only for an integration model with cross-component invariants and only inside the remaining budget; a spent
    budget or a failing re-check leaves those invariants "not mutation-checked".
    """
    if integration is None:
        return None
    record = next((r for r in analysis.modules if r.spec == integration), None)
    if record is None or not record.result.typecheck.passed or not record.result.invariants:
        return None
    contracts = {
        path: contract for _, path in modules if (contract := path.with_name(f"contract_{path.name}")).is_file()
    }
    baseline = record.result.invariants
    if p.remaining() <= 0:
        return quint_analysis.MutationResult([
            quint_analysis.MutationEntry(o.name, None, "not checked") for o in baseline
        ])
    try:
        return await asyncio.to_thread(
            p.mutation_fn, integration, baseline, contracts, p.limited(), binary=p.binary, clock=p.clock
        )
    except Exception:
        logger.warning("quint: mutation check failed; the invariants are reported as not mutation-checked")
        return quint_analysis.MutationResult([
            quint_analysis.MutationEntry(o.name, None, "not checked") for o in baseline
        ])


def _violated_names(analysis: AnalysisResult) -> set[str]:
    results = [analysis, *(r.result for r in analysis.modules)]
    return {inv.name for result in results for inv in result.invariants if inv.violated}


def _model_sources(p: _QuintPass, specs: Sequence[Path], violated: set[str]) -> dict[str, str]:
    """``@source`` annotations of the violated elements across the specs; a name annotated differently in two specs
    is ambiguous and left out."""
    found: dict[str, str] = {}
    ambiguous: set[str] = set()
    for spec in dict.fromkeys(specs):
        try:
            names = p.discover(spec)
            mapped = read_source_map(spec, (list(names[0]), list(names[1])))
        except Exception:
            logger.warning("quint: @source annotations of a model could not be read", exc_info=True)
            continue
        for name, source in mapped.items():
            if name in violated and found.setdefault(name, source) != source:
                ambiguous.add(name)
    return {k: v for k, v in found.items() if k not in ambiguous}


async def _inline_origins(
    p: _QuintPass, specs: Sequence[Path], analysis: AnalysisResult
) -> tuple[dict[str, tuple[str, int]], str]:
    """Validated ``(path, line)`` per violated invariant that may get an inline comment, and the HEAD sha.

    Empty when the host has no inline command, the sha is unknown, or nothing is anchored (everything then goes in the
    general comment). Locations already commented (marker) are dropped. Never raises: the pass result must not depend
    on inline anchoring (K-16)."""
    a = p.args
    try:
        if not a.host_variables.get(HOST_POST_INLINE_COMMENT_CMD):
            return {}, ""
        env = dict(a.env)
        commit = await get_head_sha(a.clone_dir, env)
        violated = _violated_names(analysis)
        if not commit or not violated:
            return {}, ""
        sources = _model_sources(p, specs, violated)
        if not sources:
            return {}, commit
        origins = await resolve_origins(sources, a, env)
        flagged: set[tuple[str, int]] = set()
        if a.flagged_locations is not None:
            try:
                flagged = set(await a.flagged_locations())
            except Exception:
                logger.warning("PR #%d: flagged locations could not be read", a.pr_number, exc_info=True)
        return {n: o for n, o in origins.items() if o not in flagged}, commit
    except Exception:
        logger.warning("PR #%d: quint inline origins could not be prepared", a.pr_number, exc_info=True)
        return {}, ""


async def _steps(p: _QuintPass, temp_dir: Path) -> QuintPassResult:
    a, pilot = p.args, p.pilot

    try:
        triaged = await p.timed(
            "triage",
            lambda: triage(
                p.quint,
                p.backend_for,
                knowledge_dir=a.knowledge_dir,
                changed_files=a.changed_files,
                pr_context=a.pr_context,
                cwd=a.clone_dir,
                path_exists=a.path_exists,
                post_comment=a.post_comment,
                pr_section=a.pr_section,
            ),
        )
    except TriageError as e:
        raise p.failed("triage", str(e)) from e
    if isinstance(triaged, TriageSkip):
        pilot.triage_verdict, pilot.triage_reason = VERDICT_SKIP, triaged.reason
        return QuintPassResult(OUTCOME_NOT_MODELLED, True)
    pilot.triage_verdict, pilot.triage_reason = VERDICT_MODEL, triaged.reason
    if p.stack is not None:  # started only for a modelled PR, once per pass, stopped with the pass (R-6.1)
        p.server = p.stack.enter_context(p.apalache(p.quint, java_available=a.java_available))

    files = triaged.files
    modules, integration = await _spec_and_integrate(p, files, temp_dir)
    analysis = await _analyse(p, modules, integration)
    mutation = await _mutation_check(p, modules, integration, analysis)
    labels = {path: f.path for f, path in modules}
    paths = [path for _, path in modules]
    model = integration or paths[-1]
    if integration is not None:
        labels[integration] = INTEGRATION_LABEL
    assumptions = list(
        dict.fromkeys(
            x for path in [*paths, *([integration] if integration else [])] for x in extract_assumptions(path)
        )
    )
    origins, commit = await _inline_origins(p, [*paths, *([integration] if integration else [])], analysis)
    prompt = render_report_prompt(
        a.knowledge_dir,
        _fill_post_placeholders(a.host_variables, a.pr_number, a.repo_name, commit),
        describe_analysis(files, assumptions, analysis, model, labels, origins) + describe_mutation(mutation, labels),
        a.pr_section,
    )

    def build_prompt() -> Awaitable[str]:
        # run_pr_level_pass awaits the builder's result; the prompt is already rendered.
        done: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        done.set_result(prompt)
        return done

    reported = await p.timed(
        "report",
        lambda: run_pr_level_pass(
            a.pr_number,
            p.backend_for(REPORT_PHASE),
            str(temp_dir),
            is_done=False,
            build_prompt=build_prompt,
            has_comment_fn=a.has_comment,
            label=REPORT_LABEL,
        ),
    )
    if reported is not True:
        raise p.failed("report", _FAIL_REPORT)
    return QuintPassResult(OUTCOME_REPORTED, True)


async def _spec_and_integrate(
    p: _QuintPass, files: Sequence[SelectedFile], temp_dir: Path
) -> tuple[list[tuple[SelectedFile, Path]], Path | None]:
    """Spec per file, then the integration model; returns the modules (file, spec) in generation order and the
    integration model or None (R-3.7), or raises :class:`_Stop`."""
    modules = await _write_module_specs(p, files, temp_dir)
    return modules, await _integrate_modules(p, modules, temp_dir)


async def _write_module_specs(
    p: _QuintPass, files: Sequence[SelectedFile], temp_dir: Path
) -> list[tuple[SelectedFile, Path]]:
    """Spec per file; returns the modules (file, spec) in generation order, or raises :class:`_Stop`."""
    a, pilot = p.args, p.pilot
    if p.remaining() <= 0:
        raise p.unfinished("spec", _FAIL_BUDGET)
    begin = p.clock()
    try:
        specs = await write_specs(
            p.quint,
            p.backend_for,
            knowledge_dir=a.knowledge_dir,
            files=files,
            pr_context=a.pr_context,
            clone_dir=a.clone_dir,
            skills_dir=a.skills_dir,
            temp_dir=temp_dir,
            typecheck=p.typecheck,
            pr_section=a.pr_section,
            # The step timeout applies per file; the pass budget still caps each file.
            file_timeout=lambda: min(p.quint.step_timeout_minutes * 60, p.remaining()),
            analyse_module=p.analyse_module,
        )
    finally:
        pilot.durations["spec"] = p.clock() - begin
    if p.remaining() <= 0 and not any(o.ok for o in specs):
        raise p.unfinished("spec", _FAIL_BUDGET)
    pilot.repairs += [o.repair for o in specs if o.repair is not None]
    good = [o for o in specs if o.ok and o.spec is not None]
    if not good:
        if any(o.repair is not None and not o.repair.passed for o in specs):
            raise await p.exhausted("spec")
        raise p.failed("spec", _FAIL_ALL_SPECS)

    return [(o.file, cast(Path, o.spec)) for o in good]


async def _integrate_modules(
    p: _QuintPass, modules: Sequence[tuple[SelectedFile, Path]], temp_dir: Path
) -> Path | None:
    """The integration model over the spec modules, or None (R-3.7), or raises :class:`_Stop`."""
    a, pilot = p.args, p.pilot
    outcome = await p.timed(
        "integrate",
        lambda: integrate_specs(
            p.backend_for,
            knowledge_dir=a.knowledge_dir,
            specs=[path for _, path in modules],
            pr_context=a.pr_context,
            clone_dir=a.clone_dir,
            skills_dir=a.skills_dir,
            temp_dir=temp_dir,
            typecheck=p.typecheck,
            pr_section=a.pr_section,
        ),
    )
    if outcome.repair is not None:
        pilot.repairs.append(outcome.repair)
    if not outcome.ok:
        if outcome.repair is not None and not outcome.repair.passed:
            raise await p.exhausted("integrate")
        raise p.failed("integrate", outcome.failure or _FAIL_ALL_SPECS)
    model = outcome.model
    if model is not None and not any(p.discover(model)):
        # An integration model with no invariant or observation of its own states no cross-component property (OD-9).
        logger.info("quint: the integration model declares nothing of its own; analysing the modules only")
        model = None
    return model


async def _analyse(
    p: _QuintPass, modules: Sequence[tuple[SelectedFile, Path]], integration: Path | None
) -> AnalysisResult:
    """Analyse each spec module, then the integration model if one exists (R-3.9), under the one step deadline."""
    p.integration = integration
    analysis: AnalysisResult = await p.timed(
        "analyse",
        lambda: asyncio.to_thread(
            quint_analysis.analyse_modules,
            [path for _, path in modules],
            integration,
            p.limited(),
            analyse_fn=p.analyse_fn,
            discover=p.discover,
            repair_init=p.bridge_repair_init(asyncio.get_running_loop()),
            clock=p.clock,
            java_available=p.args.java_available,
            binary=p.binary,
            server=p.server,
        ),
    )
    p.pilot.durations.update({f"analyse:{k}": v for k, v in analysis.durations.items()})
    p.pilot.verify_completed = analysis.verify_completed
    p.analysis = analysis
    if not analysis.typecheck.passed and not analysis.timed_out:
        raise p.failed("analyse", _FAIL_ANALYSIS_TYPECHECK)
    # O-A33-3: only the analyse step defines a partial result; with nothing finished there is nothing to report.
    if analysis.timed_out and not (analysis.invariants or analysis.witnesses):
        raise p.unfinished("analyse", _FAIL_ANALYSIS_NO_RESULT)
    return analysis


async def run_quint_pass(
    quint: QuintConfig,
    backend_for: BackendFor,
    args: PassArgs,
    hooks: QuintHooks | None = None,
) -> QuintPassResult:
    """Run triage, spec, integrate, analyse and report in order, with one pilot log record (FR-11.1).

    Backends come only from ``backend_for(step)``; none falls back to another (FR-9.2). Any failure other than D-15
    ends in a harness comment (see :func:`_end_attempt`): non-final with ``marked=False`` so the pass retries next
    cycle (FR-9.1), or final with ``marked=True`` once ``args.prior_attempts + 1`` reaches ``MAX_ATTEMPTS``. D-15 (a repair loop that ran out of rounds)
    posts :data:`FAILURE_COMMENT` with the marker via ``post_comment`` and ends the pass with ``marked=True``. Each
    step is limited to ``step_timeout_minutes`` and the pass to ``budget_minutes`` (FR-9.3): a backend step is
    cancelled, which kills its process, and the analysis helper kills its own Quint child. Partial results are
    reported only for the analyse step (O-A33-3). ``args.pr_title`` and ``args.base_branch`` (both optional) join the PR number
    and changed files in a "Pull request" section appended to every agent prompt; ``pr_context`` stays a log label
    only. Nothing here writes to the clone; scratch files live in a temp dir.
    """
    hooks = hooks or QuintHooks()
    pr_number = args.pr_number
    args = replace(
        args, pr_section=describe_pr(pr_number, args.pr_title, args.base_branch, args.changed_files, args.repo_name)
    )
    state = _QuintPass(
        quint,
        backend_for,
        args,
        hooks.clock,
        hooks.binary,
        hooks.typecheck_fn,
        hooks.analyse_fn,
        hooks.discover,
    )
    try:
        with (
            quint_analysis.analysis_dir(quint.keep, base=hooks.temp_base) as temp_dir,
            ExitStack() as stack,
        ):
            state.stack, state.apalache, state.repair_init_hook = stack, hooks.apalache, hooks.repair_init
            state.mutation_fn = hooks.mutation_fn
            result = await _steps(state, temp_dir)
    except _Stop as stop:
        result = stop.result
    except Exception:
        logger.exception("PR #%d: quint pass crashed", pr_number)
        result = QuintPassResult(OUTCOME_FAILED, False, f"quint pass failed: {_FAIL_UNEXPECTED}")
    if not result.marked and result.outcome in (OUTCOME_FAILED, OUTCOME_UNFINISHED):
        result = await _end_attempt(state, result)
    if result.failure:
        logger.error("PR #%d: %s", pr_number, result.failure)
    pilot = state.pilot
    quint_analysis.log_pilot(
        outcome=result.outcome,
        triage_verdict=pilot.triage_verdict,
        triage_reason=pilot.triage_reason,
        typecheck_attempts=_attempts(pilot.repairs),
        repair_rounds=sum(r.repair_rounds for r in pilot.repairs) if pilot.repairs else None,
        durations=pilot.durations,
        verify_completed=pilot.verify_completed,
    )
    return result


@dataclass(frozen=True)
class QuintCycle:
    """What the Quint pass needs for one runner cycle; built only when Quint is enabled and available."""

    availability: QuintAvailability
    backend_for: BackendFor
    variables: Mapping[str, str]


async def prepare_quint_cycle(
    config: Any,
    host: Any,
    repo: Any,
    load_inputs: Callable[[], Awaitable[tuple[Mapping[str, str], Mapping[str, str]]]],
) -> QuintCycle | None:
    """Build the cycle shared by the PR runners, or None (skip logged once, FR-2.1) when Quint is disabled or unavailable.

    ``load_inputs`` returns ``(credentials, prompt_variables)``; it runs only after the availability check, so a
    disabled or unavailable Quint reads no credential. Errors from it propagate: each runner decides how to treat them.
    """
    if not config.quint.enabled:
        return None
    availability = await asyncio.to_thread(check_quint_availability, config.quint)
    if not availability.active:
        log_skipped_unavailable(availability.reason or "quint unavailable")
        return None
    credentials, variables = await load_inputs()
    identity_check = repo_identity_check(config, host, repo)

    def backend_for(phase: str) -> Backend:
        # Only triage runs inside the repository clone. The spec, integrate, repair and report phases run in a
        # scratch temp dir that is not a git repo, so the identity check would always fail there.
        check = identity_check if phase == TRIAGE_PHASE else None
        # Each quint phase may run as long as step_timeout_minutes, so the backend call limit follows it instead of the
        # shorter global backend_timeout_seconds.
        return build_backend(
            config,
            phase,
            {**config.harness.env, **credentials},
            identity_check=check,
            timeout=int(config.quint.step_timeout_minutes * 60),
        )

    return QuintCycle(availability, backend_for, variables)


async def run_for_pr(
    config: Any,
    cycle: QuintCycle,
    ctx: PrContext,
    number: int,
    wdir: str,
    env: dict,
    current_user: str,
    title: str,
    *,
    prior_attempts: Callable[[], Awaitable[int | None]] | None = None,
    reraise: tuple[type[BaseException], ...] = (),
) -> QuintPassResult | None:
    """The single entry point for the PR runners: run the pass for one PR inside the shared error boundary.

    ``prior_attempts`` supplies the count of earlier incomplete attempts (each runner tracks it its own way); None from it
    means it could not be determined, so the pass is skipped this cycle without counting. ``reraise`` types propagate; any other exception is logged and returns None, so the pass retries next cycle and
    never reaches other passes. Each runner keeps only its own done-tracking (state vs. the marker comment)."""
    try:
        prior = 0 if prior_attempts is None else await prior_attempts()
        if prior is None:
            logger.warning("PR #%d: could not count earlier quint attempts; skipping the pass this cycle", number)
            return QuintPassResult(OUTCOME_FAILED, False)
        return await _run_pass_for_pr(
            config.quint, str(config.harness.knowledge_dir), cycle, ctx, number, wdir, env, current_user, title, prior
        )
    except reraise:
        raise
    except Exception:
        logger.exception("PR #%d: quint review error", number)
        return None


async def _run_pass_for_pr(
    quint: QuintConfig,
    knowledge_root: str,
    cycle: QuintCycle,
    ctx: PrContext,
    number: int,
    wdir: str,
    env: dict,
    current_user: str,
    pr_title: str,
    prior_attempts: int = 0,
) -> QuintPassResult:
    """Build the :class:`PassArgs` shared by the PR runners from a gathered PR context and run the pass."""
    host, repo = ctx.host, ctx.repo

    async def post_comment(body: str) -> None:
        await host.discussion.post_comment(repo, number, body)

    return await run_quint_pass(
        quint,
        cycle.backend_for,
        PassArgs(
            knowledge_dir=Path(knowledge_root) / "pr-review",
            pr_number=number,
            changed_files=ctx.files,
            pr_context=f"PR #{number} quint review",
            clone_dir=wdir,
            skills_dir=cast(Path, cycle.availability.skills_dir),
            java_available=cycle.availability.java_available,
            path_exists=git_path_exists(wdir, env),
            post_comment=post_comment,
            has_comment=lambda: check_pr_level_pass_comment_status(
                host, repo, QUINT_REVIEW_MARKER, number, current_user
            ),
            host_variables=cycle.variables,
            pr_title=pr_title,
            base_branch=ctx.base_branch,
            repo_name=ctx.repo.value,
            prior_attempts=prior_attempts,
            env=env,
            flagged_locations=lambda: get_pr_level_flagged_locations(
                host, repo, QUINT_REVIEW_MARKER, number, current_user
            ),
        ),
        QuintHooks(binary=cycle.availability.binary),
    )
