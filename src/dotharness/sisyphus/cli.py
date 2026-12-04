"""Single-shot ``sisyphus`` CLI (D-17): ``sisyphus run`` and ``sisyphus intake``.

One invocation, one config, no daemon. ``run`` takes the per-clone lock non-blockingly once, holds it for the whole invocation, skips picking
when an earlier Sisyphus PR still awaits review, otherwise picks up to ``max_tickets_per_run`` items,
runs each through the orchestrator and writes one merged digest. Credentials come only from the
inherited environment and ``[source.host].token_cmd``.

Everything external is built by a services factory (``app invoked with obj=factory`` in tests), so no test runs a
real agent, any code host CLI (for example ``gh``), ``git push`` or the harness. The harness is reached only through the orchestrator's
subprocess calls; this module never imports it.

Exit codes: 0 for success, nothing to do, lock held, or a run stopped at a checkpoint (its digest is
written, the checkpoint is in the Needs-you section); 1 for an unhandled error, a config error or a
digest that cannot be written (message on stderr).
"""

# ruff: noqa: TRY003
from __future__ import annotations

import asyncio
import os
import shlex
import shutil
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, NoReturn

import typer

from dotharness.ai_backend import launch
from dotharness.cli_common import fail
from dotharness.code_host import Capability, CodeHost, ConfigurationError
from dotharness.code_host.declarations import REMOVE_LABEL
from dotharness.code_host.errors import (
    AuthenticationError,
    CodeHostError,
    CodeHostTimeoutError,
    TokenCommandError,
)
from dotharness.code_host.factory import HostSelection, create_code_host
from dotharness.sisyphus import doctor
from dotharness.sisyphus.agent import Launcher, make_agent_runner
from dotharness.sisyphus.archive import archive_item, check_archive_dir, resolve_archive_dir
from dotharness.sisyphus.cleanup import PrInfo
from dotharness.sisyphus.cli_rules import (  # noqa: F401  (BASE_SOURCE_* stay importable from here)
    BASE_SOURCE_CONFIG,
    BASE_SOURCE_FALLBACK,
    BASE_SOURCE_FLAG,
    BASE_SOURCE_HOST,
    DEFAULT_BASE_BRANCH,
    _awaiting,
    _merge,
    _present_failure,
    _resolve_base,
    _resume_command,
    _resume_template,
    _summarise,
    _token_config_error,
)
from dotharness.sisyphus.cli_status_rules import _auto_resume_how, _format_need_lines
from dotharness.sisyphus.config import (
    ConfigError,
    SisyphusConfig,
    WorkItemSource,
    load_config,
)
from dotharness.sisyphus.config import uses_host_items as _uses_host_items
from dotharness.sisyphus.digest import (
    DigestReport,
    DigestWriteError,
    NeedsYou,
    describe_reset,
    indent_block,
    needs_from_record,
    needs_from_stop,
    write_digest,
)
from dotharness.sisyphus.hostticket import HostTicketError, HostTicketFetcher, make_ticket_fetcher, normalise_host_ref
from dotharness.sisyphus.intake import AgentRunner, run_intake
from dotharness.sisyphus.lock import LockHeld, clone_lock
from dotharness.sisyphus.orchestrator import (
    PR_NUMBER_KEY,
    OrchestratorOptions,
    PullRequest,
    PullRequestClient,
    RunResult,
    SubprocessRunner,
    default_subprocess_runner,
    run_item,
)
from dotharness.sisyphus.pick import (
    Candidate,
    FileTracker,
    HostIssueTracker,
    HostLabelRemover,
    HostPullRequestLookup,
    HostRepository,
    LabelRemover,
    LinearTracker,
    PickError,
    PullRequestLookup,
    TrackerClient,
    label_removal_number,
    pick_items,
)
from dotharness.sisyphus.present import present_stops
from dotharness.sisyphus.rails import LimitTracker
from dotharness.sisyphus.resume import (
    AUTO_RETRY_KEY,
    cleared,
    is_parked,
    is_stopped,
    iter_records,
    list_waiting,
    reset_stage_retries,
)
from dotharness.sisyphus.runrecord import STAGE_IN_PROGRESS, RunRecord, record_path
from dotharness.sisyphus.settled import is_settled
from dotharness.sisyphus.stages import INTAKE_STAGE, STAGE_ORDER
from dotharness.sisyphus.stoprecord import (
    CLEARS_BY,
    StopRecord,
    build_abandoned_record,
    build_stop_record,
    clear_stop_record,
    is_abandoned,
    read_stop_record,
    read_stop_text,
    stop_record_path,
    write_stop_record,
    write_stop_text,
)
from dotharness.sisyphus.subproc import CommandFailed

# ------------------------------------------------------------- real services


def create_host(config: SisyphusConfig, repo_dir: Path) -> tuple[CodeHost, str | None]:
    """Build the code host for ``config`` and resolve its credential eagerly; ``None`` token when no command is set.

    Raises :class:`ConfigError` for an unknown host, bad options, or a failing token command.
    """
    source = config.source.host
    token_cmd = source.token_cmd if source and source.token_cmd else None
    selection = HostSelection(
        setting="[source.host] name",
        name=source.name if source else None,
        options=source.options if source else {},
        token_cmd=token_cmd,
        working_directory=repo_dir,
        disclaimer=config.project.disclaimer,
    )
    try:
        host = create_code_host(selection)
    except ConfigurationError as exc:
        raise ConfigError(str(exc)) from None
    if token_cmd is None:
        return host, None
    try:
        credential = asyncio.run(host.session.credential())
    except TokenCommandError as exc:
        raise _token_config_error(exc) from None
    except CodeHostTimeoutError:
        raise ConfigError("[source.host] token_cmd timed out") from None
    except AuthenticationError:
        raise ConfigError("[source.host] token_cmd failed or printed no token") from None
    return host, credential.token


