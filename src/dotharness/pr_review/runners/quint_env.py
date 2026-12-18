"""Runtime Quint environment probing (binary, version, vendored checkout); kept out of the TOML ``config`` module."""

from __future__ import annotations

import contextlib
import logging
import re
import shutil
import signal
import socket
import subprocess
import time
from collections.abc import Callable, Generator
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from dotharness.pr_review.config import QuintConfig
from dotharness.subprocess_runner import killpg

QUINT_MIN_VERSION: tuple[int, int, int] = (0, 35, 0)
QUINT_SUBMODULE = "vendor/quint"
_QUINT_VERSION_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)")
_QUINT_CMD_TIMEOUT = 120
_QUINT_BINARY_NOT_FOUND = "quint binary not found"
APALACHE_BINARY = "apalache-mc"
APALACHE_HOST = "localhost"
_APALACHE_READY_SECONDS = 30.0
_APALACHE_STOP_SECONDS = 10.0
_APALACHE_GRACE_SECONDS = 0.5

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class QuintAvailability:
    """Result of the per-pass Quint availability gate; ``reason`` names the failing check when not active."""

    active: bool
    reason: str | None = None
    binary: str | None = None
    version: tuple[int, int, int] | None = None
    skills_dir: Path | None = None
    java_available: bool = False


def default_quint_checkout() -> Path | None:
    """Return <repo>/vendor/quint, found by walking up from this file to the first dir containing .git."""
    for parent in Path(__file__).resolve().parents:
        if (parent / ".git").exists():
            return (parent / "vendor" / "quint").resolve()
    return None


def _parse_quint_version(text: str) -> tuple[int, int, int] | None:
    match = _QUINT_VERSION_RE.search(text)
    return (int(match[1]), int(match[2]), int(match[3])) if match else None


