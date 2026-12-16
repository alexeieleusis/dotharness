"""Shared async launcher for the coding-agent CLIs registered in ``dotharness.backends`` (``claude``, ``opencode``, ``pi``).

One entry point, ``launch``, builds the command for the named backend, delivers the prompt through a temp file,
runs the command with ``subprocess_runner.run`` (group SIGTERM, grace, SIGKILL; also on cancellation) and returns
its ``RunResult``.

Carried over from pr-review's ``Backend`` (the global opencode lock is dropped): retries, the cwd-divergence
monitor, the opencode plugin check, the repo-identity and harness-repo guards, ``PWD`` pinned to ``cwd`` and the
wait for the process group to exit. Each is optional by parameter. See ``docs/design/shared-async-layer.md``.

Result and error convention:

* The ``RunResult`` of the last attempt is returned for a plain non-zero exit, a timeout (``timed_out``) and a
  missing executable (``not_found``); the launcher never raises for those.
* ``ValueError``: unknown backend name. ``TypeError``: ``backend_options`` of the other backend's type.
* ``OpencodePluginError``, ``BackendCwdDivergedError`` and ``RepoIdentityError`` are raised by the optional guards.

The repo and harness guards live in ``repo_guard``, the opencode plugin check and cwd monitor in
``opencode_guards``; ``launch`` composes them.

Neither argv nor env is ever logged, put in an exception message or kept in a result.
"""

import asyncio
import contextlib
import logging
import os
import tempfile
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, TypeAlias

from dotharness import backends
from dotharness.backends import Backend, BackendName
from dotharness.language import DEFAULT_LANGUAGE, resolve_target_language, with_language_directive
from dotharness.opencode_guards import (
    BackendCwdDivergedError,
    MonitorState,
    watch_cwd,
)
from dotharness.paths import data_dir
from dotharness.repo_guard import (
    IdentityCheck,
    RepoIdentityError,
    assert_harness_unchanged,
    snapshot_harness_repo,
)
from dotharness.subprocess_runner import RunResult, run
from dotharness.subprocess_runner import group_alive as _group_alive  # tests patch this name

__all__ = [
    "BackendName",
    "BackendOptions",
    "RunResult",
    "launch",
    "select_backend",
]

logger = logging.getLogger(__name__)


TMP_DIR = data_dir() / "tmp"

# How long to wait for a run's own process group to fully exit, and how often to poll.
GROUP_EXIT_WAIT_SECONDS = 30.0
GROUP_EXIT_POLL_SECONDS = 1.0
_PGREP_TIMEOUT_SECONDS = 10.0


# Options flow through ``Backend.build_command(text, options: Any)``; each backend's own ``options_type`` is
# enforced at runtime by ``_resolve_options``, so a hand-maintained union would be a second source of truth.
BackendOptions: TypeAlias = Any


def select_backend(name: str) -> BackendName:
    """Return the ``BackendName`` for ``name``; raise ``ValueError`` for a name that is not registered."""
    return backends.get(name).name


def _resolve_options(backend: Backend, options: BackendOptions | None) -> BackendOptions:
    expected = backend.options_type
    if options is None:
        return expected()
    if not isinstance(options, expected):
        msg = f"{type(options).__name__} does not apply to the {backend.name} backend (expected {expected.__name__})"
        raise TypeError(msg)
    return options


def _build_env(cwd: str, env: Mapping[str, str] | None, path_prepend: Sequence[str]) -> dict[str, str]:
    full = os.environ.copy()
    if path_prepend:
        full["PATH"] = ":".join(path_prepend) + ":" + full.get("PATH", "")
    if env:
        full.update(env)
    # opencode trusts a stale PWD over its own getcwd(); pin it to the directory the child really starts in.
    full["PWD"] = cwd
    return full


def _write_prompt_file(prompt: str) -> Path:
    TMP_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    TMP_DIR.chmod(0o700)  # prompts hold source code; keep the directory private even if it pre-existed
    # mkstemp creates the file with O_EXCL, a random name and mode 0600.
    fd, path_str = tempfile.mkstemp(suffix=".md", dir=TMP_DIR, prefix="dotharness_")
    path = Path(path_str)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(prompt)
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return path