class HostPullRequestClient:
    """:class:`PullRequestClient` over ``ChangeRequests`` and one lazily resolved repository.

    Policy (ChangeRequests unsupported): ``find_pr`` and ``open_pr`` raise :class:`CodeHostError`, which the
    orchestrator maps to a C8 stop; ``pr_state`` raises too and branch cleanup degrades (branch kept with a note).
    """

    def __init__(self, repo: HostRepository) -> None:
        self.repo = repo

    @property
    def max_body_chars(self) -> int:
        """The host's declared change-request body limit, as is (no validation, clamping or cap)."""
        return self.repo.host.declaration.limits.max_change_request_body_chars

    async def find_pr(self, branch: str) -> PullRequest | None:
        found = await self.repo.host.change_requests.find_by_branch(await self.repo.ref(), branch)
        return PullRequest(found[0].number, found[0].url) if found else None

    async def pr_state(self, ref: str) -> PrInfo | None:
        """State and head SHA, any state: by number when ``ref`` is all digits, else the newest PR for the branch."""
        crs = self.repo.host.change_requests
        repo = await self.repo.ref()
        if ref.isdigit():
            found = [await crs.get(repo, int(ref))]
        else:
            found = list(await crs.find_by_branch(repo, ref, state=None))
        return PrInfo(found[0].number, found[0].state.name, found[0].head_revision) if found else None

    async def open_pr(self, branch: str, base: str, title: str, body: str) -> PullRequest:
        created = await self.repo.host.change_requests.create_draft(
            await self.repo.ref(), head=branch, base=base, title=title, body=body
        )
        return PullRequest(created.number, created.url)


@dataclass
class Services:
    """Everything ``run`` and ``intake`` touch outside the process. Tests build fakes of these."""

    tracker: TrackerClient
    agent_runner: AgentRunner
    # `None` for both means no code host (`[project] code_host = false`): no PR lookup and no PR client.
    lookup: PullRequestLookup | None = None
    pr_client: PullRequestClient | None = None
    subprocess_runner: SubprocessRunner = default_subprocess_runner
    clock: Callable[[], float] = time.monotonic
    lock_dir: Path | None = None
    today: datetime | None = None
    now: Callable[[], datetime] = lambda: datetime.now(UTC)
    repo_info: Callable[[], Awaitable[str | None]] | None = field(default=None)
    # `status --check-prs`: PR number -> state (OPEN, MERGED, CLOSED); raises CodeHostError when it cannot be read.
    pr_state: Callable[[int], Awaitable[str]] | None = None
    # Removes the pick label from a settled issue in the code host's issue tracker; `None` means no removal is available.
    label_remover: LabelRemover | None = None
    # Launcher for the stop-text presentation call (returns the RunResult, unlike `agent_runner`); tests pass a fake.
    present_launcher: Launcher = launch
    # Fetches a host-backed work item's rendered ticket text for intake; `None` for linear/file trackers and no code host.
    fetch_ticket: HostTicketFetcher | None = None
    # Per-phase runner factory: phase name -> runner. When set it serves every agent phase; when `None` the single
    # `agent_runner` does (injected single runners in tests keep meaning "used for every phase").
    runner_factory: RunnerFactory | None = None
    # `doctor` only: executable lookup and environment, injectable so checks never read the real machine in tests.
    which: Callable[[str], str | None] = shutil.which
    env: Mapping[str, str] = field(default_factory=lambda: os.environ)
    # `doctor` only: builds the code host (and runs `token_cmd`) once; `None` means doctor has no host to probe.
    host_factory: Callable[[SisyphusConfig, Path], CodeHost] | None = None


ServicesFactory = Callable[[SisyphusConfig], Services]


RunnerFactory = Callable[[str], AgentRunner]


async def _no_backend(_prompt: str) -> None:
    raise ConfigError("[agent] backend is not set")


def _require_work_items(host: CodeHost, work_item: WorkItemSource | None) -> None:
    """Policy (WorkItems unsupported, host-backed items): stop at startup, before any host call."""
    if _uses_host_items(work_item) and Capability.WORK_ITEMS not in host.declaration.capabilities:
        origin = (
            "no [source.work_item] (defaults to the host tracker)"
            if work_item is None
            else f'[source.work_item] kind = "{work_item.spelling}"'
        )
        raise ConfigurationError(
            f"{origin} needs a code host with the WorkItems capability, which the configured host does not declare"
        )


def _resolve_label_remover(
    host: CodeHost, work_item: WorkItemSource | None, repo: HostRepository
) -> LabelRemover | None:
    """The pick-label remover, or ``None`` when the host declares ``WorkItems.remove_label`` unsupported.

    ``None`` makes both removal call sites (finish and ``abandon``) skip silently. An absent
    ``remove_label_when_settled`` is then simply off; an explicit ``true`` is off too, with one startup warning.
    """
    if work_item is not None and _uses_host_items(work_item) and not host.declaration.supports_operation(REMOVE_LABEL):
        if work_item.remove_label_when_settled is True:
            typer.echo(
                "warning: remove_label_when_settled = true has no effect: the configured code host cannot remove "
                "a label from a work item, so the key is treated as false and pick labels are left in place",
                err=True,
            )
        return None
    return HostLabelRemover(repo)


def _make_runner(config: SisyphusConfig, repo_dir: Path) -> AgentRunner:
    if config.agent.backend:
        return make_agent_runner(
            config.agent.backend,
            repo_dir,
            timeout_minutes=config.limits.max_run_minutes,
            target_language=config.target_language,
        )
    return _no_backend


def _make_runner_factory(config: SisyphusConfig, repo_dir: Path) -> RunnerFactory:
    """Runner factory: resolves a phase with ``resolve_phase`` and builds that phase's runner (no fallback, D-4).

    ``[agent] backend`` stays required: when it is unset and the phase names no backend of its own, the runner raises
    the same ``[agent] backend is not set`` error as ``_make_runner``.
    """

    def factory(phase: str) -> AgentRunner:
        resolution = config.agent.resolve(phase)
        if resolution is None:
            return _no_backend
        return make_agent_runner(
            resolution.backend.value,
            repo_dir,
            timeout_minutes=config.limits.max_run_minutes,
            phase=phase,
            model=resolution.model,
            target_language=config.target_language,
        )

    return factory


