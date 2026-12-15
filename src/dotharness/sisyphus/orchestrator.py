"""Orchestrator: run one work item through intake, plan, build, then push and open the PR.

Everything that touches the outside world is injected: the agent runner (prompt in, nothing out),
the subprocess runner (argv and cwd in, :class:`CommandResult` out; used for ``git``, the gate
commands and the ``harness`` CLI) and the pull-request client (:class:`PullRequestClient`). The
module imports neither the harness nor the spec-prism-flow package. Stages run strictly one after another and
each writes progress through the run record before and after it runs. A checkpoint (C1..C8) stops
the run: it is recorded on the run record, rendered in the digest and returned in
:class:`RunResult`; no later stage runs.
"""

# ruff: noqa: TRY003
from __future__ import annotations

import json
import logging
import shlex
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import nullcontext, suppress
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any, NoReturn, Protocol, runtime_checkable

from dotharness.backends.phases import format_phase
from dotharness.code_host.errors import CodeHostError
from dotharness.code_host.limits import with_disclaimer
from dotharness.fileio import TOMLDecodeError, atomic_write_json
from dotharness.sisyphus import prbody
from dotharness.sisyphus.build_complete_rules import missing_handoff_clause
from dotharness.sisyphus.cleanup import DELETED, KEPT, PrInfo, cleanup_branch
from dotharness.sisyphus.config import SisyphusConfig
from dotharness.sisyphus.digest import (
    DigestReport,
    DoneEntry,
    NeedsYou,
    StageTiming,
    needs_from_stop,
    write_digest,
)
from dotharness.sisyphus.gate_plan_rules import gate_plan
from dotharness.sisyphus.gate_rules import GateConfigError, GateEntry, GateFailure, gate_entries, gate_evidence
from dotharness.sisyphus.gaterecord import write_gate_record
from dotharness.sisyphus.git_output_rules import count_lines, parse_name_status, parse_numstat_added
from dotharness.sisyphus.hostticket import HostTicketFetcher
from dotharness.sisyphus.intake import AgentRunner, BoundaryViolation, resolve_brief_path, run_intake
from dotharness.sisyphus.lock import clone_lock
from dotharness.sisyphus.orchestrator_rules import (
    BRANCH_PREFIX,  # noqa: F401  # re-exported
    PACKAGE_MARKERS,  # noqa: F401  # re-exported
    _tail,
    branch_name,
    build_orchestration_prompt,
    health_marker_resume_base,
    health_marker_text,
    measured_modified,
    modified_files_text,
    package_dirs,
    plan_dir_name,
    vibe_heal_args,
    vibe_heal_failure_text,
)
from dotharness.sisyphus.paths import knowledge_file
from dotharness.sisyphus.pick import LabelRemover, label_removal_number
from dotharness.sisyphus.plan import leaf_stems, plan_path, read_leaf_scopes
from dotharness.sisyphus.plan import read_spf_config as _read_spf_config
from dotharness.sisyphus.prework_inputs import PreworkInputError, prework_set, vibeheal_configured
from dotharness.sisyphus.prework_scope import (
    PreworkScopeError,
    expand_leaf_scopes,
    read_prework_changes,
    render_leaf_scope_block,
)
from dotharness.sisyphus.rails import (
    DEFAULT_MAX_RETRY_CYCLES,
    Checkpoint,
    LimitTracker,
    RetryBound,
    parse_push_argv,
    push_guard,
)
from dotharness.sisyphus.refactor_handoff import parse_listed_edits, scope_violations
from dotharness.sisyphus.refactor_input_rules import refactor_input_problem
from dotharness.sisyphus.resume import answer_path, consume_answer, is_parked, read_answer
from dotharness.sisyphus.runrecord import STAGE_COMPLETE, RunRecord
from dotharness.sisyphus.settled import is_settled
from dotharness.sisyphus.spf_toml import UnsupportedTomlValueError, dump_toml
from dotharness.sisyphus.stack import StackGroup, classify_paths, group_added_files, is_heavily_modified
from dotharness.sisyphus.stages import (
    BUILD_RETRY_KEY,
    BUILD_STAGE,
    GATE_FAILED_KEY,
    INTAKE_STAGE,
    LEAF_LIMIT_KEY,
    OPEN_PR_STAGE,
    PLAN_STAGE,
    PREWORK_RETRY_KEY,
    PREWORK_STAGE,
    PUSH_STAGE,
    REFACTOR_RETRY_KEY,
    REFACTOR_STAGE,
    STAGE_ORDER,
)
from dotharness.sisyphus.stoprecord import (
    StopRecord,
    build_stop_record,
    clear_stop_record,
    fill_resume_template,
    is_abandoned,
    read_stop_record,
    write_stop_record,
)
from dotharness.sisyphus.subproc import CommandResult, run_command

PROMPT_FILE = "sisyphus/orchestration-prompt.md"
REFACTOR_PROMPT_FILE = "sisyphus/refactor-prompt.md"
CHEAT_SHEET = "spec-prism-flow/lifecycle-cheat-sheet.md"
PLAN_PROMPT_FILE = "spec-prism-flow/plan-generation-prompt.md"
BUILD_PROMPT_FILE = "spec-prism-flow/build-execution-prompt.md"
# Parameters of the shared refactor prompt that differ between the refactor stage and the prework pattern pass.
REFACTOR_PROMPT_MODE = {
    "prompt_title": "Refactor the code that one build wrote, for one stack group",
    "stage_label": "refactor",
    "handoff_prefix": "refactor",
    "share_clause": ", with the share of each file this branch changed (`none` when there are none)",
}
PREWORK_PROMPT_MODE = {
    "prompt_title": "Clean up existing code that a plan will modify, for one stack group",
    "stage_label": "pre-work cleanup",
    "handoff_prefix": "prework",
    "share_clause": " (every file of the group is listed; no share is given)",
}


@dataclass(frozen=True)
class AgentStageSpec:
    """What differs between the stages that share the refactor prompt and its check/gate helpers."""

    stage: str
    retry_key: str
    label: str
    handoff_prefix: str
    prompt_mode: Mapping[str, str]


REFACTOR_SPEC = AgentStageSpec(REFACTOR_STAGE, REFACTOR_RETRY_KEY, "refactor", "refactor", REFACTOR_PROMPT_MODE)
PREWORK_SPEC = AgentStageSpec(PREWORK_STAGE, PREWORK_RETRY_KEY, "prework", "prework", PREWORK_PROMPT_MODE)
HEALTH_SPEC = AgentStageSpec(REFACTOR_STAGE, REFACTOR_RETRY_KEY, "health", "health", {})
HEALTH_LEFTOVER_MESSAGE = "chore: commit leftover vibe_heal edits"
SPF_CONFIG_NAME = ".spec-prism-flow.toml"
STOP_SUFFIX = ".stop.json"
REFACTOR_INPUT_FILE = "refactor-input.json"
# The orchestration prompt holds only this placeholder, glued to the end of a paragraph; the whole value (intro
# included) is empty when prework changed no leaf file, so such a run's prompt stays byte-identical.
PREWORK_SCOPE_PLACEHOLDER = "prework scope block"
PREWORK_SCOPE_INTRO = (
    "\n\n"
    "The prework stage already refactored files named by leaf Scope sections. Each section below lists, for one "
    "leaf, files prework changed that this leaf may also edit. Give each leaf's sub-agent that leaf's section only, "
    "together with its `Scope`; it is not a permission for any other leaf. When you stop a leaf (checkpoint `C5`) "
    "for editing a file outside the declared Scope, test files and its section, the `detail` of the stop report "
    "must say the file is outside both the declared scope and the prework-expanded scope, and name both.\n\n"
)

PREWORK_INPUT_FILE = "prework-input.json"  # same schema as the refactor input; a refactor stage never reads it

BRANCH_CREATED_KEY = "branch-created"
NO_CODE_HOST_NOTE = "no code host configured: pull request skipped"
NO_PR_DONE = "no pull request (no code host)"
PR_NUMBER_KEY = "pr-number"  # additive: the PR number, so the branch cleanup can ask the code host about it by number

_STOP_CHECKPOINTS = {
    PLAN_STAGE: {"C2"},
    PREWORK_STAGE: {"C3", "C4", "C5"},
    BUILD_STAGE: {"C3", "C4", "C5"},
    REFACTOR_STAGE: {"C3", "C4", "C5"},
}


_UNTRACKED_FILES_ALL = "--untracked-files=all"


class OrchestratorError(Exception):
    """Raised for an unusable setup or an unexpected state that is not one of C1..C8."""


SubprocessRunner = Callable[[Sequence[str], Path | None], Awaitable[CommandResult]]


async def default_subprocess_runner(argv: Sequence[str], cwd: Path | None) -> CommandResult:
    """Real :class:`SubprocessRunner` for the CLI: :func:`run_command` without an env."""
    return await run_command(argv, cwd)


@dataclass(frozen=True)
class PullRequest:
    number: int
    url: str = ""


logger = logging.getLogger(__name__)


class PullRequestClient(Protocol):
    """Code-host access for the open-PR stage. Raise :class:`CodeHostError` on unrecoverable failures.

    Policy (ChangeRequests unsupported): ``find_pr`` and ``open_pr`` stop the run at C8; ``pr_state`` (branch cleanup)
    degrades: the branch is kept with a note.
    """

    async def find_pr(self, branch: str) -> PullRequest | None:
        """Return the open PR whose head is ``branch``, or ``None``."""
        ...

    async def open_pr(self, branch: str, base: str, title: str, body: str) -> PullRequest:
        """Open one draft PR from ``branch`` into ``base``; a human marks it ready."""
        ...

    async def pr_state(self, ref: str) -> PrInfo | None:
        """The PR's state and head SHA for a number or a branch (any state), or ``None`` if none."""
        ...


@runtime_checkable
class BodyLimitedPullRequestClient(PullRequestClient, Protocol):
    """A :class:`PullRequestClient` that also declares the largest PR body its host stores unchanged.

    An optional capability, kept out of :class:`PullRequestClient` itself because a Protocol member is structurally
    required and clients such as test fakes do not declare it. The orchestrator detects it with ``isinstance`` (the
    Protocol is runtime-checkable), so the read is visible to the type checker; a client without it gets
    :data:`prbody.MAX_BODY_CHARS`. The member is a read-only property: a pure declaration, no I/O.
    """

    @property
    def max_body_chars(self) -> int: ...


