import subprocess
from collections.abc import Callable

from dotharness.subprocess_runner import run

TIMEOUT_GIT = 60


def log_called_process_output(e: subprocess.CalledProcessError, log_func: Callable[..., None], label: str) -> None:
    if e.stdout:
        log_func("%s stdout: %s", label, e.stdout.decode("utf-8", errors="replace"))
    if e.stderr:
        log_func("%s stderr: %s", label, e.stderr.decode("utf-8", errors="replace"))


def _argv(cmd: list[str] | str, shell: bool) -> list[str]:
    """Map ``Popen``'s ``(args, shell)`` pair onto the exec-style argv the shared runner takes (POSIX)."""
    if shell:
        return ["/bin/sh", "-c", cmd] if isinstance(cmd, str) else ["/bin/sh", "-c", *cmd]
    return [cmd] if isinstance(cmd, str) else list(cmd)


async def run_cmd(
    cmd: list[str] | str,
    cwd: str,
    env: dict,
    timeout: int,  # NOSONAR python:S7483 - the shared runner must kill the process group on timeout
    check: bool = True,
    shell: bool = False,
) -> subprocess.CompletedProcess:
    """Run ``cmd`` through ``dotharness.subprocess_runner.run`` with the old ``subprocess`` contract.

    Process-group kill and the SIGTERM-then-SIGKILL policy live in the shared runner. This wrapper only maps
    its ``RunResult`` back: bytes stdout/stderr, ``TimeoutExpired`` on timeout, ``CalledProcessError`` when
    ``check`` and the exit code is non-zero, ``FileNotFoundError`` when the program cannot be started.
    Nothing is logged, so no argv or env leaks.
    """
    result = await run(_argv(cmd, shell), cwd=cwd, env=env, timeout=timeout)
    if result.not_found:
        raise FileNotFoundError(result.stderr)
    stdout = result.stdout.encode()
    stderr = result.stderr.encode()
    if result.timed_out:
        raise subprocess.TimeoutExpired(cmd, timeout, output=stdout or None, stderr=stderr or None)
    if check and result.returncode != 0:
        raise subprocess.CalledProcessError(result.returncode, cmd, stdout, stderr)
    return subprocess.CompletedProcess(cmd, result.returncode, stdout, stderr)