def _non_host_tracker(work_item: WorkItemSource | None) -> TrackerClient | None:
    """The Linear or file tracker for ``work_item``, or ``None`` when the items are host-backed (or unconfigured)."""
    if work_item is not None and work_item.kind == "linear":
        return LinearTracker(os.environ.get("LINEAR_API_KEY", ""))
    if work_item is not None and work_item.kind == "file":
        return FileTracker()
    return None


def _host_free_services(config: SisyphusConfig, repo_dir: Path) -> Services:
    """``code_host = false``: Linear or file tracker and the agent runner; no host call of any kind."""
    tracker = _non_host_tracker(config.source.work_item)
    if tracker is None:  # config load rejects this combination; guard against hand-built configs
        raise ConfigError('[project] code_host = false needs [source.work_item] kind = "linear" or "file"')
    return Services(
        tracker=tracker,
        agent_runner=_make_runner(config, repo_dir),
        runner_factory=_make_runner_factory(config, repo_dir),
    )


def doctor_host(config: SisyphusConfig, repo_dir: Path) -> CodeHost:
    """The host for `doctor`: ``create_host`` plus the WorkItems capability gate that ``run`` applies at startup."""
    host, _token = create_host(config, repo_dir)
    _require_work_items(host, config.source.work_item)
    return host


def doctor_services(config: SisyphusConfig) -> Services:
    """Services for `doctor`: no host is built here, so a failing `token_cmd` is a check result, not a startup abort."""
    return Services(
        tracker=FileTracker(),  # unused by doctor; never a Linear tracker, which would demand LINEAR_API_KEY
        agent_runner=_no_backend,
        host_factory=doctor_host,
    )


def default_services(config: SisyphusConfig) -> Services:
    """Real services for ``config``: the code host, Linear, the configured agent backend and ``git``."""
    repo_dir = Path(config.project.repo_dir or ".").expanduser()
    if config.project.no_code_host:
        return _host_free_services(config, repo_dir)
    host, _token = create_host(config, repo_dir)
    work_item = config.source.work_item
    _require_work_items(host, work_item)
    repo = HostRepository(host)
    label_remover = _resolve_label_remover(host, work_item, repo)
    # host-backed exactly when _uses_host_items(work_item)
    tracker = _non_host_tracker(work_item) or HostIssueTracker(repo)
    runner = _make_runner(config, repo_dir)

    async def repo_info() -> str | None:
        """The repository default branch, or ``None`` if it cannot be read (policy: Repository failure degrades)."""
        try:
            return await host.repository.default_branch(await repo.ref())
        except CodeHostError:
            return None

    async def pr_state(number: int) -> str:
        """Policy (ChangeRequests unsupported): raises; ``status --check-prs`` warns on stderr and shows the item."""
        return (await host.change_requests.state(await repo.ref(), number)).name

    return Services(
        tracker=tracker,
        lookup=HostPullRequestLookup(repo),
        pr_client=HostPullRequestClient(repo),
        agent_runner=runner,
        runner_factory=_make_runner_factory(config, repo_dir),
        repo_info=repo_info,
        pr_state=pr_state,
        label_remover=label_remover,
        fetch_ticket=(
            make_ticket_fetcher(repo, host.work_items, host.discussion) if _uses_host_items(work_item) else None
        ),
    )


# --------------------------------------------------------------------- helpers


def _load(config_path: str | Path) -> SisyphusConfig:
    try:
        return load_config(config_path)
    except ConfigError as exc:
        fail(f"config error: {exc}")


def _require(config: SisyphusConfig, *keys: str) -> None:
    for key in keys:
        if not getattr(config.project, key):
            fail(f"config error: [project] {key} is required")


def _services(factory: ServicesFactory | None, config: SisyphusConfig) -> Services:
    """Build services (an injected factory is called as-is)."""
    try:
        if factory is not None:
            return factory(config)
        return default_services(config)
    except (ConfigError, PickError, ConfigurationError) as exc:
        fail(f"config error: {exc}")


async def _resolve_options(
    config: SisyphusConfig, services: Services, base: str | None, config_path: str | Path = ""
) -> OrchestratorOptions:
    default_branch = await services.repo_info() if services.repo_info else None
    base, source = _resolve_base(base, config.project.base_branch, default_branch)
    return OrchestratorOptions(
        base_branch=base,
        default_branch=default_branch,
        base_source=source,
        lock_dir=services.lock_dir,
        resume_command=_resume_template(config_path, base) if config_path else None,
    )


# ------------------------------------------------------------------------ CLI


app = typer.Typer(
    name="sisyphus",
    help="Sisyphus: single-shot autonomous development run (cron or launchd friendly).",
    add_completion=False,
    no_args_is_help=True,
    rich_markup_mode=None,
    pretty_exceptions_enable=False,
)
cli = app  # alias kept for dotharness.cli (``from dotharness.sisyphus.cli import cli as sisyphus``)

ConfigOption = Annotated[Path, typer.Option("--config", dir_okay=False, help=".sisyphus.toml path.")]
BaseOption = Annotated[
    str | None,
    typer.Option(
        "--base",
        help=(
            "PR base branch (default: [project].base_branch, else the repository default branch "
            f"from the code host, else {DEFAULT_BASE_BRANCH!r})."
        ),
    ),
]


def _canonical_ref(config: SisyphusConfig, ref: str, *, lenient: bool = False) -> str:
    """The canonical item reference for a ref-taking command; an invalid host ref exits 1 (``lenient``: kept as typed).

    ``abandon`` is lenient so a record written under a non-canonical ref by an earlier version can still be abandoned.
    """
    try:
        return normalise_host_ref(config, ref)
    except HostTicketError as exc:
        if lenient:
            return ref
        fail(str(exc))