@dataclass(frozen=True)
class OrchestratorOptions:
    """Per-run inputs that are not in ``.sisyphus.toml``.

    ``base_branch`` is the PR base, a required parameter with no default here (the CLI resolves
    ``--base`` > ``[project].base_branch`` > the host default branch > ``main`` and passes the result in). ``default_branch`` is the
    repository default branch when it differs from ``base_branch``; both are never pushed to.
    ``spf_config_path`` defaults to ``<repo_dir>/.spec-prism-flow.toml``: the base each item's own config
    (``<workspace_dir>/plan-<n>/.spec-prism-flow.toml``) is copied from, with ``plan.workspace_dir`` and
    ``plan.phase_dir`` set for the item. ``phase_dir`` overrides the item's ``plan.phase_dir``.
    ``resume_command`` is the exact command stored in the stop record (the CLI supplies it with the config
    path and base); the library default has a placeholder for the config path.
    ``base_source`` names the chain link that produced ``base_branch`` (named in the intake-base stop
    message); the intake clone starts from ``base_branch`` too.
    ``config_dir`` is the directory of ``.sisyphus.toml``; the pre-work stage looks there (after the repo root)
    for vibe_heal configuration. It defaults to the repo directory.
    """

    base_branch: str
    default_branch: str | None = None
    base_source: str | None = None
    spf_config_path: Path | None = None
    phase_dir: Path | None = None
    lock_dir: Path | None = None
    resume_command: str | None = None
    config_dir: Path | None = None


@dataclass(frozen=True)
class RunResult:
    item: str
    checkpoint: Checkpoint | None
    detail: str
    stages_run: tuple[str, ...]
    stages_skipped: tuple[str, ...]
    branch: str
    pr: PullRequest | None
    digest_path: Path | None
    record: RunRecord
    report: DigestReport

    @property
    def completed(self) -> bool:
        return self.checkpoint is None


FALLBACK_BASE = "main"  # last intake candidate when neither the base nor a local branch of that name exists


class _Stop(Exception):
    def __init__(
        self,
        checkpoint: Checkpoint,
        detail: str,
        questions: tuple[str, ...] = (),
        leaf: str | None = None,
    ) -> None:
        super().__init__(detail)
        self.checkpoint = checkpoint
        self.detail = detail
        self.questions = questions
        self.leaf = leaf


# ------------------------------------------------------------------ helpers


def _load_refactor_input(path: Path, *, strict: bool) -> list[Any]:
    """The single reader of the refactor input file; ``strict`` picks the failure policy.

    Strict: ``[]`` if the file is absent; a malformed top level, entry or missing ``REFACTOR_INPUT_KEYS`` key raises
    ``OrchestratorError``. Lenient (PR body): the parsed top-level list unchanged, entries unvalidated, and ``[]`` for
    any unusable file (``OSError``, ``ValueError`` incl. ``UnicodeDecodeError``/``JSONDecodeError``, ``RecursionError``
    from deeply nested JSON, or a non-list top level); never raises.
    """
    if not strict:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            return []
        return data if isinstance(data, list) else []
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise OrchestratorError(f"unreadable refactor input {path}: {exc}") from exc
    problem = refactor_input_problem(data)
    if problem is not None:
        raise OrchestratorError(f"unreadable refactor input {path}: {problem}")
    return data


def _read_refactor_records(path: Path) -> list[Any]:
    """Lenient view of the refactor input file for the PR body; see ``_load_refactor_input``."""
    return _load_refactor_input(path, strict=False)


def dump_spf_config(data: dict[str, Any]) -> str:
    """Serialise a parsed config back to TOML: nested tables, arrays of tables, quoted keys and datetimes."""
    try:
        return dump_toml(data)
    except UnsupportedTomlValueError as exc:
        raise OrchestratorError(str(exc)) from exc


def stop_report_path(record: RunRecord) -> Path:
    return record.path.with_name(record.path.name + STOP_SUFFIX)


def read_spf_config(path: Path) -> dict[str, Any] | None:
    """Read ``.spec-prism-flow.toml`` via the shared loader; ``None`` when the file is absent."""
    try:
        return _read_spf_config(path)
    except (OSError, TOMLDecodeError) as exc:
        raise OrchestratorError(f"cannot read {path}: {exc}") from exc


def read_build_commands(path: Path) -> list[str] | None:
    """``build.commands`` from the file, or ``None`` when the file, the key or any command is absent."""
    data = read_spf_config(path)
    cmds = data.get("build", {}).get("commands") if data else None
    if cmds is None:
        return None
    if not isinstance(cmds, list) or not all(isinstance(c, str) and c.strip() for c in cmds):
        raise OrchestratorError(f"{path}: build.commands must be a list of non-empty strings")
    return list(cmds) or None


def read_gate_entries(path: Path) -> list[GateEntry] | None:
    """``[[build.gate]]`` entries, validated; ``None`` when the file, the table or the key is absent or empty."""
    data = read_spf_config(path)
    build = data.get("build") if data else None
    raw = build.get("gate") if isinstance(build, dict) else None
    try:
        return gate_entries(path, raw)
    except GateConfigError as exc:
        raise OrchestratorError(str(exc)) from exc


# --------------------------------------------------------------- the run


