"""Quint review: triage step and its reply validator, the per-file spec step, the shared typecheck repair loop, and
the pass orchestration (report step, failure semantics, timeouts, pilot logging).

The triage step decides whether a PR is worth modelling (``model``) or not (``skip``) with one backend call under the
``quint_triage`` phase key, and validates the untrusted reply in Python before any later step uses it. A failed
validation or a failed run raises :class:`TriageError`; whether that is a failed pass is decided by the caller
(FR-9.1). The step never writes to the clone.

The spec step writes one ``.qnt`` per selected file under the ``quint_spec`` phase key, then runs the shared repair
loop once on each. One file failing never stops the others.

``run_quint_pass`` runs triage, spec, consolidate, analyse and report in order (FR-9.1 to FR-9.3). Only a D-15
failure (repair rounds exhausted) posts the harness failure comment and marks the PR; every other failure leaves it
unmarked so the next cycle retries.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import subprocess
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from dotharness.code_host.prompts import render_prompt
from dotharness.pr_review.backend import Backend
from dotharness.pr_review.config import QuintConfig
from dotharness.pr_review.runners import quint_analysis
from dotharness.pr_review.runners.common import QUINT_REVIEW_MARKER, run_cmd, run_pr_level_pass
from dotharness.pr_review.runners.quint_analysis import AnalysisResult, TypecheckResult

logger = logging.getLogger(__name__)

TRIAGE_PHASE = "quint_triage"
TRIAGE_TEMPLATE = "review-quint-triage.md"
VERDICT_MODEL = "model"
VERDICT_SKIP = "skip"
SKIP_PREFIX = "not modelled: "

_TIMEOUT_GIT = 60

_ERR_TRIAGE_REPLY_IS_NOT_A_JSON_OBJ = "triage reply is not a JSON object"
_ERR_TRIAGE_VERDICT_IS_NOT_MODEL_OR = "triage verdict is not 'model' or 'skip'"
_ERR_TRIAGE_REPLY_HAS_NO_REASON = "triage reply has no reason"
_ERR_TRIAGE_MODEL_REPLY_SELECTS_NO_ = "triage 'model' reply selects no files"
_ERR_TRIAGE_FILE_ENTRY_IS_NOT_AN_OB = "triage file entry is not an object"
_ERR_TRIAGE_FILE_ENTRY_HAS_NO_PATH = "triage file entry has no path"
_ERR_TRIAGE_FILE_ENTRY_LACKS_CHANGE = "triage file entry lacks changed, why or behaviour"
_ERR_TRIAGE_SELECTED_A_PATH_THAT_DO = "triage selected a path that does not exist at the PR head"
_ERR_TRIAGE_CHANGED_DISAGREES_WITH_ = "triage 'changed' disagrees with the PR diff"
_ERR_TRIAGE_CALL_TIMED_OUT = "triage call timed out"
_ERR_CALL_FAILED = "triage call failed"

BackendFor = Callable[[str], Backend]
PathExists = Callable[[str], Awaitable[bool]]
PostComment = Callable[[str], Awaitable[None]]


class TriageError(Exception):
    """The triage run failed or its reply failed validation. Carries a short reason, never backend output."""


@dataclass(frozen=True)
class SelectedFile:
    path: str
    changed: bool
    why: str
    behaviour: str


@dataclass(frozen=True)
class TriageSkip:
    """The PR is not modelled. ``eligible`` is False when no call was made (glob gate), True for an agent skip."""

    reason: str
    eligible: bool = True


@dataclass(frozen=True)
class TriageModel:
    reason: str
    files: tuple[SelectedFile, ...]


TriageResult = TriageSkip | TriageModel


def skip_comment_body(reason: str) -> str:
    """The single comment a ``skip`` posts (FR-3.6), carrying the shared marker."""
    return f"{SKIP_PREFIX}{reason}\n\n{QUINT_REVIEW_MARKER}"


def _glob_to_regex(glob: str) -> re.Pattern[str]:
    """Translate a path glob: ``*`` and ``?`` stay inside a path segment, ``**`` crosses segments."""
    out: list[str] = []
    i = 0
    while i < len(glob):
        if glob.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif glob.startswith("**", i):
            out.append(".*")
            i += 2
        elif glob[i] == "*":
            out.append("[^/]*")
            i += 1
        elif glob[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(glob[i]))
            i += 1
    return re.compile("".join(out))


def is_eligible(changed_files: Sequence[str], paths: Sequence[str]) -> bool:
    """FR-3.1: empty ``paths`` makes every PR eligible, otherwise a changed file must match a glob."""
    if not paths:
        return True
    patterns = [_glob_to_regex(p) for p in paths]
    return any(pat.fullmatch(f) for f in changed_files for pat in patterns)


def parse_reply(text: str) -> Mapping[str, Any]:
    """The first JSON object in ``text`` (a fenced block is tolerated). Raises TriageError when there is none."""
    decoder = json.JSONDecoder()
    for match in re.finditer(r"\{", text):
        try:
            value, _ = decoder.raw_decode(text, match.start())
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    raise TriageError(_ERR_TRIAGE_REPLY_IS_NOT_A_JSON_OBJ)


def _nonempty_str(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


async def validate_reply(
    reply: Mapping[str, Any], changed_files: Sequence[str], path_exists: PathExists, *, max_files: int
) -> TriageResult:
    """FR-3.5 over the parsed reply. Raises TriageError on the first failed rule.

    Q-1: a ``model`` reply with no files is invalid. Q-2: a reply without a non-empty ``reason`` is invalid (the skip
    comment needs it). Q-4: every entry is validated, then the first ``max_files`` are kept.
    """
    verdict = reply.get("verdict")
    if verdict not in (VERDICT_MODEL, VERDICT_SKIP):
        raise TriageError(_ERR_TRIAGE_VERDICT_IS_NOT_MODEL_OR)
    reason = reply.get("reason")
    if not _nonempty_str(reason):
        raise TriageError(_ERR_TRIAGE_REPLY_HAS_NO_REASON)
    reason = " ".join(str(reason).split())
    if verdict == VERDICT_SKIP:
        return TriageSkip(reason)
    entries = reply.get("files")
    if not isinstance(entries, list) or not entries:
        raise TriageError(_ERR_TRIAGE_MODEL_REPLY_SELECTS_NO_)
    changed_set = set(changed_files)
    selected: list[SelectedFile] = []
    for entry in entries:
        selected.append(await _validate_entry(entry, changed_set, path_exists))
    return TriageModel(reason, tuple(selected[: max(max_files, 0)]))


async def _validate_entry(entry: object, changed_set: set[str], path_exists: PathExists) -> SelectedFile:
    if not isinstance(entry, dict):
        raise TriageError(_ERR_TRIAGE_FILE_ENTRY_IS_NOT_AN_OB)
    path = entry.get("path")
    changed = entry.get("changed")
    why = entry.get("why")
    behaviour = entry.get("behaviour")
    if not isinstance(path, str) or not path.strip():
        raise TriageError(_ERR_TRIAGE_FILE_ENTRY_HAS_NO_PATH)
    if (
        not isinstance(changed, bool)
        or not isinstance(why, str)
        or not isinstance(behaviour, str)
        or not why.strip()
        or not behaviour.strip()
    ):
        raise TriageError(_ERR_TRIAGE_FILE_ENTRY_LACKS_CHANGE)
    if not await path_exists(path):
        raise TriageError(_ERR_TRIAGE_SELECTED_A_PATH_THAT_DO)
    if changed != (path in changed_set):
        raise TriageError(_ERR_TRIAGE_CHANGED_DISAGREES_WITH_)
    return SelectedFile(path, changed, why, behaviour)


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


MAX_LISTED_FILES = 500


def describe_pr(pr_number: int, pr_title: str, base_branch: str, changed_files: Sequence[str]) -> str:
    """The "Pull request" section appended to every Quint agent prompt: number, title, base branch and the changed
    files (capped at :data:`MAX_LISTED_FILES`). The diff itself is not inlined; the agent reads it from the checkout."""
    listed = [f"- {f}" for f in changed_files[:MAX_LISTED_FILES]] or ["- (none)"]
    if len(changed_files) > MAX_LISTED_FILES:
        listed.append(f"- ... and {len(changed_files) - MAX_LISTED_FILES} more")
    lines = ["## Pull request", "", f"- Number: #{pr_number}"]
    if pr_title:
        lines.append(f"- Title: {pr_title}")
    if base_branch:
        lines.append(f"- Base branch: {base_branch} (the diff is `git diff {base_branch}...HEAD` in the checkout)")
    return "\n".join([*lines, "- Changed files:", *listed, ""])


def _with_pr(prompt: str, pr_section: str) -> str:
    return f"{prompt.rstrip()}\n\n{pr_section}" if pr_section else prompt


def render_triage_prompt(knowledge_dir: Path, pr_section: str = "") -> str:
    """The triage prompt from ``knowledge_dir`` (the directory holding the ``review-*.md`` templates)."""
    return _with_pr(render_prompt((knowledge_dir / TRIAGE_TEMPLATE).read_text(encoding="utf-8"), {}), pr_section)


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


# --- typecheck repair loop (shared by the spec and consolidate steps, G-1) ---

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
SPEC_TEMPLATE = "review-quint-spec.md"
SKILL_NAMES = ("quint-modeling", "quint-lang", "quint-verification")

_ERR_SPEC_CALL_TIMED_OUT = "spec call timed out"
_ERR_SPEC_CALL_FAILED = "spec call failed"
_ERR_SPEC_NOT_WRITTEN = "spec call wrote no spec file"
_ERR_REPAIR_FAILED = "spec did not typecheck after repair"

RepairLoop = Callable[..., Awaitable[RepairResult]]


@dataclass(frozen=True)
class SpecOutcome:
    """Result for one selected file. ``spec`` is the written ``.qnt`` or None when the call itself failed.

    ``failure`` is a fixed short reason (never backend output or Quint text) when the file produced no typechecking
    spec; ``repair`` is the repair-loop result when it ran.
    """

    file: SelectedFile
    spec: Path | None
    repair: RepairResult | None
    failure: str | None

    @property
    def ok(self) -> bool:
        return self.failure is None


def spec_path_for(temp_dir: Path, index: int, source_path: str) -> Path:
    """The ``.qnt`` path for a selected file: always directly inside ``temp_dir`` whatever the source path says."""
    stem = re.sub(r"[^A-Za-z0-9]+", "_", source_path).strip("_") or "file"
    return temp_dir / f"{index:02d}_{stem}.qnt"


def render_spec_prompt(
    knowledge_dir: Path, selected: SelectedFile, *, spec: Path, clone_dir: str, skills_dir: Path, pr_section: str = ""
) -> str:
    """The template plus a Task section naming the file, its behaviour, the output path and the skills (FR-4.2)."""
    template = render_prompt((knowledge_dir / SPEC_TEMPLATE).read_text(encoding="utf-8"), {})
    skills = "\n".join(f"- {(skills_dir / name).resolve()}" for name in SKILL_NAMES)
    changed = "changed by the PR" if selected.changed else "not changed by the PR (context)"
    return _with_pr(
        f"{template.rstrip()}\n\n## Task\n\n"
        f"- File to model: `{selected.path}` ({changed})\n"
        f"- Why it is part of the model: {selected.why}\n"
        f"- Behaviour to capture: {selected.behaviour}\n"
        f"- Repository checkout (read-only): {clone_dir}\n"
        f"- Write the spec to exactly this path: {spec}\n"
        f"- Skills, by absolute path:\n{skills}\n",
        pr_section,
    )


def build_spec_repair_prompt(spec: Path, error_text: str) -> str:
    """The repair prompt for the spec step; the Quint error text goes only to the agent (FR-5)."""
    return (
        f"The Quint spec at {spec} does not typecheck. Fix it in place, editing only that file, and change nothing "
        f"else. Do not ask questions. Keep every `// ASSUMPTION:` comment. The typechecker reported:\n\n{error_text}\n"
    )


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
) -> SpecOutcome:
    prompt = render_spec_prompt(
        knowledge_dir, selected, spec=spec, clone_dir=clone_dir, skills_dir=skills_dir, pr_section=pr_section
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
) -> list[SpecOutcome]:
    """Write one spec per selected file, up to ``quint.max_files``, then repair-loop each once (FR-4.1, FR-4.3).

    The backend comes only from ``backend_for("quint_spec")``. It runs with ``temp_dir`` as its working directory and
    is told the one path it may write; the clone is only named as a read-only source (NG4, O-5). A failed or timed-out
    call, a missing spec, or a failed repair is recorded on that file's outcome and the remaining files still run
    (Q-1): the caller decides what the failures mean for the pass.
    """
    selected = list(files)[: max(quint.max_files, 0)]
    backend = backend_for(SPEC_PHASE)
    outcomes: list[SpecOutcome] = []
    for index, item in enumerate(selected, start=1):
        outcomes.append(
            await _spec_one(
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
            )
        )
    return outcomes


# --- consolidate step (FR-5.1, FR-5.2) ---

CONSOLIDATE_PHASE = "quint_consolidate"
CONSOLIDATE_TEMPLATE = "review-quint-consolidate.md"
CONSOLIDATED_NAME = "consolidated.qnt"

_ERR_CONSOLIDATE_NO_INPUT = "no specs to consolidate"
_ERR_CONSOLIDATE_CALL_TIMED_OUT = "consolidate call timed out"
_ERR_CONSOLIDATE_CALL_FAILED = "consolidate call failed"
_ERR_CONSOLIDATE_NOT_WRITTEN = "consolidate call wrote no model file"
_ERR_CONSOLIDATE_REPAIR_FAILED = "consolidated model did not typecheck after repair"
_ERR_CONSOLIDATE_LOST_NAMES = "consolidated model lost an invariant or witness"


@dataclass(frozen=True)
class ConsolidateOutcome:
    """Result of the consolidate step. ``model`` is the written ``.qnt`` or None when the call itself failed.

    ``failure`` is a fixed short reason (never backend output or Quint text); the step posts nothing (FR-7.4 is the
    report child's). ``repair`` is the repair-loop result when it ran.
    """

    model: Path | None
    repair: RepairResult | None
    failure: str | None

    @property
    def ok(self) -> bool:
        return self.failure is None


def consolidated_path(temp_dir: Path) -> Path:
    """The fixed consolidated model path, directly inside ``temp_dir`` (OD-2)."""
    return temp_dir / CONSOLIDATED_NAME


def missing_names(model: Path, names: Sequence[str]) -> list[str]:
    """The ``names`` that do not appear as a whole word in ``model`` (the FR-5.2 check)."""
    text = model.read_text(encoding="utf-8", errors="replace")
    return [n for n in names if not re.search(rf"(?<![A-Za-z0-9_]){re.escape(n)}(?![A-Za-z0-9_])", text)]


def render_consolidate_prompt(
    knowledge_dir: Path,
    specs: Sequence[Path],
    *,
    model: Path,
    clone_dir: str,
    skills_dir: Path,
    pr_section: str = "",
) -> str:
    """The template plus a Task section naming the input specs, the output path and the skills (FR-5.1)."""
    template = render_prompt((knowledge_dir / CONSOLIDATE_TEMPLATE).read_text(encoding="utf-8"), {})
    skills = "\n".join(f"- {(skills_dir / name).resolve()}" for name in SKILL_NAMES)
    inputs = "\n".join(f"- {spec}" for spec in specs)
    return _with_pr(
        f"{template.rstrip()}\n\n## Task\n\n"
        f"- Input specs, one per changed file (read-only):\n{inputs}\n"
        f"- Repository checkout (read-only): {clone_dir}\n"
        f"- Write the merged model to exactly this path: {model}\n"
        f"- Skills, by absolute path:\n{skills}\n",
        pr_section,
    )


def build_consolidate_repair_prompt(model: Path, error_text: str) -> str:
    """The repair prompt for the consolidate step; the Quint error text goes only to the agent (FR-5)."""
    return (
        f"The merged Quint model at {model} does not typecheck. Fix it in place, editing only that file, and change "
        f"nothing else. Do not ask questions. Keep every `// ASSUMPTION:` comment and every invariant and witness "
        f"name. The typechecker reported:\n\n{error_text}\n"
    )


async def consolidate_specs(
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
) -> ConsolidateOutcome:
    """Merge the per-file ``specs`` into one typechecking model in ``temp_dir`` with one backend call (FR-5.1).

    The backend comes only from ``backend_for("quint_consolidate")`` and runs with ``temp_dir`` as its working
    directory, told the one path it may write; the clone is only named as a read-only source (NG4, O-5). Then the
    shared repair loop runs once. Any failure (no input, call failed or timed out, no file written, repair failed or
    errored, or a name in ``required_names`` missing from the model, FR-5.2) is returned as a fixed-reason outcome;
    nothing is posted.
    """
    if not specs:
        return ConsolidateOutcome(None, None, _ERR_CONSOLIDATE_NO_INPUT)
    model = consolidated_path(temp_dir)
    backend = backend_for(CONSOLIDATE_PHASE)
    prompt = render_consolidate_prompt(
        knowledge_dir, specs, model=model, clone_dir=clone_dir, skills_dir=skills_dir, pr_section=pr_section
    )
    try:
        completed = await backend.run(prompt, str(temp_dir), context=pr_context)
    except subprocess.TimeoutExpired:
        return ConsolidateOutcome(None, None, _ERR_CONSOLIDATE_CALL_TIMED_OUT)
    if completed.returncode != 0:
        return ConsolidateOutcome(None, None, _ERR_CONSOLIDATE_CALL_FAILED)
    if not model.is_file():
        return ConsolidateOutcome(None, None, _ERR_CONSOLIDATE_NOT_WRITTEN)

    async def run_agent(repair_prompt: str) -> subprocess.CompletedProcess[bytes]:
        return await backend.run(repair_prompt, str(temp_dir), context=pr_context)

    try:
        repair = await repair_loop(
            model,
            typecheck=typecheck,
            build_repair_prompt=lambda error_text: build_consolidate_repair_prompt(model, error_text),
            run_agent=run_agent,
        )
    except RepairError as e:
        return ConsolidateOutcome(model, None, str(e))
    if not repair.passed:
        return ConsolidateOutcome(model, repair, _ERR_CONSOLIDATE_REPAIR_FAILED)
    if missing_names(model, required_names):
        return ConsolidateOutcome(model, repair, _ERR_CONSOLIDATE_LOST_NAMES)
    return ConsolidateOutcome(model, repair, None)


# --- report step, failure semantics, timeouts and pilot logging (FR-7.1, FR-7.2, FR-7.4, FR-9.1 to FR-9.3, FR-11.1) ---

REPORT_PHASE = "quint_report"
REPORT_TEMPLATE = "review-quint-report.md"
REPORT_LABEL = "Quint review"
MAX_TRACE_CHARS = 4000

OUTCOME_REPORTED = "reported"
OUTCOME_NOT_MODELLED = "not modelled"
OUTCOME_FAILED = "failed"
OUTCOME_SKIPPED_UNAVAILABLE = "skipped-unavailable"
OUTCOME_UNFINISHED = "unfinished"

# O-A33-1: the D-15 failure comment is a fixed constant. It names no step, backend or Quint text (FR-7.4, NG8).
FAILURE_COMMENT = (
    "Quint review did not complete: the throwaway model of this change still failed its checks after the repair "
    "attempts, so no result is reported for this pull request."
)
_FAIL_UNEXPECTED = "unexpected error"
_FAIL_ALL_SPECS = "no spec could be written"
_FAIL_ANALYSIS_TYPECHECK = "consolidated model failed its final typecheck"
_FAIL_REPORT = "report call failed or its comment was not confirmed"
_FAIL_TIMEOUT = "step exceeded its time limit"
_FAIL_BUDGET = "pass exceeded its time budget"
_FAIL_ANALYSIS_NO_RESULT = "analysis timed out before any result"

_INVARIANT_RE = re.compile(r"^\s*(?:pure\s+)?val\s+(inv\w*)", re.IGNORECASE | re.MULTILINE)
_WITNESS_RE = re.compile(r"^\s*(?:pure\s+)?val\s+(observed\w*|wit\w*)", re.IGNORECASE | re.MULTILINE)


def failure_comment_body() -> str:
    """The harness-posted D-15 failure comment: fixed text plus the shared marker, no Quint text."""
    return f"{FAILURE_COMMENT}\n\n{QUINT_REVIEW_MARKER}"


@dataclass(frozen=True)
class QuintPassResult:
    """What the pass did. ``marked`` is True when the PR is done and must not be retried (a result, skip or D-15
    failure comment carries the marker). ``failure`` is a fixed reason naming step, backend and cause (FR-9.2); it
    goes to logs only, never to the PR."""

    outcome: str
    marked: bool
    failure: str | None = None


def discover_names(model: Path) -> tuple[list[str], list[str]]:
    """Invariant and witness names declared in ``model``: ``val inv*`` and ``val observed*``/``val wit*``."""
    text = model.read_text(encoding="utf-8", errors="replace")
    return list(dict.fromkeys(_INVARIANT_RE.findall(text))), list(dict.fromkeys(_WITNESS_RE.findall(text)))


def extract_assumptions(model: Path) -> list[str]:
    """The ``// ASSUMPTION:`` lines of ``model``, in file order, without the comment marker."""
    lines = model.read_text(encoding="utf-8", errors="replace").splitlines()
    return [ln.strip()[2:].strip() for ln in lines if ln.strip().startswith("// ASSUMPTION:")]


def _trim(text: str | None) -> str:
    text = text or ""
    return text if len(text) <= MAX_TRACE_CHARS else text[:MAX_TRACE_CHARS] + "\n[trace truncated]"


def describe_analysis(
    files: Sequence[SelectedFile], assumptions: Sequence[str], result: AnalysisResult, model: Path
) -> str:
    """The analysis section of the report prompt. Traces appear only for violations found in this pass (D-4)."""
    out = ["## Analysis result", "", "Modelled files:"]
    out += [f"- {f.path}: {f.behaviour}" for f in files] or ["- (none)"]
    out += ["", "Assumptions recorded in the model:"]
    out += [f"- {a}" for a in assumptions] or ["- (none recorded)"]
    out += ["", "Invariants (checked by random simulation):"]
    for inv in result.invariants:
        if inv.violated:
            out.append(f"- {inv.name}: VIOLATED. Checker trace from this run:\n{_trim(inv.trace)}")
        elif inv.error:
            out.append(f"- {inv.name}: could not be checked")
        else:
            out.append(f"- {inv.name}: no violation found in the sampled runs")
    if not result.invariants:
        out.append("- (none checked)")
    out += ["", "Witnesses (is the scenario reachable?):"]
    for wit in result.witnesses:
        state = "could not be checked" if wit.error else ("reached" if wit.reached else "NOT reached")
        out.append(f"- {wit.observation}: {state}")
    if not result.witnesses:
        out.append("- (none checked)")
    verify = result.verify or "not run"
    out += ["", f"Exhaustive check (verify): {verify}"]
    if result.verify == quint_analysis.VERIFY_VIOLATION:
        out.append(f"Checker trace from this run:\n{_trim(result.verify_trace)}")
    if result.timed_out:
        out.append("The analysis hit its time limit: the results above are partial. Say so in the comment.")
    out += ["", f"The model file (read-only, for your reference): {model}", ""]
    return "\n".join(out)


def render_report_prompt(
    knowledge_dir: Path, host_variables: Mapping[str, str], analysis_text: str, pr_section: str = ""
) -> str:
    """The report template rendered with the host's variables, then the PR section (when given), then the analysis."""
    template = render_prompt((knowledge_dir / REPORT_TEMPLATE).read_text(encoding="utf-8"), host_variables)
    return _with_pr(template, pr_section) + ("\n" if pr_section else "\n\n") + analysis_text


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

    def backend_for(self, phase: str) -> Backend:
        self.backends[phase] = self._backend_for(phase)
        return self.backends[phase]

    def remaining(self) -> float:
        return self.quint.budget_minutes * 60 - (self.clock() - self.started)

    def limited(self) -> QuintConfig:
        """Config whose step timeout is capped by what is left of the pass budget (so Quint children get killed)."""
        step = min(self.quint.step_timeout_minutes, self.remaining() / 60)
        return replace(self.quint, step_timeout_minutes=max(step, 0.0))

    def typecheck(self, path: Path) -> TypecheckResult:
        return self.typecheck_fn(path, self.limited(), binary=self.binary)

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
    pr_section: str = ""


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

    files = triaged.files
    model = await _spec_and_consolidate(p, files, temp_dir)
    analysis = await _analyse(p, model)
    prompt = render_report_prompt(
        a.knowledge_dir,
        a.host_variables,
        describe_analysis(files, extract_assumptions(model), analysis, model),
        a.pr_section,
    )

    async def build_prompt() -> str:
        return prompt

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


async def _spec_and_consolidate(p: _QuintPass, files: Sequence[SelectedFile], temp_dir: Path) -> Path:
    """Spec per file, then consolidate; returns the consolidated model or raises :class:`_Stop`."""
    a, pilot = p.args, p.pilot
    specs = await p.timed(
        "spec",
        lambda: write_specs(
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
        ),
    )
    pilot.repairs += [o.repair for o in specs if o.repair is not None]
    good = [o for o in specs if o.ok]
    if not good:
        if any(o.repair is not None and not o.repair.passed for o in specs):
            raise await p.exhausted("spec")
        raise p.failed("spec", _FAIL_ALL_SPECS)

    paths = [o.spec for o in good]
    required = list(dict.fromkeys(n for path in paths for names in p.discover(path) for n in names))
    outcome = await p.timed(
        "consolidate",
        lambda: consolidate_specs(
            p.backend_for,
            knowledge_dir=a.knowledge_dir,
            specs=paths,
            pr_context=a.pr_context,
            clone_dir=a.clone_dir,
            skills_dir=a.skills_dir,
            temp_dir=temp_dir,
            typecheck=p.typecheck,
            required_names=required,
            pr_section=a.pr_section,
        ),
    )
    if outcome.repair is not None:
        pilot.repairs.append(outcome.repair)
    if not outcome.ok or outcome.model is None:
        if outcome.repair is not None and not outcome.repair.passed:
            raise await p.exhausted("consolidate")
        raise p.failed("consolidate", outcome.failure or _FAIL_ALL_SPECS)
    return outcome.model


async def _analyse(p: _QuintPass, model: Path) -> AnalysisResult:
    invariants, witnesses = p.discover(model)
    analysis: AnalysisResult = await p.timed(
        "analyse",
        lambda: asyncio.to_thread(
            p.analyse_fn,
            model,
            p.limited(),
            invariants=invariants,
            witnesses=witnesses,
            java_available=p.args.java_available,
            binary=p.binary,
        ),
    )
    p.pilot.durations.update({f"analyse:{k}": v for k, v in analysis.durations.items()})
    p.pilot.verify_completed = analysis.verify_completed
    if not analysis.typecheck.passed and not analysis.timed_out:
        raise p.failed("analyse", _FAIL_ANALYSIS_TYPECHECK)
    # O-A33-3: only the analyse step defines a partial result; with nothing finished there is nothing to report.
    if analysis.timed_out and not (analysis.invariants or analysis.witnesses):
        raise p.unfinished("analyse", _FAIL_ANALYSIS_NO_RESULT)
    return analysis


async def run_quint_pass(
    quint: QuintConfig,
    backend_for: BackendFor,
    *,
    knowledge_dir: Path,
    pr_number: int,
    changed_files: Sequence[str],
    pr_context: str,
    clone_dir: str,
    skills_dir: Path,
    java_available: bool,
    path_exists: PathExists,
    post_comment: PostComment,
    has_comment: Callable[[], Awaitable[bool | None]],
    host_variables: Mapping[str, str],
    pr_title: str = "",
    base_branch: str = "",
    binary: str | None = None,
    typecheck_fn: Callable[..., TypecheckResult] = quint_analysis.typecheck,
    analyse_fn: Callable[..., AnalysisResult] = quint_analysis.analyse,
    discover: Callable[[Path], tuple[list[str], list[str]]] = discover_names,
    clock: Callable[[], float] = time.monotonic,
    temp_base: Path | None = None,
) -> QuintPassResult:
    """Run triage, spec, consolidate, analyse and report in order, with one pilot log record (FR-11.1).

    Backends come only from ``backend_for(step)``; none falls back to another (FR-9.2). Any failure other than D-15
    returns ``marked=False`` so the pass retries next cycle (FR-9.1). D-15 (a repair loop that ran out of rounds)
    posts :data:`FAILURE_COMMENT` with the marker via ``post_comment`` and ends the pass with ``marked=True``. Each
    step is limited to ``step_timeout_minutes`` and the pass to ``budget_minutes`` (FR-9.3): a backend step is
    cancelled, which kills its process, and the analysis helper kills its own Quint child. Partial results are
    reported only for the analyse step (O-A33-3). ``pr_title`` and ``base_branch`` (both optional) join the PR number
    and changed files in a "Pull request" section appended to every agent prompt; ``pr_context`` stays a log label
    only. Nothing here writes to the clone; scratch files live in a temp dir.
    """
    args = PassArgs(
        knowledge_dir,
        pr_number,
        changed_files,
        pr_context,
        clone_dir,
        skills_dir,
        java_available,
        path_exists,
        post_comment,
        has_comment,
        host_variables,
        describe_pr(pr_number, pr_title, base_branch, changed_files),
    )
    state = _QuintPass(quint, backend_for, args, clock, binary, typecheck_fn, analyse_fn, discover)
    try:
        with quint_analysis.analysis_dir(quint.keep, base=temp_base) as temp_dir:
            result = await _steps(state, temp_dir)
    except _Stop as stop:
        result = stop.result
    except Exception:
        logger.exception("PR #%d: quint pass crashed", pr_number)
        result = QuintPassResult(OUTCOME_FAILED, False, f"quint pass failed: {_FAIL_UNEXPECTED}")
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