RefArgument = Annotated[str, typer.Argument(metavar="WORK_ITEM_REF")]


@dataclass
class _RunState:
    """What one ``run`` invocation has seen so far; rendered into the single merged digest."""

    results: list[RunResult] = field(default_factory=list)
    records: list[RunRecord] = field(default_factory=list)
    needs: list[NeedsYou] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    limits_hit: list[str] = field(default_factory=list)
    # Combined decision: rewrite checkpoint stop messages through the backend (off with `--raw` or the config switch).
    present: bool = True

    @property
    def has_content(self) -> bool:
        return bool(self.results or self.records or self.needs or self.notes or self.limits_hit)


def _waiting_need(rec: RunRecord) -> NeedsYou | None:
    need = needs_from_record(rec, read_stop_text(rec.path) or "")
    if need is None:
        return None
    return NeedsYou(
        need.item,
        need.checkpoint,
        f"Awaiting you. {need.question}",
        need.action,
        need.resume,
        need.text,
        need.record,
    )


def _parked_needs(config: SisyphusConfig, state: _RunState, config_path: str | Path) -> None:
    """Add one 'Needs you' entry per parked record (clean intake, never continued); reads only, mutates nothing."""
    assert config.project.workspace_dir  # noqa: S101
    workspace = Path(config.project.workspace_dir).expanduser()
    for rec in iter_records(workspace):
        if is_parked(rec, read_stop_record(rec.path)):
            state.needs.append(
                NeedsYou(
                    rec.item,
                    "",
                    "Waiting to be continued after a clean intake.",
                    resume=_resume_command(config_path, rec.item),
                )
            )


def _resume_phase(config: SisyphusConfig, services: Services, state: _RunState, limit: int) -> list[Candidate]:
    """Stopped items whose blocker is cleared, oldest first, up to ``limit``; the rest are listed as awaiting you."""
    assert config.project.workspace_dir  # noqa: S101
    workspace = Path(config.project.workspace_dir).expanduser()
    now = services.now()
    ready: list[Candidate] = []
    for rec, stop in list_waiting(workspace):
        if not cleared(rec, stop, config, now):
            need = _waiting_need(rec)
            if need:
                state.needs.append(need)
        elif len(ready) >= limit:
            state.notes.append(f"{rec.item}: blocker cleared; resumes on a later run (max_tickets_per_run reached)")
        else:
            if CLEARS_BY.get(rec.checkpoint) == "retry":
                rec.increment_retry(AUTO_RETRY_KEY)
            ready.append(Candidate(rec.item))
    return ready


async def _pick_phase(config: SisyphusConfig, services: Services, state: _RunState) -> list[Candidate]:
    """Auto-resume cleared items, then pick new ones. The caller holds the clone lock.

    Items waiting at a checkpoint never stop picking. Resumed and new items share ``max_tickets_per_run``.
    """
    assert config.project.workspace_dir  # noqa: S101
    workspace = Path(config.project.workspace_dir).expanduser()
    limit = config.limits.max_tickets_per_run
    resumed = _resume_phase(config, services, state, limit)
    new = await pick_items(
        config.source.work_item,
        services.tracker,
        services.lookup,
        workspace_dir=workspace,
        archive_dir=resolve_archive_dir(config.archive.dir, config.project.workspace_dir),
        limit=limit - len(resumed),
    )
    return [*resumed, *new]


async def _run_one(
    cand: Candidate, config: SisyphusConfig, services: Services, options: OrchestratorOptions, state: _RunState
) -> None:
    assert config.project.workspace_dir  # noqa: S101
    try:
        result = await run_item(
            cand.ref,
            config,
            options,
            agent_runner=services.agent_runner,
            runner_factory=services.runner_factory,
            subprocess_runner=services.subprocess_runner,
            pr_client=services.pr_client,
            label_remover=services.label_remover,
            clock=services.clock,
            today=services.today,
            write_digest_file=False,
            lock_held=True,
            fetch_ticket=services.fetch_ticket,
        )
    except Exception as exc:
        workspace = Path(config.project.workspace_dir).expanduser()
        if record_path(workspace, cand.ref).exists():
            state.records.append(RunRecord.open(workspace, cand.ref))
        state.notes.append(f"{cand.ref}: run failed: {exc}")
        raise
    state.results.append(result)
    state.records.append(result.record)
    if result.checkpoint is None:
        typer.echo(_summarise(result))  # stop lines print at the end of the invocation, after the presentation step


async def _run_phase(
    picked: Sequence[Candidate],
    config: SisyphusConfig,
    services: Services,
    base: str | None,
    state: _RunState,
    config_path: str | Path = "",
) -> None:
    """Run each picked item (the caller holds the clone lock, so ``run_item`` is told not to), honouring max_run_minutes."""
    if not picked:
        return
    if not config.agent.backend:
        fail("config error: [agent] backend is not set")
    options = await _resolve_options(config, services, base, config_path)
    tracker = LimitTracker(config.limits, services.clock)
    for cand in picked:
        if "max_run_minutes" in tracker.status().reached:
            state.limits_hit.append(
                f"max_run_minutes ({config.limits.max_run_minutes}) reached before starting {cand.ref}"
            )
            return
        tracker.record_ticket()
        await _run_one(cand, config, services, options, state)


def _stopped_records(state: _RunState) -> list[StopRecord]:
    """Stop records of the items that stopped at a checkpoint in this invocation."""
    records: list[StopRecord] = []
    for result in state.results:
        if result.checkpoint is None:
            continue
        stop = read_stop_record(result.record.path)
        if stop is not None and not stop.abandoned and stop.checkpoint is not None:
            records.append(stop)
    return records