class _Run:
    def __init__(
        self,
        item: str,
        config: SisyphusConfig,
        options: OrchestratorOptions,
        agent_runner: AgentRunner,
        subprocess_runner: SubprocessRunner,
        pr_client: PullRequestClient | None,
        clock: Callable[[], float],
        label_remover: LabelRemover | None = None,
        fetch_ticket: HostTicketFetcher | None = None,
        runner_factory: Callable[[str], AgentRunner] | None = None,
    ) -> None:
        if not config.project.repo_dir:
            raise OrchestratorError("[project].repo_dir is not set")
        if not config.project.workspace_dir:
            raise OrchestratorError("[project].workspace_dir is not set")
        if not options.base_branch:
            raise OrchestratorError("base_branch must be set (config or CLI input)")
        self.item = item
        self.config = config
        self.opt = options
        self.agent = agent_runner
        self.runner_factory = runner_factory
        self._phase_runners: dict[str, AgentRunner] = {}
        self.sh = subprocess_runner
        self.gh = pr_client  # None means the project declares no code host: every pull request step is skipped
        self.label_remover = label_remover
        self.fetch_ticket = fetch_ticket
        self.clock = clock
        self.repo = Path(config.project.repo_dir).expanduser()
        self.workspace = Path(config.project.workspace_dir).expanduser()
        self.branch = branch_name(item)
        self.base_spf = options.spf_config_path or self.repo / SPF_CONFIG_NAME
        self.plan_dir = self.workspace / plan_dir_name(item)
        self.handoff_dir = self.plan_dir / "handoffs"
        self.spf = self.plan_dir / SPF_CONFIG_NAME  # per-item copy of base_spf; see write_item_config
        self.tracker = LimitTracker(config.limits, clock)
        self.rec = RunRecord.open(self.workspace, item)
        self.prior_cp = self.rec.checkpoint
        self.parked = is_parked(self.rec, read_stop_record(self.rec.path))  # clean intake, nothing stopped
        self.pr: PullRequest | None = None
        self.gated = False
        self.gate_failure: GateFailure | None = None
        self.notes: list[str] = []
        self.done_stages: list[str] = []
        self.skipped: list[str] = []
        self.timings: list[StageTiming] = []
        self.stop: _Stop | None = None
        self.stop_rec: StopRecord | None = None
        self.was_abandoned = False
        self.cleanup_done: str | None = None
        # Inputs of the prework handler, set by ``load_prework_inputs`` before the stage runs (see stage_prework).
        self.prework_files: tuple[str, ...] = ()
        self.prework_vibeheal = False
        self.prework_vibeheal_env_file: Path | None = None
        self.prework_pr: PullRequest | None = None

    @property
    def effective_base(self) -> str:
        """The base every branch reader uses: the pushed pre-work branch (stored in the run record) or the resolved base.

        The stored value wins over ``opt.base_branch`` so a resume keeps the stack. The push guard and the pre-work
        stage itself keep using the resolved ``opt.base_branch``.
        """
        return self.rec.base_branch or self.opt.base_branch

    # -- git / process helpers

    async def git(self, *args: str, network: bool = False, ok: bool = True) -> CommandResult:
        res = await self.sh(["git", *args], self.repo)
        if res.returncode != 0 and ok:
            msg = f"git {' '.join(args)} failed (exit {res.returncode}): {_tail(res.stderr)}"
            if network:
                raise _Stop(Checkpoint.C8, msg)
            raise OrchestratorError(msg)
        return res

    async def rev_parse_head(self) -> str:
        return (await self.git("rev-parse", "HEAD")).stdout.strip()

    # -- refactor input

    async def _name_status(self, tip: str = "HEAD") -> list[tuple[str, str]]:
        """``(status, path)`` pairs of ``origin/<base>...<tip>`` (default rename detection), in git order.

        Renames and copies (``R``/``C``, which carry two paths) are skipped.
        """
        res = await self.git("diff", "--name-status", "-z", f"origin/{self.effective_base}...{tip}")
        return parse_name_status(res.stdout)

    async def list_added_paths(self, tip: str = "HEAD", entries: list[tuple[str, str]] | None = None) -> list[str]:
        """Paths with git status ``A`` in ``origin/<base>...<tip>``, in git order.

        Pass ``entries`` from ``_name_status`` to reuse one diff snapshot.
        """
        if entries is None:
            entries = await self._name_status(tip)
        return [path for status, path in entries if status == "A"]

    async def list_modified_code_units(
        self, tip: str = "HEAD", entries: list[tuple[str, str]] | None = None
    ) -> dict[str, float]:
        """Modified source files (status ``M``) whose share of added lines is at least the minimum, with ratios.

        Path to ``round(added_lines / lines_at_tip, 2)`` in git order. Binary files, files with no lines at the
        tip and paths whose numstat or blob git cannot read are left out. Pass ``entries`` from ``_name_status``
        to reuse one diff snapshot.
        """
        base = f"origin/{self.effective_base}...{tip}"
        if entries is None:
            entries = await self._name_status(tip)
        modified = [path for status, path in entries if status == "M"]
        sources = set(classify_paths(modified).sources)
        units: dict[str, float] = {}
        for path in modified:
            if path not in sources:
                continue
            ratio = await self._modified_unit_ratio(base, tip, path)
            if ratio is not None:
                units[path] = ratio
        return units

    async def _modified_unit_ratio(self, base: str, tip: str, path: str) -> float | None:
        """``round(added_lines / lines_at_tip, 2)`` when heavily modified; ``None`` if below the minimum or unreadable."""
        added_lines = await self._numstat_added(base, path)
        if added_lines is None:
            return None
        blob = await self.git("show", f"{tip}:{path}", ok=False)
        if blob.returncode != 0:
            return None
        lines_at_tip = count_lines(blob.stdout)
        if not is_heavily_modified(added_lines, lines_at_tip):
            return None
        return round(added_lines / lines_at_tip, 2)

    async def _numstat_added(self, base: str, path: str) -> int | None:
        """Added-line count of ``path`` in ``base``; ``None`` for binary files, git failures and unparsable output."""
        res = await self.git("diff", "--numstat", base, "--", path, ok=False)
        if res.returncode != 0:
            return None
        return parse_numstat_added(res.stdout)

    async def refactor_groups(self, pattern_set: str | None = None) -> tuple[tuple[StackGroup, ...], dict[str, float]]:
        """Selection records for added and heavily modified source paths, with the modified paths' ratios.

        The groups are empty when no candidate exists. The mapping holds every modified code unit's ratio.
        """
        # On resume, measure from the pre-refactor HEAD so files the agent itself added are not regrouped.
        recorded = self.read_refactor_input()
        tip = (
            await self.effective_head_before(str(recorded[0]["head_before"]), self.effective_base)
            if recorded
            else "HEAD"
        )
        entries = await self._name_status(tip)
        added = await self.list_added_paths(tip, entries)
        ratios = await self.list_modified_code_units(tip, entries)
        candidates = [*added, *(p for p in ratios if p not in added)]
        return group_added_files(self.repo, candidates, pattern_set=pattern_set), ratios

    @property
    def refactor_input_path(self) -> Path:
        return self.handoff_dir / REFACTOR_INPUT_FILE

    @property
    def prework_input_path(self) -> Path:
        return self.handoff_dir / PREWORK_INPUT_FILE

    @property
    def prework_branch(self) -> str:
        return f"{self.branch}-prework"

    def read_refactor_input(self, path: Path | None = None) -> list[dict[str, Any]]:
        """Entries of ``refactor-input.json`` (or of ``path``); ``[]`` if absent; malformed content raises."""
        return _load_refactor_input(path or self.refactor_input_path, strict=True)

    async def record_group_entry(
        self, record: StackGroup, ratios: Mapping[str, float] | None = None, path: Path | None = None
    ) -> dict[str, Any]:
        """Return the group's entry, writing it (with ``head_before``) only if its ``set`` is not recorded yet.

        ``modified`` lists the group's files found in ``ratios``, sorted by path, ratio rounded to two places.
        """
        target = path or self.refactor_input_path
        entries = self.read_refactor_input(target)
        for entry in entries:
            if entry["set"] == record.set:
                return entry
        self.handoff_dir.mkdir(parents=True, exist_ok=True)
        entry = {
            "set": record.set,
            "files": list(record.files),
            "tests": list(record.tests),
            "evidence": list(record.evidence),
            "fallback": record.fallback,
            "head_before": await self.rev_parse_head(),
            "modified": [{"path": p, "ratio": r} for p, r in measured_modified(record.files, ratios)],
        }
        atomic_write_json(target, [*entries, entry])
        return entry

    def created_branches(self) -> set[str]:
        return {self.branch} if self.rec.retries.get(BRANCH_CREATED_KEY) else set()

    # -- stage driver

    def stages(self) -> list[str]:
        return [INTAKE_STAGE, PLAN_STAGE, PREWORK_STAGE, BUILD_STAGE, REFACTOR_STAGE, PUSH_STAGE, OPEN_PR_STAGE]

    def stage_handlers(self) -> dict[str, Callable[[], Awaitable[None]]]:
        return {
            INTAKE_STAGE: self.stage_intake,
            PLAN_STAGE: self.stage_plan,
            PREWORK_STAGE: self.stage_prework,
            BUILD_STAGE: self.stage_build,
            REFACTOR_STAGE: self.stage_refactor,
            PUSH_STAGE: self.stage_push,
            OPEN_PR_STAGE: self.stage_open_pr,
        }

    def start_index(self) -> int:
        """Index into ``STAGE_ORDER`` of the first stage that must still run."""
        stage = self.rec.stage
        if stage not in STAGE_ORDER:
            return 0
        idx = STAGE_ORDER.index(stage)
        if self.rec.stage_status != STAGE_COMPLETE:
            return idx
        # A complete stage is finished, whether the run stopped after it (limit checked between stages)
        # or cleanly. The exceptions are intake stopped at C1 and a parked record (clean intake, nothing
        # stopped): it is re-entered to re-parse the brief, so blocking decisions stop at C1.
        if (self.prior_cp == Checkpoint.C1.value or self.parked) and stage == INTAKE_STAGE:
            return idx
        return idx + 1

    async def execute(self) -> Checkpoint | None:
        start = self.start_index()
        if self.prior_cp is not None:
            self.rec.set_checkpoint(None)
        handlers = self.stage_handlers()
        try:
            await self.prepare_clone(start)
            for stage in self.stages():
                if STAGE_ORDER.index(stage) < start:
                    self.skipped.append(stage)
                    continue
                if stage == REFACTOR_STAGE and not self.config.refactor.enabled:
                    self.skipped.append(stage)  # disabled in config: no handler, no clock check, no marks
                    continue
                if stage == PREWORK_STAGE and not self.config.prework.enabled:
                    self.skipped.append(stage)  # disabled in config: no handler, no clock check, no marks
                    continue
                self.check_time()
                if stage == PREWORK_STAGE:
                    await self.load_prework_inputs()
                began = self.clock()
                await handlers[stage]()
                self.done_stages.append(stage)
                self.timings.append(
                    StageTiming(self.item, stage, self.clock() - began, phase=self.rec.phases.get(stage))
                )
        except _Stop as stop:
            self.rec.set_checkpoint(stop.checkpoint.value)
            self.stop = stop
            self.stop_rec = self.write_stop(stop.checkpoint.value, stop.detail, stop.questions, stop.leaf)
            return stop.checkpoint
        self.was_abandoned = is_abandoned(self.rec.path)
        clear_stop_record(self.rec.path)
        return None

    # -- local branch cleanup after a clean finish (see sisyphus.cleanup)

    def finished_cleanly(self) -> bool:
        """True only when the item's wanted stages are all complete and nothing marks it stopped."""
        wanted = [STAGE_ORDER.index(s) for s in self.stages()]
        return (
            self.stop is None
            and self.gate_failure is None
            and not self.rec.retries.get(GATE_FAILED_KEY)
            and not self.was_abandoned
            and self.rec.checkpoint is None
            and read_stop_record(self.rec.path) is None
            and self.rec.stage in STAGE_ORDER
            and self.rec.stage_status == STAGE_COMPLETE
            and STAGE_ORDER.index(self.rec.stage) >= max(wanted)
            and BRANCH_CREATED_KEY in self.rec.retries
        )

    async def cleanup_branch(self) -> None:
        """Delete the local branch if (and only if) every safety check passes; otherwise keep it and say why."""
        if not self.finished_cleanly():
            return
        stored_pr = self.rec.retries.get(PR_NUMBER_KEY)
        try:
            outcome = await cleanup_branch(
                lambda args: self.sh(["git", *args], self.repo),
                item=self.item,
                branch=self.branch,
                base=self.opt.base_branch,
                pr_lookup=self.gh.pr_state if self.gh is not None else None,
                pr_ref=str(stored_pr) if stored_pr else None,
            )
        except Exception as exc:  # a failed cleanup never turns a clean finish into an error
            self.note(f"Branch kept: {self.item} {self.branch} cleanup failed: {type(exc).__name__}: {exc}")
            return
        if outcome.status == DELETED:
            self.cleanup_done = outcome.message
        elif outcome.status == KEPT:
            self.note(outcome.message)

    # -- pick-label removal once the item is settled (shared predicate: ``settled.is_settled``)

    def settled(self) -> bool:
        """Settled: abandoned, or finished (open-pr or legacy ci-fix complete) and not stopped.

        ``execute`` clears the stop record on a no-checkpoint return, so abandonment is read from ``was_abandoned``.
        """
        return is_settled(self.rec, read_stop_record(self.rec.path), abandoned=self.was_abandoned)

    async def remove_pick_label(self) -> None:
        """Remove the pick label once, when settled. A failure is only a digest note, never an error or a stop."""
        if self.label_remover is None or not self.settled():
            return
        number = label_removal_number(self.config, self.item)
        if number is None:
            return
        wi = self.config.source.work_item
        label = (wi.pick_label if wi else None) or ""  # label_removal_number ensured both are set
        try:
            await self.label_remover.remove_label(number, label)
        except (
            Exception
        ) as exc:  # never alters the exit code or the records; policy: WorkItems unsupported -> warn here
            self.note(f"Label kept: {self.item} label '{label}' removal failed: {type(exc).__name__}: {exc}")

    def resume_command(self) -> str:
        template = self.opt.resume_command or "sisyphus resume {item} --config <your .sisyphus.toml>"
        return fill_resume_template(template, self.item)

    def write_stop(
        self,
        checkpoint: str | None,
        detail: str,
        questions: tuple[str, ...] = (),
        leaf: str | None = None,
    ) -> StopRecord:
        stop = build_stop_record(
            self.item,
            checkpoint=checkpoint,
            stage=self.rec.stage,
            stage_status=self.rec.stage_status,
            detail=detail,
            resume_command=self.resume_command(),
            questions=questions,
            leaf=leaf,
            brief_path=str(resolve_brief_path(self.config, self.item)),
            answer_path=str(answer_path(self.rec.path)),
        )
        write_stop_record(self.rec.path, stop)
        return stop

    def record_error(self, exc: BaseException) -> None:
        """Write the stop record for an unexpected error; never masks the error itself."""
        with suppress(Exception):
            self.stop_rec = self.write_stop(None, f"{type(exc).__name__}: {exc}")

    # -- single dedicated clone: clean between items, each item on its own branch

    async def ensure_clean(self) -> None:
        """Refuse (C8-style stop) when the clone has uncommitted changes. Never stashes or resets."""
        dirty = (await self.git("status", "--porcelain", _UNTRACKED_FILES_ALL)).stdout.strip()
        if dirty:
            raise _Stop(
                Checkpoint.C8,
                f"the dedicated clone {self.repo} has uncommitted changes (for example after a crash); "
                "Sisyphus will not stash, reset or discard them. Commit or discard them yourself. "
                f"First lines: {_tail(dirty, 200)}",
            )

    async def prepare_clone(self, start: int) -> None:
        """Before the first stage: a new item needs a clean clone; a later-stage resume goes back to its branch."""
        if self.rec.stage is None:
            await self.ensure_clean()
            return
        if start > STAGE_ORDER.index(BUILD_STAGE) and any(STAGE_ORDER.index(st) >= start for st in self.stages()):
            await self.ensure_clean()
            if (await self.git("rev-parse", "--abbrev-ref", "HEAD")).stdout.strip() != self.branch:
                if (
                    await self.git("rev-parse", "--verify", "--quiet", f"refs/heads/{self.branch}", ok=False)
                ).returncode == 0:
                    await self.git("checkout", self.branch)
                    return
                # No local branch: expected after a clean finish (it is deleted once verified on origin).
                # From the PR stage on the branch is already pushed, so work from the remote head, detached.
                if start < STAGE_ORDER.index(OPEN_PR_STAGE):
                    raise OrchestratorError(f"cannot resume: branch {self.branch} does not exist in {self.repo}")
                fetched = await self.git("fetch", "origin", self.branch, ok=False)
                if fetched.returncode != 0:
                    raise OrchestratorError(
                        f"cannot resume: branch {self.branch} is not in {self.repo} and not on origin: {_tail(fetched.stderr)}"
                    )
                await self.git("checkout", "--detach", "FETCH_HEAD")

    def check_time(self) -> None:
        if self.tracker.elapsed_minutes() >= self.config.limits.max_run_minutes:
            raise _Stop(Checkpoint.C6, f"max_run_minutes ({self.config.limits.max_run_minutes}) reached")

    # -- intake

    async def _probe_and_fetch(self, name: str) -> bool:
        """True after fetching ``origin/<name>``; False when origin lacks it; C8 on any other failure."""
        args = ("ls-remote", "--exit-code", "origin", f"refs/heads/{name}")
        probe = await self.git(*args, ok=False)
        if probe.returncode == 2:
            return False
        if probe.returncode != 0:
            raise _Stop(Checkpoint.C8, f"git {' '.join(args)} failed (exit {probe.returncode}): {_tail(probe.stderr)}")
        await self.git("fetch", "origin", name, network=True)
        return True

    async def _has_local(self, name: str) -> bool:
        return (await self.git("rev-parse", "--verify", "--quiet", f"refs/heads/{name}", ok=False)).returncode == 0

    async def prepare_intake_base(self) -> None:
        """Detach the clone at the resolved base (origin, then local, then origin/main) before intake runs."""
        base = self.opt.base_branch
        if await self._probe_and_fetch(base):
            if await self._has_local(base):
                local = (await self.git("rev-parse", base)).stdout.strip()
                remote = (await self.git("rev-parse", f"origin/{base}")).stdout.strip()
                if local != remote:
                    self.note(
                        f"intake base: local {base} ({local[:7]}) differs from origin/{base} ({remote[:7]}); "
                        f"using origin/{base}"
                    )
            ref = f"origin/{base}"
        elif await self._has_local(base):
            ref = base
        elif base != FALLBACK_BASE and await self._probe_and_fetch(FALLBACK_BASE):
            ref = f"origin/{FALLBACK_BASE}"
        else:
            source = f" (base from {self.opt.base_source})" if self.opt.base_source else ""
            raise _Stop(
                Checkpoint.C8,
                f"intake base not found: none of origin/{base}, local {base}, origin/{FALLBACK_BASE} exists in "
                f"{self.repo}{source}",
            )
        await self.git("checkout", "--detach", ref, network=True)

    def record_phase(self, key: str, phase: str, *, own_backend_only: bool = False) -> None:
        """Store ``format_phase`` text under record key ``key`` when ``[agent.phases]`` is configured.

        Nothing is stored without phases config, or when no backend is known (unset tool backend and no own
        ``backend``), or, with ``own_backend_only``, when the phase has no ``backend`` of its own.
        """
        phases = self.config.agent.phases
        if not phases:
            return
        if own_backend_only and not self.config.agent.has_own_backend(phase):
            return
        resolution = self.config.agent.resolve(phase)
        if resolution is None:
            return
        if own_backend_only:
            resolution = replace(resolution, model=None)  # vibe_heal is given a backend only, never a model
        self.rec.set_phase(key, format_phase(resolution))

    def runner_for(self, phase: str) -> AgentRunner:
        """The runner for ``phase``: from the factory when one is set (built once per phase), else the single runner."""
        self.record_phase(phase, phase)
        if self.runner_factory is None:
            return self.agent
        if phase not in self._phase_runners:
            self._phase_runners[phase] = self.runner_factory(phase)
        return self._phase_runners[phase]

    async def stage_intake(self) -> None:
        reparse = (
            (self.prior_cp == Checkpoint.C1.value or self.parked)
            and self.rec.stage == INTAKE_STAGE
            and self.rec.stage_status == STAGE_COMPLETE
        )
        try:
            result = await run_intake(
                self.item,
                self.config,
                self.runner_for(INTAKE_STAGE),
                self.rec,
                reparse_only=reparse,
                prepare=self.prepare_intake_base,
                fetch_ticket=self.fetch_ticket,
            )
        except BoundaryViolation as exc:
            raise _Stop(Checkpoint.C5, str(exc)) from exc
        if result.blocked:
            texts = "; ".join(f"{d.number}. {d.text}" for d in result.open_decisions)
            raise _Stop(
                Checkpoint.C1,
                f"open decisions in {result.brief_path}: {texts}",
                tuple(f"{d.number}. {d.text}" for d in result.open_decisions),
            )

    # -- agent stages (plan, build)

    def prompt_values(self, stage: str) -> dict[str, str]:
        return {
            "stage": stage,
            "work-item reference": self.item,
            "brief path": str(resolve_brief_path(self.config, self.item)),
            "handoff dir": str(self.handoff_dir),
            "target repo dir": str(self.repo),
            "target branch": self.branch,
            "phase config path": str(self.spf),
            "cheat sheet path": str(knowledge_file(CHEAT_SHEET)),
            "plan prompt path": str(knowledge_file(PLAN_PROMPT_FILE)),
            "build prompt path": str(knowledge_file(BUILD_PROMPT_FILE)),
            "max retry cycles": str(DEFAULT_MAX_RETRY_CYCLES),
            "stop report path": str(stop_report_path(self.rec)),
        }

    def write_item_config(self) -> None:
        """Write the item's own spec-prism-flow config: the repo's file with this item's plan directories.

        The repo's file is shared by every item, so its ``plan.workspace_dir``/``plan.phase_dir`` belong to
        whichever item ran last. Agents, the leaf count and the gate commands all read the per-item copy.
        """
        data = read_spf_config(self.base_spf) or {}
        plan = dict(data.get("plan") or {})
        plan["workspace_dir"] = str(self.plan_dir)
        plan["phase_dir"] = str(self.opt.phase_dir or self.plan_dir / "phases")
        data["plan"] = plan
        self.plan_dir.mkdir(parents=True, exist_ok=True)
        self.spf.write_text(dump_spf_config(data), encoding="utf-8")

    async def run_agent_stage(
        self,
        stage: str,
        *,
        prompt_file: str = PROMPT_FILE,
        extra_values: dict[str, str] | None = None,
    ) -> None:
        self.write_item_config()
        if stage in (BUILD_STAGE, REFACTOR_STAGE, PREWORK_STAGE):
            self.handoff_dir.mkdir(parents=True, exist_ok=True)
        template = knowledge_file(prompt_file).read_text(encoding="utf-8")
        values = self.prompt_values(stage)
        if stage in (REFACTOR_STAGE, PREWORK_STAGE):
            values["patterns dir"] = str(knowledge_file("patterns"))
        if stage == REFACTOR_STAGE:
            values.update(REFACTOR_SPEC.prompt_mode)
        values.update(extra_values or {})
        prompt = build_orchestration_prompt(template, values)
        stop_file = stop_report_path(self.rec)
        stop_file.unlink(missing_ok=True)
        answer = read_answer(self.rec.path)
        if answer:
            prompt += f"\n\nThe user answered your earlier stop. Their answer:\n\n{answer}\n"
        await self.runner_for(stage)(prompt)
        if answer:
            consume_answer(self.rec.path, self.rec.item, answer)
        if stop_file.is_file():
            self.raise_stop_report(stage, stop_file)

    def raise_stop_report(self, stage: str, path: Path) -> None:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            cp = data["checkpoint"]
            detail = str(data.get("detail", ""))
            raw_leaf = data.get("leaf")
            leaf = None if raw_leaf is None or raw_leaf == "" else str(raw_leaf)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise OrchestratorError(f"unreadable stop report {path}: {exc}") from exc
        if cp not in _STOP_CHECKPOINTS[stage]:
            raise OrchestratorError(f"stop report {path}: checkpoint {cp!r} is not valid for stage {stage}")
        text = f"leaf {leaf}: {detail}" if leaf else detail
        if stage == BUILD_STAGE and cp == "C5":
            self.rec.increment_retry(BUILD_RETRY_KEY)
        if stage == REFACTOR_STAGE and cp == "C5":
            self.rec.increment_retry(REFACTOR_RETRY_KEY)
        if stage == PREWORK_STAGE and cp == "C5":
            self.rec.increment_retry(PREWORK_RETRY_KEY)
        raise _Stop(Checkpoint(cp), text, leaf=leaf)

    async def stage_plan(self) -> None:
        # After a leaf-limit stop the leaves already exist: only re-check the limit, no new agent run.
        replanned = not (self.prior_cp == Checkpoint.C6.value and self.rec.retries.get(LEAF_LIMIT_KEY))
        with self.rec.stage_scope(PLAN_STAGE):
            if replanned:
                await self.run_agent_stage(PLAN_STAGE)
            leaves = self.count_leaves()
            limit = self.config.limits.max_leaves_per_run
            if leaves > limit:
                self.rec.increment_retry(LEAF_LIMIT_KEY)
                raise _Stop(Checkpoint.C6, f"the plan has {leaves} leaves; max_leaves_per_run is {limit}")

    def resolve_phase_dir(self) -> Path | None:
        """The leaf directory: the ``phase_dir`` option, else ``plan.phase_dir`` of the item config; ``None`` if unset."""
        return self.opt.phase_dir or plan_path(read_spf_config(self.spf), self.repo, "phase_dir")

    def count_leaves(self) -> int:
        self.write_item_config()
        phase_dir = self.resolve_phase_dir()
        if phase_dir is None:
            raise OrchestratorError(f"cannot find the leaf files: set plan.phase_dir in {self.spf} or pass phase_dir")
        if not phase_dir.is_dir():
            raise OrchestratorError(f"phase directory {phase_dir} does not exist after the plan stage")
        return len(leaf_stems(phase_dir))

    async def prepare_branch(self) -> None:
        """Check out the item branch, cutting it from ``origin/<effective base>`` (the pre-work branch once pushed)."""
        base = self.effective_base
        await self.ensure_clean()
        await self.git("fetch", "origin", base, network=True)
        if await self._has_local(self.branch):
            if not self.created_branches():
                raise OrchestratorError(f"branch {self.branch} exists but Sisyphus did not create it; not touching it")
            await self.git("checkout", self.branch)
            return
        await self.git("checkout", "-b", self.branch, f"origin/{base}")
        self.rec.increment_retry(BRANCH_CREATED_KEY)

    async def prepare_prework_branch(self) -> bool:
        """Cut ``<branch>-prework`` from ``origin/<base>`` (resume: check out the existing one). No push, no PR.

        Returns True when the branch already existed (a resume).
        """
        base = self.opt.base_branch
        await self.ensure_clean()
        await self.git("fetch", "origin", base, network=True)
        if await self._has_local(self.prework_branch):
            await self.git("checkout", self.prework_branch)
            return True
        await self.git("checkout", "-b", self.prework_branch, f"origin/{base}")
        return False

    async def stage_prework(self) -> None:
        """Clean the existing files the plan will modify: vibe_heal per file, then one pattern agent per group, then the gate.

        Inputs are ``prework_files`` (the sorted pre-work set), ``prework_vibeheal`` (whether vibe_heal is configured)
        and ``prework_vibeheal_env_file`` (the env file the detection found, or None when only the process
        environment configures it), all set by the caller before the stage runs. Stops at C5 on a failed vibe_heal command, an
        incomplete or out-of-scope group, or a failing gate; each C5 increments ``PREWORK_RETRY_KEY`` once.
        """
        with self.rec.stage_scope(PREWORK_STAGE):
            bound = RetryBound(DEFAULT_MAX_RETRY_CYCLES, self.rec.retries.get(PREWORK_RETRY_KEY, 0)).result()
            if bound.escalate:
                raise _Stop(Checkpoint.C5, f"prework already failed {bound.attempts} retry cycles; not launching again")
            if self.rec.base_branch is not None:  # the stage runs again: it works from the resolved base
                self.rec.base_branch = None
                self.rec.save()
            files = tuple(self.prework_files)
            if not files:
                self.note("prework: no existing source files in the plan scope")
                return
            resumed = await self.prepare_prework_branch()
            marker = self.prework_health_marker
            if not resumed:
                marker.unlink(missing_ok=True)  # a stale marker from an earlier branch must not skip the pass
            if not self.prework_vibeheal:
                self.note("prework: vibe_heal not configured")
            elif resumed and marker.exists():
                # vibe_heal reruns on a resume would use a SonarQube analysis older than the pattern commits and
                # land edits after the groups' recorded head_before.
                self.note("prework: vibe_heal already completed; skipping on resume")
            else:
                await self.prework_health_pass(files)
                self.handoff_dir.mkdir(parents=True, exist_ok=True)
                marker.write_text("done\n", encoding="utf-8")
            await self.prework_pattern_pass(files)
            await self.prework_gate()
            await self.prework_publish(files)

    def vibe_heal_ai_tool(self, phase: str) -> str | None:
        """The backend name for ``--ai-tool`` when ``phase`` has its own ``backend`` in ``[agent.phases]``, else None."""
        if not self.config.agent.has_own_backend(phase):
            return None
        resolution = self.config.agent.resolve(phase)
        return None if resolution is None else resolution.backend.value

    async def prework_health_pass(self, files: Sequence[str]) -> None:
        """``vibe_heal dedupe`` then ``vibe_heal fix`` for each file, one at a time; a non-zero exit stops at C5.

        The env file the detection found is passed via ``vibe_heal_args``.
        """
        self.record_phase("prework_vibe_heal", "prework_vibe_heal", own_backend_only=True)
        for index, path in enumerate(files):
            if index > 0:
                self.check_time()
            for command in ("dedupe", "fix"):
                res = await self.sh(
                    vibe_heal_args(
                        [command, path], self.prework_vibeheal_env_file, self.vibe_heal_ai_tool("prework_vibe_heal")
                    ),
                    self.repo,
                )
                if res.returncode != 0:
                    self.stop_vibe_heal_failed(PREWORK_RETRY_KEY, command, res, path)

    def stop_vibe_heal_failed(self, retry_key: str, command: str, res: Any, target: str | None = None) -> NoReturn:
        """Count one retry under ``retry_key`` and stop at C5 for a non-zero vibe_heal exit."""
        self.rec.increment_retry(retry_key)
        raise _Stop(Checkpoint.C5, vibe_heal_failure_text(command, res.returncode, res.stderr or res.stdout, target))

    async def prework_pattern_pass(self, files: Sequence[str]) -> None:
        """One pattern-set agent per stack group of the pre-work set, each checked after it ends."""
        groups = [
            g
            for g in group_added_files(self.repo, list(files), pattern_set=self.config.refactor.pattern_set)
            if g.files
        ]
        if not groups:
            self.note("prework: no stack groups in the pre-work set")
            return
        path = self.prework_input_path
        for index, group in enumerate(groups):
            if index > 0:
                self.check_time()
            entry = next((e for e in self.read_refactor_input(path) if e["set"] == group.set), None)
            resume_skip = (
                entry is not None
                and self.prework_handoff_path(group.set).exists()
                and not (await self.git("status", "--porcelain", _UNTRACKED_FILES_ALL)).stdout.strip()
            )
            if not resume_skip:
                self.handoff_dir.mkdir(parents=True, exist_ok=True)
                await self.record_group_entry(group, None, path)
                await self.run_agent_stage(
                    PREWORK_STAGE,
                    prompt_file=REFACTOR_PROMPT_FILE,
                    extra_values={
                        **PREWORK_SPEC.prompt_mode,
                        "target branch": self.prework_branch,
                        "refactor_set": group.set,
                        "group_files": "\n".join(group.files),
                        "modified_files": "\n".join(group.files),
                        "input_file": str(path),
                    },
                )
            if resume_skip:
                # Validated when the group completed; HEAD now also holds later groups' commits, so a re-check
                # against ``head_before..HEAD`` would flag them as this group's out-of-scope edits.
                continue
            recorded = next(e for e in self.read_refactor_input(path) if e["set"] == group.set)
            head_before = await self.effective_head_before(str(recorded["head_before"]), self.opt.base_branch)
            await self.check_refactor_group(group, head_before, PREWORK_SPEC)

    async def prework_gate(self) -> None:
        """Run the gate plan once, only when the pre-work branch carries commits; a failure stops at C5."""
        await self.gate_range(f"origin/{self.opt.base_branch}", PREWORK_SPEC)
        if self.rec.retries.get(GATE_FAILED_KEY):
            self.rec.retries[GATE_FAILED_KEY] = 0
            self.rec.save()

    @property
    def prework_health_marker(self) -> Path:
        """Written once the vibe_heal pass completes; not ``.md`` so PR-body handoff selection ignores it."""
        return self.handoff_dir / "prework-health.done"

    def prework_handoff_path(self, set_name: str) -> Path:
        return self.handoff_dir / f"prework-{set_name}.md"

    async def prework_publish(self, files: Sequence[str]) -> None:
        """With commits on the pre-work branch: push it, open (or reuse) its one draft PR, stack the feature on it.

        No commits means no push, no PR and an unchanged base. A host failure stops at C8 like ``stage_open_pr``.
        The effective base is stored only once the branch is pushed and the PR exists.
        """
        ahead = (await self.git("rev-list", "--count", f"origin/{self.opt.base_branch}..HEAD")).stdout.strip()
        if not ahead.isdigit() or int(ahead) == 0:
            return
        await self.push_branch(self.prework_branch, needs_rebase=False, extra_created=(self.prework_branch,))
        if not self.has_code_host:
            self.note(NO_CODE_HOST_NOTE)
            self.rec.base_branch = self.prework_branch
            self.rec.save()
            return
        self.prework_pr = await self.find_or_open_pr(
            self.prework_branch,
            self.opt.base_branch,
            lambda: prbody.prework_title(self.build_pr_title()),
            lambda: self.build_prework_body(files),
        )
        self.rec.base_branch = self.prework_branch
        self.rec.save()

    async def build_prework_body(self, files: Sequence[str]) -> str:
        """The pre-work PR description; never raises (the statement alone is the fallback)."""
        try:
            plan_dir = prbody.locate_plan_dir(self.spf, self.repo) or self.plan_dir
            records = _read_refactor_records(self.prework_input_path)
            health, pattern = await self.prework_commits(records)
            max_chars = (
                self.gh.max_body_chars if isinstance(self.gh, BodyLimitedPullRequestClient) else prbody.MAX_BODY_CHARS
            )
            return prbody.compose_prework_body(
                self.item,
                files=files,
                health_commits=health,
                pattern_commits=pattern,
                records=records,
                handoff_dir=self.handoff_dir,
                workspace=self.workspace,
                plan_dir=plan_dir,
                max_chars=max_chars,
                disclaimer=self.config.project.disclaimer,
            )
        except Exception:  # assembly must never stop the run
            statement = prbody.prework_statement(self.item)
            return with_disclaimer(statement, self.config.project.disclaimer)

    async def prework_commits(
        self, records: Sequence[Mapping[str, Any]]
    ) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
        """Pre-work commits split by tool: before the first pattern group's ``head_before`` is vibe_heal's, after is the agents'."""
        base = f"origin/{self.opt.base_branch}"
        split = (
            await self.effective_head_before(str(records[0]["head_before"]), self.opt.base_branch)
            if records
            else "HEAD"
        )

        async def log(rev_range: str) -> list[tuple[str, str]]:
            res = await self.git("log", "--reverse", prbody.COMMIT_LOG_FORMAT, rev_range, ok=False)
            return prbody.parse_commits(res.stdout) if res.returncode == 0 else []

        return await log(f"{base}..{split}"), await log(f"{split}..HEAD")

    async def load_prework_inputs(self) -> None:
        """Set ``prework_files`` and ``prework_vibeheal`` for the stage; a bad Scope or tree listing stops the run.

        Reads the plan's leaf Scope sections and the tree at ``origin/<resolved base>``, and looks for vibe_heal
        configuration in files only. ``PreworkInputError`` and ``ValueError`` become an :class:`OrchestratorError`
        (an error stop with its stop record, like a malformed gate config).
        """
        phase_dir = self.resolve_phase_dir()
        if phase_dir is None or not phase_dir.is_dir():
            raise OrchestratorError(f"prework: the phase directory {phase_dir} does not exist")

        async def tree_git(args: Sequence[str]) -> CommandResult:
            return await self.git(*args, ok=False)

        try:
            self.prework_files = await prework_set(phase_dir, self.opt.base_branch, tree_git)
        except (PreworkInputError, ValueError) as exc:
            raise OrchestratorError(f"prework: cannot read the pre-work set: {exc}") from exc
        detection = vibeheal_configured(self.repo, self.opt.config_dir)
        self.prework_vibeheal = detection.configured
        self.prework_vibeheal_env_file = detection.env_file

    async def stage_refactor(self) -> None:
        """Run one refactor agent per stack group; stop at C5 on an incomplete, out-of-scope or gate-breaking group."""
        with self.rec.stage_scope(REFACTOR_STAGE):
            bound = RetryBound(DEFAULT_MAX_RETRY_CYCLES, self.rec.retries.get(REFACTOR_RETRY_KEY, 0)).result()
            if bound.escalate:
                raise _Stop(
                    Checkpoint.C5, f"refactor already failed {bound.attempts} retry cycles; not launching again"
                )
            await self.prepare_branch()
            all_groups, ratios = await self.refactor_groups()
            groups = [g for g in all_groups if g.files]
            if not groups:
                self.note("refactor: no added or heavily modified source files")
            for index, group in enumerate(groups):
                if index > 0:
                    self.check_time()
                entry = next((e for e in self.read_refactor_input() if e["set"] == group.set), None)
                resume_skip = (
                    entry is not None
                    and self.refactor_handoff_path(group.set).exists()
                    and not (await self.git("status", "--porcelain", _UNTRACKED_FILES_ALL)).stdout.strip()
                )
                if not resume_skip:
                    self.handoff_dir.mkdir(parents=True, exist_ok=True)
                    await self.record_group_entry(group, ratios)
                    await self.run_agent_stage(
                        REFACTOR_STAGE,
                        prompt_file=REFACTOR_PROMPT_FILE,
                        extra_values={
                            "refactor_set": group.set,
                            "group_files": "\n".join(group.files),
                            "modified_files": modified_files_text(measured_modified(group.files, ratios)),
                            "input_file": str(self.refactor_input_path),
                        },
                    )
                recorded = next(e for e in self.read_refactor_input() if e["set"] == group.set)
                head_before = await self.effective_head_before(str(recorded["head_before"]), self.effective_base)
                await self.check_refactor_group(group, head_before, REFACTOR_SPEC)
                await self.gate_range(head_before, REFACTOR_SPEC)
            await self.refactor_health_step(bool(groups))

    @property
    def health_marker(self) -> Path:
        """Written once ``vibe_heal cleanup-pr`` completes; not ``.md`` so PR-body handoff selection ignores it."""
        return self.handoff_dir / "health-cleanup.done"

    async def commit_leftover_edits(self, when: str) -> None:
        """Commit tracked edits (cleanup-pr refuses a dirty tree and ``ensure_clean`` would stop a resume); note it.

        Tracked files only: untracked files (the env file holding the SonarQube token, ``.scannerwork/``, crash
        debris) must never be swept into a commit that the push stage publishes.
        """
        if not (await self.git("status", "--porcelain", "--untracked-files=no")).stdout.strip():
            return
        await self.git("add", "-u")
        await self.git("commit", "-m", HEALTH_LEFTOVER_MESSAGE)
        self.note(f"health: committed leftover vibe_heal edits {when} cleanup-pr as {await self.rev_parse_head()}")

    async def commits_since(self, head: str) -> int:
        count = (await self.git("rev-list", "--count", f"{head}..HEAD")).stdout.strip()
        return int(count) if count.isdigit() else 0

    async def refactor_health_step(self, groups_ran: bool) -> None:
        """Final refactor step: ``vibe_heal cleanup-pr`` over the branch, then the gate over what it committed."""
        detection = vibeheal_configured(self.repo, self.opt.config_dir)
        if not detection.configured:
            self.note("health: vibe_heal not configured")
            return
        ahead = (await self.git("rev-list", "--count", f"origin/{self.effective_base}..HEAD")).stdout.strip()
        if not ahead.isdigit() or int(ahead) == 0:
            self.note("health: no commits on the branch")
            return
        gate_base = await self.rev_parse_head()
        marker = self.health_marker
        if marker.is_file():
            resume_base = health_marker_resume_base(marker.read_text(encoding="utf-8"), gate_base)
            if resume_base is not None:
                self.note("health: vibe_heal cleanup-pr already completed; skipping on resume")
                await self.gate_range(resume_base, HEALTH_SPEC)
                return
            marker.unlink()
        await self.commit_leftover_edits("before")
        if groups_ran:
            self.check_time()
        cmd_head = await self.rev_parse_head()
        self.record_phase("refactor_vibe_heal", "refactor_vibe_heal", own_backend_only=True)
        args = vibe_heal_args(
            ["cleanup-pr", "--base-branch", f"origin/{self.effective_base}"],
            detection.env_file,
            self.vibe_heal_ai_tool("refactor_vibe_heal"),
        )
        res = await self.sh(args, self.repo)
        commits = await self.commits_since(cmd_head)  # fix commits only; the leftover commit below must not count
        await self.commit_leftover_edits("after")
        if res.returncode != 0:
            if commits == 0:
                self.stop_vibe_heal_failed(REFACTOR_RETRY_KEY, "cleanup-pr", res)
            self.note(
                f"health: vibe_heal cleanup-pr exited {res.returncode} after {commits} commits: "
                f"{_tail(res.stderr or res.stdout)}"
            )
        self.handoff_dir.mkdir(parents=True, exist_ok=True)
        marker.write_text(health_marker_text(gate_base, await self.rev_parse_head()), encoding="utf-8")
        await self.gate_range(gate_base, HEALTH_SPEC)

    def refactor_handoff_path(self, set_name: str) -> Path:
        return self.handoff_dir / f"refactor-{set_name}.md"

    async def effective_head_before(self, recorded: str, base: str) -> str:
        """Return ``recorded`` if it is an ancestor of HEAD, else the merge-base of ``origin/<base>`` and HEAD.

        A person can rebase the branch while the run is stopped; the recorded ``head_before`` then is not an
        ancestor of HEAD and ``recorded..HEAD`` would hold commits the agent did not make. The branch is normally
        rebased onto a newer base, so the merge-base of the *recorded id* and HEAD would be the old fork point and
        ``<fork point>..HEAD`` would also hold every upstream commit that landed on the base since. The substitute
        is the merge-base of ``origin/<base>`` and HEAD instead: the first rebased branch commit's parent, so no
        upstream commit is in the range. A note names both ids. Nothing is fetched or written; the recorded value
        stays in the input file. Any ``--is-ancestor`` failure other than "not an ancestor" (for example an unknown
        commit) raises.

        Known limit: the range then holds all the branch's commits, including earlier groups' and any that were
        made before the group's agent ran, because the rewritten ids cannot be told apart from the agent's.
        """
        res = await self.git("merge-base", "--is-ancestor", recorded, "HEAD", ok=False)
        if res.returncode == 0:
            return recorded
        if res.returncode != 1:
            raise OrchestratorError(
                f"cannot check recorded head_before {recorded} against HEAD: {res.stderr.strip() or 'git failed'}"
            )
        ref = f"origin/{base}"
        found = await self.git("merge-base", ref, "HEAD", ok=False)
        substitute = found.stdout.strip()
        if found.returncode != 0 or not substitute:
            raise OrchestratorError(
                f"cannot find the merge-base of {ref} and HEAD to replace recorded head_before {recorded}: "
                f"{found.stderr.strip() or 'no common ancestor'}"
            )
        self.note(f"head_before {recorded} is not an ancestor of HEAD (rebased); using merge-base {substitute}")
        return substitute

    async def check_refactor_group(self, group: StackGroup, head_before: str, spec: AgentStageSpec) -> None:
        """Stop at C5 (one retry increment) if the group's checkout, handoff or edits are not as required."""
        expected = self.prework_branch if spec is PREWORK_SPEC else self.branch
        problems: list[str] = []
        current = (await self.git("rev-parse", "--abbrev-ref", "HEAD")).stdout.strip()
        on_branch = current == expected
        if not on_branch:
            problems.append(f"checkout is on {current!r}, expected {expected!r}")
        dirty = (await self.git("status", "--porcelain", _UNTRACKED_FILES_ALL)).stdout.strip()
        if dirty:
            problems.append(f"uncommitted changes: {_tail(dirty, 200)}")
        handoff = self.handoff_dir / f"{spec.handoff_prefix}-{group.set}.md"
        listed: set[str] = set()
        if handoff.is_file():
            listed = parse_listed_edits(handoff.read_text(encoding="utf-8", errors="replace"))
        else:
            problems.append(f"no handoff for set {group.set}")
        if on_branch:
            diff = (await self.git("diff", "--no-renames", "--name-status", "-z", f"{head_before}..HEAD")).stdout
            violations = scope_violations(diff, group.files, group.tests, listed)
            if violations:
                problems.append("out-of-scope edits: " + ", ".join(violations))
        if problems:
            self.rec.increment_retry(spec.retry_key)
            raise _Stop(
                Checkpoint.C5,
                f"the {spec.label} agent ended before group {group.set} was complete; " + "; ".join(problems),
            )

    async def gate_range(self, head_before: str, spec: AgentStageSpec) -> None:
        """Run the existing gate when ``head_before..HEAD`` has commits; a failure stops at C5 and leaves them."""
        label = spec.label
        count = (await self.git("rev-list", "--count", f"{head_before}..HEAD")).stdout.strip()
        if not count.isdigit() or int(count) == 0:
            return
        plan, reason = await self.build_gate_plan()
        if reason is not None:
            self.note(f"{label} gate not run: {reason}")
            return
        if not await self.run_gate_plan(plan):
            return
        self.rec.increment_retry(spec.retry_key)
        g = self.gate_failure
        if g is None:
            raise _Stop(Checkpoint.C5, f"{label} gate failed")
        raise _Stop(
            Checkpoint.C5,
            f"{label} gate failed: '{g.command}' in {g.directory} (exit {g.returncode}): {g.tail}",
        )

    async def stage_build(self) -> None:
        with self.rec.stage_scope(BUILD_STAGE):
            bound = RetryBound(DEFAULT_MAX_RETRY_CYCLES, self.rec.retries.get(BUILD_RETRY_KEY, 0)).result()
            if bound.escalate:
                raise _Stop(Checkpoint.C5, f"build already failed {bound.attempts} retry cycles; not launching again")
            await self.prepare_branch()
            block = await self.prework_scope_block()
            await self.run_agent_stage(BUILD_STAGE, extra_values={PREWORK_SCOPE_PLACEHOLDER: block})
            current = (await self.git("rev-parse", "--abbrev-ref", "HEAD")).stdout.strip()
            if current != self.branch:
                raise OrchestratorError(f"build left the checkout on {current!r}, expected {self.branch!r}")
            ahead = (await self.git("rev-list", "--count", f"origin/{self.effective_base}..HEAD")).stdout.strip()
            if not ahead.isdigit() or int(ahead) == 0:
                raise OrchestratorError(f"build produced no commits on {self.branch}")
            await self.check_build_complete()

    async def prework_scope_block(self) -> str:
        """The build prompt's per-leaf "files prework changed" text, or ``""`` when there is nothing to add.

        Recomputed from git on every call (a resume at build has no in-memory prework state). Only a run whose
        base is the pushed pre-work branch has such files; a missing phase directory or a git or scope error
        also gives ``""``, so the prompt is then the one a run without prework gets.
        """
        if self.rec.base_branch != self.prework_branch:
            return ""
        phase_dir = self.resolve_phase_dir()
        if phase_dir is None or not phase_dir.is_dir():
            return ""

        async def log_git(args: Sequence[str]) -> CommandResult:
            return await self.git(*args, ok=False)

        try:
            # The range is the resolved base up to the pre-work branch: ``effective_base`` is the pre-work branch itself.
            commits = await read_prework_changes(log_git, self.opt.base_branch, self.prework_branch)
            allowed = expand_leaf_scopes(commits, read_leaf_scopes(phase_dir))
        except (PreworkScopeError, ValueError) as exc:
            self.note(f"build: cannot read the files prework changed ({exc}); the build prompt omits them")
            return ""
        block = render_leaf_scope_block(allowed)
        return PREWORK_SCOPE_INTRO + block if block else ""

    def _missing_handoff_clause(self, missing: list[str], found: dict[str, list[Path]]) -> str:
        """Build the clause explaining why leaves are missing handoffs.

        When the handoff directory exists, list the ``.md`` files that were not claimed by any leaf.
        """
        if not self.handoff_dir.is_dir():
            return missing_handoff_clause(missing, None)
        claimed = {path for paths in found.values() for path in paths}
        unclaimed = sorted(p.name for p in self.handoff_dir.glob("*.md") if p.is_file() and p not in claimed)
        return missing_handoff_clause(missing, unclaimed)

    async def check_build_complete(self) -> None:
        """Stop at C5 unless every leaf has a handoff and the clone is clean.

        An agent that ends its turn while a background sub-agent still runs exits 0 with leaves unbuilt
        and the sub-agent's edits uncommitted; the exit code alone cannot tell.
        """
        problems: list[str] = []
        phase_dir = self.resolve_phase_dir()
        stems = leaf_stems(phase_dir) if phase_dir is not None and phase_dir.is_dir() else []
        found = prbody.select_handoffs(self.handoff_dir, stems) if self.handoff_dir.is_dir() else {}
        missing = [stem for stem in stems if not found.get(stem)]
        if missing:
            problems.append(self._missing_handoff_clause(missing, found))
        dirty = (await self.git("status", "--porcelain", _UNTRACKED_FILES_ALL)).stdout.strip()
        if dirty:
            problems.append(f"uncommitted changes: {_tail(dirty, 200)}")
        if problems:
            self.rec.increment_retry(BUILD_RETRY_KEY)
            raise _Stop(Checkpoint.C5, "the build agent ended before the build was complete; " + "; ".join(problems))

    # -- push

    async def needs_rebase(self) -> bool:
        remote = (await self.git("ls-remote", "--heads", "origin", self.branch, network=True)).stdout.strip()
        if not remote:
            return False
        await self.git("fetch", "origin", self.branch, network=True)
        return (await self.git("merge-base", "--is-ancestor", "FETCH_HEAD", "HEAD", ok=False)).returncode != 0

    def check_push_guard(self, request: Any, extra_created: Sequence[str] = ()) -> None:
        """Refuse the push (stop or error) if it would touch a protected branch.

        The protected set is the resolved base and the default branch, never the effective base. ``extra_created``
        names branches Sisyphus created without a run-record marker (the pre-work branch).
        """
        protected = {self.opt.base_branch, *([self.opt.default_branch] if self.opt.default_branch else [])}
        created = self.created_branches() | set(extra_created)
        for default in sorted(protected):
            decision = push_guard(request, default, created)
            if decision.allowed:
                continue
            if decision.checkpoint is not None:
                raise _Stop(decision.checkpoint, decision.reason)
            raise OrchestratorError(f"push refused: {decision.reason}")

    async def stage_push(self) -> None:
        with self.rec.stage_scope(PUSH_STAGE):
            await self.push_branch(self.branch, needs_rebase=await self.needs_rebase())

    async def push_branch(self, branch: str, *, needs_rebase: bool, extra_created: Sequence[str] = ()) -> None:
        """Guard, then ``git push origin <branch>``; a non-zero exit stops at C8. The one place the push rules live."""
        request = parse_push_argv(["push", "origin", branch], history_rewrite=False, needs_rebase=needs_rebase)
        self.check_push_guard(request, extra_created=extra_created)
        res = await self.git("push", "origin", branch, ok=False)
        if res.returncode != 0:
            raise _Stop(Checkpoint.C8, f"git push failed (exit {res.returncode}): {_tail(res.stderr)}")

    async def find_or_open_pr(
        self, branch: str, base: str, title_fn: Callable[[], str], body_fn: Callable[[], Awaitable[str]]
    ) -> PullRequest:
        """Reuse the open PR for ``branch`` or open one against ``base``; a host failure stops at C8."""
        if self.gh is None:  # callers skip the pull request steps first; this guards the type
            raise OrchestratorError("no code host configured: cannot open a pull request")
        try:
            pr = await self.gh.find_pr(branch)
            if pr is None:
                pr = await self.gh.open_pr(branch, base, title_fn(), await body_fn())
        except CodeHostError as exc:  # policy: ChangeRequests unsupported or failing -> stop at C8
            raise _Stop(Checkpoint.C8, str(exc)) from exc
        return pr

    # -- PR + gate

    @property
    def has_code_host(self) -> bool:
        """Whether the project declares a code host; when it does not, every pull request step is skipped."""
        return self.gh is not None

    async def pr_number(self) -> int:
        if self.gh is None:
            raise OrchestratorError("no code host configured: there is no pull request number")
        if self.pr is None:
            try:
                self.pr = await self.gh.find_pr(self.branch)
            except CodeHostError as exc:  # policy: ChangeRequests unsupported or failing -> stop at C8
                raise _Stop(Checkpoint.C8, str(exc)) from exc
            if self.pr is None:
                raise OrchestratorError(f"no open PR found for branch {self.branch}")
        return self.pr.number

    async def stage_open_pr(self) -> None:
        with self.rec.stage_scope(OPEN_PR_STAGE):
            # Validate the gate config before any PR exists: a malformed entry must not leave a PR with no gate result.
            self.write_item_config()
            read_build_commands(self.spf)
            read_gate_entries(self.spf)
            if not self.has_code_host:
                await self.gate()
                self.note(NO_CODE_HOST_NOTE)
                return
            self.pr = await self.find_or_open_pr(
                self.branch, self.effective_base, self.build_pr_title, self.build_pr_body
            )
            if self.rec.retries.get(PR_NUMBER_KEY) != self.pr.number:
                self.rec.retries[PR_NUMBER_KEY] = self.pr.number
                self.rec.save()
            await self.gate()

    def build_pr_title(self) -> str:
        """Derive the PR title from the requirements or brief H1; never raises (FR-13).

        Any failure falls back to ``Sisyphus: <item>``. Only local files are read (FR-16).
        """
        try:
            plan_dir = prbody.locate_plan_dir(self.spf, self.repo) or self.plan_dir
            brief = resolve_brief_path(self.config, self.item)
            return prbody.derive_title(brief, plan_dir, self.workspace) or prbody.fallback_title(self.item)
        except Exception:  # title derivation must never stop the run: fall back to the plain title
            return prbody.fallback_title(self.item)

    async def build_pr_body(self) -> str:
        """Assemble the PR description from the workspace artifacts; never raises (FR-12, D-6).

        Any failure removes only the affected section; if assembly itself fails the plain header is used.
        """
        header = prbody.work_item_header(self.item)
        try:
            return await self._assemble_pr_body()
        except Exception:  # assembly must never stop the run: fall back to the header alone
            return with_disclaimer(header, self.config.project.disclaimer)

    async def _assemble_pr_body(self) -> str:
        plan_dir = prbody.locate_plan_dir(self.spf, self.repo) or self.plan_dir
        phase_dir = self.opt.phase_dir or prbody.locate_phase_dir(self.spf, self.repo) or plan_dir / "phases"

        async def run_git(args: Sequence[str]) -> str | None:
            try:
                res = await self.git(*args, ok=False)
            except OSError:
                return None
            return res.stdout if res.returncode == 0 else None

        max_chars = (
            self.gh.max_body_chars if isinstance(self.gh, BodyLimitedPullRequestClient) else prbody.MAX_BODY_CHARS
        )
        if max_chars < prbody.min_viable_chars(self.item, self.config.project.disclaimer):
            logger.warning(
                "PR body limit %d is smaller than the header plus truncation note; the host may reject the body",
                max_chars,
            )
        return await prbody.build_body(
            self.item,
            brief_path=resolve_brief_path(self.config, self.item),
            plan_dir=plan_dir,
            phase_dir=phase_dir,
            base_branch=self.effective_base,
            workspace=self.workspace,
            run_git=run_git,
            refactor_records=_read_refactor_records(self.handoff_dir / REFACTOR_INPUT_FILE),
            refactor_handoff_dir=self.handoff_dir,
            prework_link=await self.prework_link(),
            max_chars=max_chars,
            disclaimer=self.config.project.disclaimer,
        )

    async def prework_link(self) -> str:
        """The feature PR body's one back-link line, or ``""`` when the item is not stacked or the PR cannot be found."""
        gh = self.gh
        if gh is None or self.rec.base_branch != self.prework_branch:
            return ""
        pr = self.prework_pr
        if pr is None:
            try:
                pr = await gh.find_pr(self.prework_branch)
            except CodeHostError:
                return ""
        if pr is None:
            return ""
        return prbody.prework_link_line(pr.url or f"#{pr.number}")

    def note(self, text: str) -> None:
        if text not in self.notes:
            self.notes.append(text)

    async def run_gate_plan(self, plan: Sequence[tuple[Path, str]]) -> bool:
        """Run the commands in order; on the first failure record and note it, skip the rest and return True."""
        for directory, command in plan:
            res = await self.sh(shlex.split(command), directory)
            if res.returncode != 0:
                tail = _tail(res.stderr or res.stdout)
                self.gate_failure = GateFailure(command, directory, res.returncode, tail)
                self.rec.retries[GATE_FAILED_KEY] = 1
                self.rec.save()
                self.note(f"gate command '{command}' failed in {directory} (exit {res.returncode}): {tail}")
                return True
        return False

    async def build_gate_plan(self) -> tuple[list[tuple[Path, str]], str | None]:
        """Return the gate plan for this branch, or the reason there is none; needs no PR.

        ``(plan, None)`` when there is something to run; ``([], reason)`` when the gate is not run, where
        ``reason`` has no PR wording. The method does not note, gate or raise for those cases; a malformed
        config or a failing ``git diff`` still raises :class:`OrchestratorError`.
        """
        self.write_item_config()
        commands = read_build_commands(self.spf)
        entries = read_gate_entries(self.spf)
        if commands is None and entries is None:
            return [], f"no build.commands in {self.spf}"
        changed = (await self.git("diff", "--name-only", f"origin/{self.effective_base}...HEAD")).stdout.split("\n")
        dirs = package_dirs(self.repo, [c for c in changed if c.strip()])
        if not dirs:
            return [], "no changed files to gate"
        plan = gate_plan(self.repo, dirs, commands, entries)
        if not plan:
            root = self.repo.resolve()
            root_untouched = all(d.resolve() != root for d in dirs)
            # O-1 (open decision): with build.commands configured and the root untouched, the empty plan is blamed on
            # build.commands even when entries exist but none applies (mixed case). One-line change: add
            # `and entries is None` to this condition to report the entry reason in the mixed case instead.
            if commands is not None and root_untouched:
                return [], "build.commands runs only at the repo root, which this change did not touch"
            return [], "no [[build.gate]] entry applies to the touched package directories"
        return plan, None

    def write_gate_record_for(self, number: int, head_sha: str) -> bool:
        """Record the SHA for the PR; a write failure is noted and never changes the gate outcome.

        Returns whether the record was written.
        """
        try:
            write_gate_record(self.config.project.repo_slug, number, head_sha)
        except (OSError, ValueError) as exc:
            self.note(f"gate record not written for PR #{number}: {exc}")
            return False
        return True

    async def gate(self) -> None:
        """Run the gate commands in each touched package dir at HEAD; record the first failure.

        ``build.commands`` run only with cwd = the repo root, and only when the root is among the touched package
        directories. ``[[build.gate]]`` entries apply per touched directory, in file order: an entry with
        ``packages`` applies only to a touched directory equal to one of them; an entry without ``packages``
        applies to every touched directory, including a touched root. At the root, the commands run first, then
        the matching entries. When neither source exists, when there are no changed files, or when no command or
        entry applies, note that the gate was not run, write no gate record and return. The plan, and the reason
        there is none, come from
        :meth:`build_gate_plan`. A failing command is recorded in ``gate_failure`` and noted; the remaining commands
        are skipped and nothing is raised, so the run still completes.
        """
        number = await self.pr_number() if self.has_code_host else None
        plan, reason = await self.build_gate_plan()
        if reason is not None:
            self.note(f"gate not run for PR #{number}: {reason}" if number is not None else f"gate not run: {reason}")
            return
        head_sha = await self.rev_parse_head()  # the commit the gate tests; not re-read after the commands run
        if await self.run_gate_plan(plan):
            return
        self.gated = True
        if number is not None:  # no pull request means no number to key the gate record
            self.write_gate_record_for(number, head_sha)
        if self.rec.retries.get(GATE_FAILED_KEY):
            self.rec.retries[GATE_FAILED_KEY] = 0
            self.rec.save()