def check_quint_availability(
    quint: QuintConfig,
    *,
    checkout: Path | None = None,
    which: Callable[[str], str | None] = shutil.which,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> QuintAvailability:
    """Decide whether Quint is active this pass; checks run in order and stop at the first failure.

    With ``quint.enabled`` false nothing is probed (no PATH lookup, subprocess or submodule sync).
    ``which`` and ``run`` are injectable so tests need no real Quint.
    """
    if not quint.enabled:
        return QuintAvailability(active=False, reason="quint disabled")
    # shutil.which resolves both a bare command name (PATH) and an explicit path.
    binary = which(quint.quint_path or "quint")
    if not binary:
        return QuintAvailability(active=False, reason=_QUINT_BINARY_NOT_FOUND)
    try:
        proc = run([binary, "--version"], capture_output=True, text=True, timeout=_QUINT_CMD_TIMEOUT, check=False)
    except (OSError, subprocess.SubprocessError):
        return QuintAvailability(active=False, reason=_QUINT_BINARY_NOT_FOUND, binary=binary)
    version = _parse_quint_version(proc.stdout or "") if proc.returncode == 0 else None
    if version is None:
        # An unparsable --version is treated exactly like a missing binary.
        return QuintAvailability(active=False, reason=_QUINT_BINARY_NOT_FOUND, binary=binary)
    if version < QUINT_MIN_VERSION:
        need = ".".join(map(str, QUINT_MIN_VERSION))
        got = ".".join(map(str, version))
        return QuintAvailability(
            active=False, reason=f"quint version {got} is older than {need}", binary=binary, version=version
        )
    root = checkout if checkout is not None else default_quint_checkout()
    if root is None:
        return QuintAvailability(active=False, reason="vendor/quint not synced", binary=binary, version=version)
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        run(
            ["git", "-C", str(root.parent.parent), "submodule", "update", "--init", QUINT_SUBMODULE],
            capture_output=True,
            text=True,
            timeout=_QUINT_CMD_TIMEOUT,
            check=False,
        )
    skills = root / "skills"
    if not skills.is_dir():
        return QuintAvailability(active=False, reason="vendor/quint not synced", binary=binary, version=version)
    return QuintAvailability(
        active=True,
        binary=binary,
        version=version,
        skills_dir=skills,
        java_available=which("java") is not None,
    )


# --- per-pass Apalache server (R-6.1 to R-6.3, OD-12) ---


class ApalacheStartError(Exception):
    """The per-pass Apalache server could not be started (binary missing, port taken, never ready)."""


class ApalacheProcess(Protocol):
    """What the pass needs from a started server: stop it."""

    def stop(self) -> None: ...


@dataclass(frozen=True)
class ApalacheServer:
    """The per-pass server state handed to ``analyse``.

    ``endpoint`` is ``host:port`` for ``--server-endpoint`` (None: no server, quint starts its own Apalache).
    ``failed`` is True when a server was wanted but could not be started: every ``quint verify`` is then recorded as
    an error instead of being run.
    """

    endpoint: str | None = None
    failed: bool = False


def free_port() -> int:
    """A port the OS reports free right now: bind to port 0, read the port, close the socket."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((APALACHE_HOST, 0))
        return sock.getsockname()[1]


class _PopenServer:
    """A long-lived server, so it does not fit the shared ``run()`` (which waits for exit).

    It reuses the shared process-group kill (``subprocess_runner.killpg``): ``apalache-mc`` is a launcher that spawns
    a JVM, so the whole group (own session, see ``start_new_session``) must be signalled, not just the child.
    """

    def __init__(self, proc: subprocess.Popen) -> None:
        self._proc = proc

    def stop(self) -> None:
        pgid = self._proc.pid
        if self._proc.poll() is not None:
            killpg(pgid, signal.SIGKILL)
            return
        killpg(pgid, signal.SIGTERM)
        with contextlib.suppress(subprocess.TimeoutExpired):
            self._proc.wait(timeout=_APALACHE_STOP_SECONDS)
        killpg(pgid, signal.SIGKILL)
        self._proc.wait()


def start_apalache_server(port: int) -> ApalacheProcess:
    """Start ``apalache-mc server --port=N`` and wait until it accepts connections.

    Raises ``ApalacheStartError`` when the binary cannot be run, the process exits early (port taken) or it is not
    ready in time; the process is stopped in the last case.
    """
    try:
        proc = subprocess.Popen(  # noqa: S603
            [APALACHE_BINARY, "server", f"--port={port}"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as exc:
        raise ApalacheStartError("apalache server could not be started") from exc  # noqa: TRY003
    handle = _PopenServer(proc)
    try:
        _wait_until_ready(proc, port)
    except BaseException:
        handle.stop()
        raise
    return handle


def _wait_until_ready(proc: subprocess.Popen, port: int) -> None:
    """Block until ``proc`` accepts connections on ``port`` and is still alive after a short grace period.

    A successful connect alone is not proof: if the port was taken by a foreign listener, our process exits with a
    bind failure while the connect reaches the other listener. So the process must outlive the connect.
    """
    end = time.monotonic() + _APALACHE_READY_SECONDS
    while time.monotonic() < end:
        if proc.poll() is not None:
            raise ApalacheStartError("apalache server exited before it was ready")  # noqa: TRY003
        try:
            with socket.create_connection((APALACHE_HOST, port), timeout=1):
                connected = True
        except OSError:
            connected = False
        if connected:
            time.sleep(_APALACHE_GRACE_SECONDS)
            if proc.poll() is not None:
                raise ApalacheStartError("apalache server exited before it was ready")  # noqa: TRY003
            return
        time.sleep(0.2)
    raise ApalacheStartError("apalache server was not ready in time")  # noqa: TRY003


@contextlib.contextmanager
def apalache_server(
    quint: QuintConfig,
    *,
    java_available: bool,
    pick_port: Callable[[], int] = free_port,
    start: Callable[[int], ApalacheProcess] = start_apalache_server,
) -> Generator[ApalacheServer]:
    """Run one Apalache server for the length of a pass, only when ``verify`` is on and Java is present.

    Yields ``ApalacheServer()`` (no endpoint) when no server is needed, ``ApalacheServer(endpoint)`` on success and
    ``ApalacheServer(failed=True)`` when the start fails (no retry). The server is stopped on exit, also on error.
    No argv, env or output reaches the log (NF-4).
    """
    if not (quint.verify and java_available):
        yield ApalacheServer()
        return
    try:
        port = pick_port()
        handle = start(port)
    except (ApalacheStartError, OSError):
        logger.warning("quint: apalache server did not start; verify will be recorded as error")
        yield ApalacheServer(failed=True)
        return
    try:
        yield ApalacheServer(endpoint=f"{APALACHE_HOST}:{port}")
    finally:
        try:
            handle.stop()
        except Exception:
            logger.warning("quint: apalache server did not stop cleanly")