async def _present_step(config: SisyphusConfig, services: Services, state: _RunState) -> None:
    """Restructure the stop texts of this invocation (one backend call) and write ``<enc>.stopped.md`` for each.

    Touches only workspace files and the backend. Never raises (except ``typer.Exit``) and never changes the stop.
    """
    if not state.present:
        return
    records = _stopped_records(state)
    if not records:
        return
    # an unset tool-level backend stays unset (present_stops then reports it) unless the phase names its own
    resolution = config.agent.resolve("presentation")
    result = await present_stops(
        records,
        backend=None if resolution is None else resolution.backend.value,
        model=None if resolution is None else resolution.model,
        launcher=services.present_launcher,
        timeout_minutes=config.limits.presentation_timeout_minutes,
        target_language=config.target_language,
    )
    paths = {r.item: r.record.path for r in state.results}
    for item, text in result.texts.items():
        try:
            write_stop_text(paths[item], text)
        except OSError as exc:
            typer.echo(f"warning: cannot write stop text for {item}: {exc}", err=True)
    # a failed call already printed its own stderr line in present_stops; only a guard rejection is reported here
    line = None if result.failure else _present_failure(result)
    if line:
        typer.echo(line, err=True)


def _echo_stops(state: _RunState) -> None:
    """Print one line per checkpoint stop: the restructured text when it exists on disk, else the raw summary."""
    for result in state.results:
        if result.checkpoint is None:
            continue
        text = read_stop_text(result.record.path)
        if text and text.strip():
            head = f"{result.item}: stopped at {result.checkpoint.value}:"
            typer.echo("\n".join([head, *indent_block(text, 2)]))
        else:
            typer.echo(_summarise(result))


def _write_digest(config: SisyphusConfig, services: Services, state: _RunState) -> DigestWriteError | None:
    # The orchestrator reports error stops only; each checkpoint stop gets exactly one entry here, with its text.
    paths = {r.item: r.record.path for r in state.results}
    stop_needs = tuple(
        needs_from_stop(stop, read_stop_text(paths[stop.item]) or "", str(stop_record_path(paths[stop.item])))
        for stop in _stopped_records(state)
    )
    report = _merge(
        [r.report for r in state.results],
        DigestReport(
            needs_you=(*stop_needs, *state.needs), deviations=tuple(state.notes), limits_hit=tuple(state.limits_hit)
        ),
    )
    try:
        path = write_digest(state.records, config, report, services.today)
    except DigestWriteError as exc:
        typer.echo(f"error: {exc}", err=True)
        return exc
    if state.results or state.needs:
        typer.echo(f"digest: {path}")
    return None


async def _phase_and_digest(
    config: SisyphusConfig, services: Services, state: _RunState, phase: Callable[[], Awaitable[None]]
) -> tuple[Exception | None, DigestWriteError | None]:
    """Run ``phase`` (an error is noted, not raised), then attempt the digest; returns both outcomes."""
    error: Exception | None = None
    try:
        await phase()
    except Exception as exc:
        error = exc
        if not state.notes and not isinstance(exc, typer.Exit):  # a typer.Exit already printed its message
            state.notes.append(f"run failed: {exc}")
    try:
        await _present_step(config, services, state)
    except typer.Exit:
        raise
    except Exception as exc:  # the stop is already written; a failed step only means raw text
        typer.echo(f"presentation failed: {type(exc).__name__}; showing raw stop text", err=True)
    _echo_stops(state)
    return error, _write_digest(config, services, state) if state.has_content else None


def _doctor_hint(config_path: str | Path) -> str:
    """The one-line pointer to ``doctor`` printed after an error that comes from a failed subprocess."""
    return f"hint: run 'sisyphus doctor --config {config_path}' to check your setup"


def _fail_with_hint(error: Exception, config_path: str | Path | None) -> NoReturn:
    """``fail(str(error))``; a ``CommandFailed`` error is followed by the doctor hint on stderr (once)."""
    try:
        fail(str(error))
    except typer.Exit:
        if config_path is not None and isinstance(error, CommandFailed):
            typer.echo(_doctor_hint(config_path), err=True)
        raise


async def _run_locked(
    config: SisyphusConfig,
    services: Services,
    state: _RunState,
    phase: Callable[[], Awaitable[None]],
    prepare: Callable[[], None] | None = None,
    hint_config: str | Path | None = None,
) -> None:
    """Shared skeleton of ``run`` and ``resume``: one lock, ``prepare`` (errors propagate), ``phase``, digest, exit code.

    A lock held elsewhere exits 0 quietly. An error in ``phase`` is noted, the digest is still attempted, then the
    error maps to exit 1; a failed digest write alone also exits 1.
    """
    assert config.project.repo_dir  # noqa: S101
    try:
        with clone_lock(config.project.repo_dir, services.lock_dir):
            if prepare is not None:
                prepare()
            error, digest_error = await _phase_and_digest(config, services, state, phase)
    except LockHeld:
        return
    if isinstance(error, typer.Exit):
        raise error
    if error is not None:
        _fail_with_hint(error, hint_config)
    if digest_error is not None:
        raise typer.Exit(1)


RawOption = Annotated[
    bool,
    typer.Option(
        "--raw",
        help="Show stop messages as written; make no presentation call and write no .stopped.md for this invocation.",
    ),
]


def present_enabled(config: SisyphusConfig, raw: bool) -> bool:
    """The one decision later wiring reads: present stops unless ``--raw`` or ``[presentation] present_stops = false``."""
    return config.presentation.present_stops and not raw


@app.command("run")
def run_command(ctx: typer.Context, config_path: ConfigOption, base: BaseOption = None, raw: RawOption = False) -> None:
    """Resume cleared stopped items, pick new ones (together at most max_tickets_per_run), run, write one digest."""
    factory: ServicesFactory | None = ctx.obj
    config = _load(config_path)
    _require(config, "repo_dir", "workspace_dir")
    assert config.project.repo_dir  # noqa: S101
    services = _services(factory, config)
    state = _RunState(present=present_enabled(config, raw))

    async def phase() -> None:
        _parked_needs(config, state, config_path)  # before picking: listed even if the pick fails
        picked = await _pick_phase(config, services, state)
        await _run_phase(picked, config, services, base, state, config_path)

    # One non-blocking lock for the whole invocation: pick, every item, digest.
    asyncio.run(_run_locked(config, services, state, phase, hint_config=config_path))