async def run_item(
    item: str,
    config: SisyphusConfig,
    options: OrchestratorOptions,
    *,
    agent_runner: AgentRunner,
    subprocess_runner: SubprocessRunner,
    pr_client: PullRequestClient | None = None,
    label_remover: LabelRemover | None = None,
    clock: Callable[[], float] = time.monotonic,
    today: datetime | None = None,
    write_digest_file: bool = True,
    lock_held: bool = False,
    fetch_ticket: HostTicketFetcher | None = None,
    runner_factory: Callable[[str], AgentRunner] | None = None,
) -> RunResult:
    """Run one work item through the stages, stopping at the first checkpoint.

    Takes the per-clone lock for the whole run (``LockHeld`` propagates before any state is
    touched) unless ``lock_held=True``, which means the caller (a CLI command) already holds
    ``clone_lock(repo_dir, options.lock_dir)`` for the invocation; flock is not re-entrant, so
    locking again would contend with the caller. Writes the digest even when a stage raises; a digest failure raises
    ``DigestWriteError`` (chained to the stage error if any). ``write_digest_file=False`` lets a
    multi-item caller aggregate ``RunResult.record`` and ``RunResult.report`` into one digest.
    Unexpected failures (agent runner errors, ``RunRecordError``, ``IntakeError``,
    :class:`OrchestratorError`) propagate and leave the stage in progress.
    """
    if not config.project.repo_dir:
        raise OrchestratorError("[project].repo_dir is not set")
    with nullcontext() if lock_held else clone_lock(config.project.repo_dir, options.lock_dir):
        run = _Run(
            item,
            config,
            options,
            agent_runner,
            subprocess_runner,
            pr_client,
            clock,
            label_remover,
            fetch_ticket,
            runner_factory,
        )
        error: BaseException | None = None
        checkpoint: Checkpoint | None = None
        try:
            checkpoint = await run.execute()
            if checkpoint is None:
                await run.cleanup_branch()
                await run.remove_pick_label()
        except Exception as exc:
            error = exc
            run.record_error(exc)
        report = _report(run)
        digest_path: Path | None = None
        if write_digest_file:
            try:
                digest_path = write_digest([run.rec], config, report, today)
            except Exception as exc:
                if error is None:
                    raise
                raise exc from error
        if error is not None:
            raise error
        return RunResult(
            item=item,
            checkpoint=checkpoint,
            detail=run.stop.detail if run.stop else "",
            stages_run=tuple(run.done_stages),
            stages_skipped=tuple(run.skipped),
            branch=run.branch,
            pr=run.pr,
            digest_path=digest_path,
            record=run.rec,
            report=report,
        )


