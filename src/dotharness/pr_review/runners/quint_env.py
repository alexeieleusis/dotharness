"""Runtime Quint environment probing (binary, version, vendored checkout); kept out of the TOML ``config`` module."""

from __future__ import annotations

import contextlib
import re
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from dotharness.pr_review.config import QuintConfig

QUINT_MIN_VERSION: tuple[int, int, int] = (0, 35, 0)
QUINT_SUBMODULE = "vendor/quint"
_QUINT_VERSION_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)")
_QUINT_CMD_TIMEOUT = 120
_QUINT_BINARY_NOT_FOUND = "quint binary not found"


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