@app.command("doctor")
def doctor_command(ctx: typer.Context, config_path: ConfigOption, base: BaseOption = None) -> None:
    """Read-only preflight: run the registered checks and print one line each plus a summary. Exit 1 on any FAIL."""
    factory: ServicesFactory | None = ctx.obj
    try:
        config = load_config(config_path)
    except ConfigError as exc:
        # The only early end: a single FAIL line, no summary (D-A), no other check, no lock probe.
        failed = doctor.Check(
            "Config",
            "Config loads",
            "fail",
            str(exc),
            f"fix the section and key named above in {config_path}",
        )
        typer.echo(doctor.format_line(failed))
        raise typer.Exit(1) from None
    _require(config, "repo_dir")
    assert config.project.repo_dir  # noqa: S101
    services = _services(factory, config) if factory is not None else doctor_services(config)
    # Momentary non-blocking acquire and release (D-B): a free lock stays free, a held one refuses without blocking.
    try:
        with clone_lock(config.project.repo_dir, services.lock_dir):
            # Intentionally empty: acquiring and releasing the lock is the whole check.
            pass
    except LockHeld as exc:
        fail(f"doctor: another run holds the clone lock, no checks run ({exc})")
    check_ctx = doctor.CheckContext(config=config, config_path=Path(config_path), services=services, base=base)
    checks = doctor.run_checks(doctor.bind_context(check_ctx))
    typer.echo(doctor.format_report(checks))
    raise typer.Exit(doctor.exit_code(checks))


@app.command("intake")
def intake_command(ctx: typer.Context, work_item_ref: RefArgument, config_path: ConfigOption) -> None:
    """Draft the brief for WORK_ITEM_REF (intake stage only) and report any open decisions."""
    factory: ServicesFactory | None = ctx.obj
    config = _load(config_path)
    _require(config, "repo_dir", "workspace_dir", "brief_path_template")
    assert config.project.repo_dir and config.project.workspace_dir  # noqa: S101
    work_item_ref = _canonical_ref(config, work_item_ref)
    services = _services(factory, config)
    if not config.agent.backend and factory is None:
        fail("config error: [agent] backend is not set")
    try:
        intake_runner = services.runner_factory(INTAKE_STAGE) if services.runner_factory else services.agent_runner
        with clone_lock(config.project.repo_dir, services.lock_dir):
            record = RunRecord.open(Path(config.project.workspace_dir).expanduser(), work_item_ref)
            result = asyncio.run(
                run_intake(work_item_ref, config, intake_runner, record=record, fetch_ticket=services.fetch_ticket)
            )
    except LockHeld:
        return
    except Exception as exc:
        _fail_with_hint(exc, config_path)
    rec_path = record_path(Path(config.project.workspace_dir).expanduser(), work_item_ref)
    if result.blocked:
        texts = tuple(f"{d.number}. {d.text}" for d in result.open_decisions)
        write_stop_record(
            rec_path,
            build_stop_record(
                work_item_ref,
                checkpoint="C1",
                stage=INTAKE_STAGE,
                stage_status="complete",
                detail=f"open decisions in {result.brief_path}: " + "; ".join(texts),
                resume_command=_resume_command(config_path, work_item_ref),
                questions=texts,
                brief_path=str(result.brief_path),
            ),
        )
    else:
        clear_stop_record(rec_path)
    typer.echo(f"brief: {result.brief_path}")
    for decision in result.open_decisions:
        typer.echo(f"open decision (C1): {decision}")
    if not result.blocked:
        parked = RunRecord.open(Path(config.project.workspace_dir).expanduser(), work_item_ref)
        if is_parked(parked, read_stop_record(rec_path)):
            typer.echo(f"next: {_resume_command(config_path, work_item_ref)}")


def _check_resumable(rec: RunRecord, again: bool) -> None:
    """Exit 1 unless ``rec`` is stopped, parked after a clean intake, or (with ``--again``) abandoned; the abandoned mark is then cleared."""
    stop = read_stop_record(rec.path)
    if is_abandoned(stop):
        if not again:
            fail(
                f"{rec.item} is abandoned; run `sisyphus resume {shlex.quote(rec.item)} --config <config> --again` "
                "to re-enable it"
            )
        clear_stop_record(rec.path)
    elif again:
        fail(f"{rec.item} is not abandoned; --again only re-enables an abandoned item")
    elif not is_stopped(rec, stop) and not is_parked(rec, stop):
        fail(f"{rec.item} is not stopped (stage {rec.stage}, {rec.stage_status}); nothing to resume")


def _prepare_resume(
    config: SisyphusConfig, services: Services, work_item_ref: str, *, again: bool, reset_retries: bool
) -> None:
    """Under the lock: require a resumable record, then optionally zero the recorded stage's retry counters."""
    assert config.project.workspace_dir  # noqa: S101
    workspace = Path(config.project.workspace_dir).expanduser()
    if not record_path(workspace, work_item_ref).exists():
        fail(f"no run record for {work_item_ref}; nothing to resume")
    rec = RunRecord.open(workspace, work_item_ref)
    _check_resumable(rec, again)
    if reset_retries:
        changed = reset_stage_retries(rec, services.now())
        typer.echo(
            f"{work_item_ref}: reset retries at stage {rec.stage or 'none'}: "
            + (", ".join(f"{k} {v}->0" for k, v in changed.items()) or "nothing to reset")
        )