def _gate_evidence(run: _Run) -> str:
    return gate_evidence(run.gate_failure, run.rec.retries.get(GATE_FAILED_KEY), run.gated)


def _report(run: _Run) -> DigestReport:
    needs: tuple[NeedsYou, ...] = ()
    limits: tuple[str, ...] = ()
    # Checkpoint stops are rendered by the CLI (which owns the presentation step); only error stops are reported here.
    if run.stop_rec is not None and run.stop_rec.checkpoint is None:
        needs = (needs_from_stop(run.stop_rec),)
    if run.stop is not None and run.stop.checkpoint is Checkpoint.C6:
        limits = (f"{run.item}: {run.stop.detail}",)
    done: tuple[DoneEntry, ...] = ()
    if run.pr is not None:
        evidence = [run.pr.url or f"PR #{run.pr.number}", f"branch {run.branch}"]
        evidence.append(_gate_evidence(run))
        if run.cleanup_done:
            evidence.append(run.cleanup_done)
        done = (DoneEntry(f"{run.item}: draft PR #{run.pr.number} opened", tuple(evidence)),)
    elif run.gh is None and run.settled() and not run.was_abandoned:
        evidence = [f"branch {run.branch}", _gate_evidence(run)]
        if run.cleanup_done:
            evidence.append(run.cleanup_done)
        done = (DoneEntry(f"{run.item}: {NO_PR_DONE}", tuple(evidence)),)
    elif run.cleanup_done:
        done = (DoneEntry(f"{run.item}: local branch removed", (run.cleanup_done,)),)
    deviations = list(run.notes)
    if run.gate_failure is None and run.rec.retries.get(GATE_FAILED_KEY) and not run.gated:
        deviations.append(f"{run.item}: gate failed in an earlier run and was not rerun")
    return DigestReport(
        needs_you=needs,
        done=done,
        deviations=tuple(deviations),
        limits_hit=limits,
        timings=tuple(run.timings),
    )
