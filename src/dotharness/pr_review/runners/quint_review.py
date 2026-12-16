"""Quint review: triage step and its reply validator, the per-file spec step, and the shared typecheck repair loop.

The triage step decides whether a PR is worth modelling (``model``) or not (``skip``) with one backend call under the
``quint_triage`` phase key, and validates the untrusted reply in Python before any later step uses it. A failed
validation or a failed run raises :class:`TriageError`; whether that is a failed pass is decided by the caller
(FR-9.1). The step never writes to the clone.

The spec step writes one ``.qnt`` per selected file under the ``quint_spec`` phase key, then runs the shared repair
loop once on each. One file failing never stops the others.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import subprocess
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from dotharness.code_host.prompts import render_prompt
from dotharness.pr_review.backend import Backend
from dotharness.pr_review.config import QuintConfig
from dotharness.pr_review.runners.common import QUINT_REVIEW_MARKER, run_cmd
from dotharness.pr_review.runners.quint_analysis import TypecheckResult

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


def render_triage_prompt(knowledge_dir: Path) -> str:
    """The triage prompt from ``knowledge_dir`` (the directory holding the ``review-*.md`` templates)."""
    return render_prompt((knowledge_dir / TRIAGE_TEMPLATE).read_text(encoding="utf-8"), {})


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
        completed = await backend.run(render_triage_prompt(knowledge_dir), cwd, context=pr_context)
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
    knowledge_dir: Path, selected: SelectedFile, *, spec: Path, clone_dir: str, skills_dir: Path
) -> str:
    """The template plus a Task section naming the file, its behaviour, the output path and the skills (FR-4.2)."""
    template = render_prompt((knowledge_dir / SPEC_TEMPLATE).read_text(encoding="utf-8"), {})
    skills = "\n".join(f"- {(skills_dir / name).resolve()}" for name in SKILL_NAMES)
    changed = "changed by the PR" if selected.changed else "not changed by the PR (context)"
    return (
        f"{template.rstrip()}\n\n## Task\n\n"
        f"- File to model: `{selected.path}` ({changed})\n"
        f"- Why it is part of the model: {selected.why}\n"
        f"- Behaviour to capture: {selected.behaviour}\n"
        f"- Repository checkout (read-only): {clone_dir}\n"
        f"- Write the spec to exactly this path: {spec}\n"
        f"- Skills, by absolute path:\n{skills}\n"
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
) -> SpecOutcome:
    prompt = render_spec_prompt(knowledge_dir, selected, spec=spec, clone_dir=clone_dir, skills_dir=skills_dir)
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
    knowledge_dir: Path, specs: Sequence[Path], *, model: Path, clone_dir: str, skills_dir: Path
) -> str:
    """The template plus a Task section naming the input specs, the output path and the skills (FR-5.1)."""
    template = render_prompt((knowledge_dir / CONSOLIDATE_TEMPLATE).read_text(encoding="utf-8"), {})
    skills = "\n".join(f"- {(skills_dir / name).resolve()}" for name in SKILL_NAMES)
    inputs = "\n".join(f"- {spec}" for spec in specs)
    return (
        f"{template.rstrip()}\n\n## Task\n\n"
        f"- Input specs, one per changed file (read-only):\n{inputs}\n"
        f"- Repository checkout (read-only): {clone_dir}\n"
        f"- Write the merged model to exactly this path: {model}\n"
        f"- Skills, by absolute path:\n{skills}\n"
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
    prompt = render_consolidate_prompt(knowledge_dir, specs, model=model, clone_dir=clone_dir, skills_dir=skills_dir)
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