@app.command("resume")
def resume_item_command(
    ctx: typer.Context,
    work_item_ref: RefArgument,
    config_path: ConfigOption,
    base: BaseOption = None,
    raw: RawOption = False,
    again: Annotated[
        bool, typer.Option("--again", help="Re-enable an abandoned item: clear the abandoned mark, then resume.")
    ] = False,
    reset_retries: Annotated[
        bool,
        typer.Option(
            "--reset-retries",
            help="Zero the retry counters of the item's recorded stage (see docs/usage.md for the exact keys) before resuming.",
        ),
    ] = False,
) -> None:
    """Resume a stopped WORK_ITEM_REF from its recorded stage (explicit; no need to wait for the blocker check).

    --reset-retries (explicit only, never done by `run`) first gives the recorded stage a fresh retry budget.
    """
    factory: ServicesFactory | None = ctx.obj
    config = _load(config_path)
    _require(config, "repo_dir", "workspace_dir")
    assert config.project.repo_dir and config.project.workspace_dir  # noqa: S101
    work_item_ref = _canonical_ref(config, work_item_ref)
    services = _services(factory, config)
    state = _RunState(present=present_enabled(config, raw))

    def prepare() -> None:
        _prepare_resume(config, services, work_item_ref, again=again, reset_retries=reset_retries)

    async def phase() -> None:
        await _run_phase([Candidate(work_item_ref)], config, services, base, state, config_path)

    asyncio.run(_run_locked(config, services, state, phase, prepare))


@app.command("abandon")
def abandon_command(ctx: typer.Context, work_item_ref: RefArgument, config_path: ConfigOption) -> None:
    """Abandon WORK_ITEM_REF: the explicit way out of a dead end (C7 and others).

    Marks the item abandoned and removes its waiting state so it no longer blocks auto-resume or picking.
    Touches only Sisyphus's own state files, plus one remote effect: for a code host issue ref (``#N``) with a
    ``pick_label`` and removal enabled (``remove_label_when_settled`` not false, and a host that can remove labels),
    the pick label is now removed from the issue (a failure is reported on stderr and never changes the exit code).
    When removal is off, including because the host cannot remove a label, ``abandon`` says nothing about it.
    Never the remote branch, any PR, the local branch,
    the run record or the digest, and never rewrites history.
    """
    factory: ServicesFactory | None = ctx.obj
    config = _load(config_path)
    _require(config, "repo_dir", "workspace_dir")
    assert config.project.repo_dir and config.project.workspace_dir  # noqa: S101
    work_item_ref = _canonical_ref(config, work_item_ref, lenient=True)
    services = _services(factory, config)
    try:
        with clone_lock(config.project.repo_dir, services.lock_dir):
            workspace = Path(config.project.workspace_dir).expanduser()
            if not record_path(workspace, work_item_ref).exists():
                fail(f"no run record for {work_item_ref}; nothing to abandon")
            rec = RunRecord.open(workspace, work_item_ref)
            if is_abandoned(read_stop_record(rec.path)):
                typer.echo(f"{work_item_ref}: already abandoned")
                return
            prior = rec.checkpoint or ("an error" if read_stop_record(rec.path) else "no stop")
            write_stop_record(
                rec.path,
                build_abandoned_record(
                    work_item_ref,
                    stage=rec.stage,
                    stage_status=rec.stage_status,
                    prior_label=prior,
                    reenable_command=_resume_command(config_path, work_item_ref, again=True),
                    now=services.now(),
                ),
            )
            if rec.checkpoint is not None:
                rec.set_checkpoint(None)
            asyncio.run(_remove_pick_label(config, services, work_item_ref))
    except LockHeld:
        return
    typer.echo(
        f"{work_item_ref}: abandoned (branch, any PR and the run record left as they are; "
        "the issue's pick label is removed for a host item when label removal is enabled and the host supports it)"
    )


async def _remove_pick_label(config: SisyphusConfig, services: Services, ref: str) -> None:
    """Remove the pick label from a settled issue in the code host's issue tracker; any failure is one stderr line, never an exit code."""
    number = label_removal_number(config, ref)
    wi = config.source.work_item
    if number is None or wi is None or not wi.pick_label or services.label_remover is None:
        return
    try:
        await services.label_remover.remove_label(number, wi.pick_label)
    except Exception as exc:  # label removal is best effort; abandon must still succeed
        detail = " ".join(str(exc).split())  # collapse multi-line host CLI stderr so this stays one line
        typer.echo(f"{ref}: pick label '{wi.pick_label}' not removed: {type(exc).__name__}: {detail}", err=True)


def _archive_one(config: SisyphusConfig, rec: RunRecord, archive_dir: Path) -> bool | None:
    """Archive one settled item. True: moved; False: refused or failed (reported on stderr); None: nothing to move."""
    try:
        result = archive_item(config, rec, archive_dir)
    except OSError as exc:
        typer.echo(f"{rec.item}: not archived: {exc}", err=True)
        return False
    for warning in result.warnings:
        typer.echo(f"warning: {warning}", err=True)
    if result.collision is not None:
        typer.echo(f"{rec.item}: not archived: {result.collision.name} already exists in {archive_dir}", err=True)
        return False
    if not result.moved:
        return None
    typer.echo(f"{rec.item} -> {archive_dir}")
    return True


@app.command("archive")
def archive_command(ctx: typer.Context, config_path: ConfigOption) -> None:
    """Move every settled item's files out of the workspace into the archive directory ([archive] dir).

    Settled is the same predicate `status` uses to hide items. In-progress, stopped and checkpointed
    items are never moved. Nothing is deleted and no PR lookup is made. A name that already
    exists in the archive refuses that item (reported on stderr, exit 1); the other items still move.
    """
    factory: ServicesFactory | None = ctx.obj
    config = _load(config_path)
    _require(config, "repo_dir", "workspace_dir")
    assert config.project.repo_dir and config.project.workspace_dir  # noqa: S101
    try:
        archive_dir = resolve_archive_dir(config.archive.dir, config.project.workspace_dir)
        check_archive_dir(archive_dir, config.project.workspace_dir)
    except ConfigError as exc:
        fail(f"config error: {exc}")
    services = _services(factory, config)
    workspace = Path(config.project.workspace_dir).expanduser()
    archived = 0
    refused = False
    try:
        with clone_lock(config.project.repo_dir, services.lock_dir):
            for rec in iter_records(workspace):
                if is_settled(rec, read_stop_record(rec.path)):
                    outcome = _archive_one(config, rec, archive_dir)
                    archived += outcome is True
                    refused = refused or outcome is False
    except LockHeld:
        return
    if archived:
        typer.echo(f"archived {archived} item(s)")
    if refused:
        raise typer.Exit(1)