async def _wait_for_group_exit(pgid: int, prefix: str) -> None:
    """Wait (bounded) until no process is left in ``pgid``; warn when some survive."""
    deadline = time.monotonic() + GROUP_EXIT_WAIT_SECONDS
    while _group_alive(pgid):
        if time.monotonic() >= deadline:
            logger.warning(
                "%sBackend process group %d still has member(s) %ds after the run finished, proceeding anyway",
                prefix,
                pgid,
                GROUP_EXIT_WAIT_SECONDS,
            )
            return
        await asyncio.sleep(GROUP_EXIT_POLL_SECONDS)


async def _warn_if_backend_survived(backend: Backend, prefix: str) -> None:
    """After a timeout-kill, look for same-named processes that escaped the group (daemonised children).

    Only pids are inspected and logged: ``pgrep -a`` would print other processes' command lines. A backend without
    a ``survivor_process_name`` is skipped.
    """
    process_name = backend.survivor_process_name
    if process_name is None:
        return
    result = await run(["pgrep", "-x", process_name], timeout=_PGREP_TIMEOUT_SECONDS)
    pids = result.stdout.split()
    if result.returncode == 0 and pids:
        logger.warning(
            "%sBackend timeout-kill: %d %s process(es) still alive afterward (pids %s); the group kill may have "
            "missed a daemonised child",
            prefix,
            len(pids),
            backend.name,
            ", ".join(pids),
        )


async def _run_monitored(
    cmd: list[str], *, cwd: str, env: dict[str, str], timeout: float, monitor_cwd: bool, prefix: str
) -> tuple[RunResult, int | None]:
    """Run ``cmd``; raise ``BackendCwdDivergedError`` if the monitor killed it. Returns the result and the pgid."""
    state = MonitorState()

    def on_start(pid: int) -> None:
        state.pid = pid
        if monitor_cwd:
            state.monitor = asyncio.create_task(watch_cwd(state, cwd, prefix))

    try:
        result = await run(cmd, cwd=cwd, env=env, timeout=timeout, on_start=on_start)
    finally:
        if state.monitor is not None:
            state.monitor.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await state.monitor
    if state.diverged_to is not None:
        msg = (
            f"{prefix}backend process (pid {state.pid}) cwd diverged from {cwd} to {state.diverged_to} "
            "mid-run and was killed; its output is untrusted"
        )
        raise BackendCwdDivergedError(msg)
    return result, state.pid


async def _attempt(
    backend: Backend,
    prompt: str,
    *,
    cwd: str,
    env: dict[str, str],
    timeout: float,  # NOSONAR python:S7483 - run() must kill the group and return RunResult(timed_out)
    prompt_via_file: bool,
    options: BackendOptions,
    prefix: str,
    identity_check: IdentityCheck | None,
    harness: tuple[Path, str] | None,
) -> RunResult:
    prompt_file = _write_prompt_file(prompt) if prompt_via_file else None
    try:
        text = backend.prompt_reference(prompt_file) if prompt_file else prompt
        cmd = backend.build_command(text, options)
        result, pgid = await _run_monitored(
            cmd,
            cwd=cwd,
            env=env,
            timeout=timeout,
            monitor_cwd=backend.monitor_cwd(options),
            prefix=prefix,
        )
        if pgid is not None:
            await _wait_for_group_exit(pgid, prefix)
        if result.timed_out:
            await _warn_if_backend_survived(backend, prefix)
        elif not result.not_found and identity_check is not None:
            await identity_check(cwd)
        if not result.not_found:
            await assert_harness_unchanged(harness)
        return result
    finally:
        if prompt_file is not None:
            prompt_file.unlink(missing_ok=True)


async def _run_attempts(
    backend: Backend,
    prompt: str,
    total_attempts: int,
    *,
    retry_on_nonzero: bool,
    cwd: str,
    env: dict[str, str],
    timeout: float,
    prompt_via_file: bool,
    options: BackendOptions,
    prefix: str,
    identity_check: IdentityCheck | None,
    harness: tuple[Path, str] | None,
) -> RunResult:
    """Run up to ``total_attempts`` attempts, stopping at the first success, ``not_found`` or (unless ``retry_on_nonzero``) non-zero exit; return the last result."""
    for attempt in range(1, total_attempts + 1):
        if identity_check is not None:
            await identity_check(cwd)
        logger.info("%sRunning %s backend (attempt %d/%d, cwd=%s)", prefix, backend.name, attempt, total_attempts, cwd)
        result = await _attempt(
            backend,
            prompt,
            cwd=cwd,
            env=env,
            timeout=timeout,
            prompt_via_file=prompt_via_file,
            options=options,
            prefix=prefix,
            identity_check=identity_check,
            harness=harness,
        )
        if result.not_found or (not result.timed_out and (result.returncode == 0 or not retry_on_nonzero)):
            break
        if attempt < total_attempts:
            logger.warning(
                "%sBackend %s (exit %d), retrying (attempt %d/%d)",
                prefix,
                "timed out" if result.timed_out else "failed",
                result.returncode,
                attempt + 1,
                total_attempts,
            )
    return result