def _need_lines(
    rec: RunRecord, stop: Any, need: NeedsYou, config: SisyphusConfig, config_path: str | Path
) -> list[str]:
    """Question, action, resume command and auto-resume mode for an item that is waiting on someone."""
    how = _auto_resume_how(rec.checkpoint, stop)
    is_cleared = how != "explicit" and cleared(rec, stop, config, datetime.now(UTC))
    resume = need.resume or _resume_command(config_path, rec.item)
    return _format_need_lines(need, resume, how, is_cleared)


def _status_block(rec: RunRecord, awaiting: str, config: SisyphusConfig, config_path: str | Path) -> list[str]:
    stop = read_stop_record(rec.path)
    need = needs_from_record(rec, read_stop_text(rec.path) or "")
    lines = [
        rec.item,
        f"  stage: {rec.stage or 'none'}",
        f"  stage_status: {rec.stage_status or 'none'}",
        f"  checkpoint: {rec.checkpoint or 'none'}",
        f"  awaiting: {awaiting}",
    ]
    if is_parked(rec, stop):
        lines.append(f"  next: {_resume_command(config_path, rec.item)}")
    if stop is not None and stop.abandoned:
        lines.insert(1, "  state: abandoned")
        lines.append(f"  abandoned_at: {stop.stopped_at}")
        lines.append(f"  re-enable: {stop.resume_command}")
    lines.extend(f"  {text}" for _, text in sorted(rec.phases.items(), key=lambda kv: _phase_position(kv[0])))
    lines.extend(f"  {describe_reset(rec.item, e)}" for e in rec.resets)
    if need is not None:
        lines.extend(_need_lines(rec, stop, need, config, config_path))
    return lines


def _phase_position(key: str) -> tuple[int, int]:
    """Status order of a record phase key: ``STAGE_ORDER``, a ``<stage>_vibe_heal`` key right after its stage."""
    parent = key.removesuffix("_vibe_heal")
    index = STAGE_ORDER.index(parent) if parent in STAGE_ORDER else len(STAGE_ORDER)
    return (index, int(parent != key))


async def _pr_closed(rec: RunRecord, stop: Any, pr_state: Callable[[int], Awaitable[str]]) -> bool:
    """True if the record's PR is MERGED or CLOSED. Fails open: any lookup failure warns on stderr and returns False.

    Policy (ChangeRequests unsupported): warn with one ``warning:`` line, the item stays shown.
    """
    number = rec.retries.get(PR_NUMBER_KEY)
    if not number:
        return False
    if rec.checkpoint is None and stop is None and rec.stage_status == STAGE_IN_PROGRESS:
        return False  # in progress with no stop record: may be running now, never hidden or looked up
    try:
        return await pr_state(number) in ("MERGED", "CLOSED")
    except (CodeHostError, OSError, ValueError) as exc:
        typer.echo(f"warning: cannot check PR #{number} for {rec.item}: {exc}", err=True)
        return False


async def _is_hidden(
    rec: RunRecord, stop: Any, pr_state: Callable[[int], Awaitable[str]] | None, *, list_all: bool
) -> bool:
    """True if `status` hides ``rec``: settled, or (with ``pr_state``) its PR is merged or closed."""
    if not list_all and is_settled(rec, stop):
        return True
    return pr_state is not None and await _pr_closed(rec, stop, pr_state)


@app.command("status")
def status_command(
    ctx: typer.Context,
    config_path: ConfigOption,
    work_item_ref: Annotated[str | None, typer.Argument(metavar="[WORK_ITEM_REF]")] = None,
    show_all: Annotated[
        bool,
        typer.Option("--all", help="Show every item. By default settled items (abandoned, finished) are hidden."),
    ] = False,
    check_prs: Annotated[
        bool,
        typer.Option(
            "--check-prs",
            help="Ask the code host for each shown item's recorded PR and hide items whose PR is merged or closed.",
        ),
    ] = False,
) -> None:
    """Show stage, checkpoint, question, action and resume command per item (read-only; no lock, no agent).

    Settled items (abandoned, or finished with no stop) are hidden unless --all or a WORK_ITEM_REF is given.
    With --check-prs, items whose recorded PR is merged or closed are hidden too (one code host lookup each, 10 s timeout).
    """
    factory: ServicesFactory | None = ctx.obj
    config = _load(config_path)
    _require(config, "workspace_dir")
    assert config.project.workspace_dir  # noqa: S101
    workspace = Path(config.project.workspace_dir).expanduser()
    if work_item_ref is not None and not record_path(workspace, work_item_ref).exists():
        fail(f"no run record for {work_item_ref}")
    records = [r for r in iter_records(workspace) if work_item_ref in (None, r.item)]
    if not records:
        typer.echo("no items")
        return
    pr_state = _services(factory, config).pr_state if check_prs and not show_all and work_item_ref is None else None

    async def render() -> int:
        hidden = 0
        for rec in records:
            stop = read_stop_record(rec.path)
            if await _is_hidden(rec, stop, pr_state, list_all=show_all or work_item_ref is not None):
                hidden += 1
                continue
            typer.echo("\n".join(_status_block(rec, _awaiting(rec, stop), config, config_path)))
        return hidden

    hidden = asyncio.run(render())
    if hidden == len(records):
        typer.echo(f"no items needing attention ({hidden} hidden; use --all)")


__all__ = ["Services", "app", "cli", "default_services", "make_agent_runner"]