async def _log_identity_failure_after_timeout(cwd: str, identity_check: IdentityCheck, prefix: str) -> None:
    try:
        await identity_check(cwd)
    except RepoIdentityError:
        logger.exception("%sRepo identity check failed after a timeout-kill", prefix)


async def launch(
    backend: str,
    prompt: str,
    *,
    cwd: str | Path,
    timeout: float,  # NOSONAR python:S7483 - run() must kill the group and return RunResult(timed_out)
    env: Mapping[str, str] | None = None,
    path_prepend: Sequence[str] = (),
    prompt_via_file: bool = True,
    context: str | None = None,
    max_retries: int = 0,
    retry_on_nonzero: bool = False,
    identity_check: IdentityCheck | None = None,
    harness_repo_root: str | Path | None = None,
    backend_options: BackendOptions | None = None,
    target_language: str = DEFAULT_LANGUAGE,
) -> RunResult:
    """Run ``prompt`` through ``backend`` (a name registered in ``dotharness.backends``) and return the last attempt's ``RunResult``.

    ``cwd`` and ``timeout`` (seconds) are required: the launcher holds no default for either. ``env`` is added to
    the inherited environment; ``path_prepend`` is put in front of ``PATH``; ``PWD`` is always set to ``cwd``.
    With ``prompt_via_file`` (default) the prompt is written to a temp file under ``TMP_DIR`` and the backend is
    told to read it; the file is removed after every attempt, also on cancellation.

    ``max_retries``: extra attempts after a timeout; also after a non-zero exit only with ``retry_on_nonzero=True``
    (default off: a failed run may already have had side effects such as posted replies or pushed commits, so
    re-running it is opt-in). Never after ``not_found``. Guards:
    ``identity_check`` (an async callable taking ``cwd``, raising ``RepoIdentityError``; the code host supplies it)
    checks the identity of ``cwd`` before and after each attempt;
    a non-None ``harness_repo_root`` checks that checkout's HEAD did not move;
    ``OpencodeOptions.monitor_cwd`` kills the run if its real cwd diverges; ``OpencodeOptions.check_plugins``
    raises ``OpencodePluginError`` when ``opencode plugin list`` reports plugins.

    ``backend_options`` is the backend's options type (the dataclass in ``dotharness.backends.<name>``; default: all flags
    off); the type must match ``backend`` or ``TypeError`` is raised. See the module docstring for the result and error convention.

    ``target_language`` goes through ``resolve_target_language``: an unsupported value falls back to ``en`` with one WARNING and
    never raises. For anything but ``en`` the language directive is
    appended to the prompt once here, so inline mode, prompt-file mode and every retry carry it.
    """
    prompt = with_language_directive(prompt, resolve_target_language(target_language, "target_language"))
    selected = backends.get(backend)
    options = _resolve_options(selected, backend_options)

    cwd_str = str(cwd)
    prefix = f"{context}: " if context else ""
    full_env = _build_env(cwd_str, env, path_prepend)
    await selected.before_run(options, cwd_str, full_env)

    # Snapshot once: re-snapshotting per attempt would adopt a HEAD an earlier attempt moved as the new baseline.
    harness = None
    if harness_repo_root is not None:
        harness = await snapshot_harness_repo(Path(cwd_str), Path(harness_repo_root))
    result = await _run_attempts(
        selected,
        prompt,
        max_retries + 1,
        retry_on_nonzero=retry_on_nonzero,
        cwd=cwd_str,
        env=full_env,
        timeout=timeout,
        prompt_via_file=prompt_via_file,
        options=options,
        prefix=prefix,
        identity_check=identity_check,
        harness=harness,
    )
    if result.timed_out and identity_check is not None:
        await _log_identity_failure_after_timeout(cwd_str, identity_check, prefix)
    return result
