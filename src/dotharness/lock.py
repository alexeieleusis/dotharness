# ruff: noqa: TRY003
from __future__ import annotations

import hashlib
import os
from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from pathlib import Path

from dotharness.fileio import LockContended, file_lock
from dotharness.paths import DATA_DIR_TILDE, data_dir

XDG_RUNTIME = data_dir()

# Default dir for the non-blocking keyed lock below (kept at the sisyphus path for behavior parity).
DEFAULT_LOCK_DIR = f"{DATA_DIR_TILDE}/sisyphus/locks"


class LockHeld(Exception):
    """Another process holds the lock for this key (clone directory or arbitrary string). The CLI maps this to a quiet exit 0."""


def lock_key(clone_dir: str | os.PathLike[str]) -> str:
    """Hash of the resolved directory (path only; the path need not exist)."""
    resolved = str(Path(clone_dir).expanduser().resolve())
    return hashlib.sha256(resolved.encode()).hexdigest()[:16]


def _hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()[:16]


def keyed_lock_path(key: str, lock_dir: str | os.PathLike[str] | None = None) -> Path:
    base = Path(lock_dir if lock_dir is not None else DEFAULT_LOCK_DIR).expanduser()
    return base / f"{_hash_key(key)}.lock"


def lock_path(clone_dir: str | os.PathLike[str], lock_dir: str | os.PathLike[str] | None = None) -> Path:
    return keyed_lock_path(str(Path(clone_dir).expanduser().resolve()), lock_dir)


@contextmanager
def keyed_lock(key: str, lock_dir: str | os.PathLike[str] | None = None) -> Generator[Path]:
    """Hold the lock for an arbitrary string ``key``; raise :class:`LockHeld` if contended.

    Non-blocking. Released on normal exit and on exceptions. Different keys never contend.
    The key is hashed and never touches the filesystem.
    """
    path = keyed_lock_path(key, lock_dir)
    with ExitStack() as stack:
        try:
            stack.enter_context(file_lock(path))
        except LockContended:
            raise LockHeld(f"lock held for {key} ({path})") from None
        # Yield outside the try so LockContended raised by the caller's body propagates unchanged.
        yield path


@contextmanager
def clone_lock(
    clone_dir: str | os.PathLike[str],
    lock_dir: str | os.PathLike[str] | None = None,
) -> Generator[Path]:
    """Hold the lock for ``clone_dir`` (keyed on its resolved path); raise :class:`LockHeld` if contended."""
    with keyed_lock(str(Path(clone_dir).expanduser().resolve()), lock_dir) as path:
        yield path


def working_dir_lock_key(prefix: str, working_dir: Path) -> str:
    """Lock key scoped to a specific checked-out working directory rather than just
    a repo name, so two separate clones of the same origin (e.g. a second clone
    dedicated to a cheaper/faster backend for one runner) get independent locks
    instead of contending for the same one. The key is derived solely from the
    resolved path — prefix is accepted for call-site readability but must not
    affect the key, otherwise two configs pointing at the same checkout under
    different repo.name/alias values would get different lock files and could
    concurrently detach/checkout/restore that checkout.

    hashlib, not the builtin hash(): str hashing is randomized per-process
    (PYTHONHASHSEED), so hash() would give two concurrent harness processes two
    different lock filenames for the same path — no actual mutual exclusion."""
    return hashlib.sha256(str(working_dir.resolve()).encode()).hexdigest()[:12]


def _lock_file_path(lock_dir: Path, lock_key: str) -> Path:
    """Path of the lock file for ``lock_key`` inside ``lock_dir``; raises ValueError
    if the key would place the file outside ``lock_dir``."""
    lock_file = lock_dir / f"{lock_key}.lock"
    if not str(lock_file.resolve()).startswith(str(lock_dir.resolve())):
        raise ValueError(f"Invalid lock_key: {lock_key!r}")
    return lock_file


@contextmanager
def acquire_lock(lock_key: str, *, blocking: bool = False):
    """Lock shared by every runner (address-comments, review-prs, review-requested,
    focused-review, self-review) that operates against a given checked-out working
    directory. All of them mutate that directory via detach/checkout/restore, so two
    different commands running against the same checkout at once can stomp each
    other's checkout mid-commit. Keying the lock on the working directory (not just
    the command) makes them mutually exclusive regardless of which command each side
    is running — while two runs against *different* checkouts (e.g. two clones of the
    same repo) don't contend for the same lock at all.

    By default, contention raises SystemExit immediately — appropriate when the lock
    guards a whole second instance of the tool that should just bail out. Pass
    ``blocking=True`` for locks that instead guard a transient operation (e.g. a
    shared git checkout): waiting for the holder to finish is cheap and correct there,
    whereas SystemExit would escape ordinary ``except Exception`` handling and abort
    the entire run instead of just the one operation."""
    lock_dir = XDG_RUNTIME / "locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_file = _lock_file_path(lock_dir, lock_key)
    try:
        with file_lock(lock_file, blocking=blocking):
            yield
    except LockContended as ex:
        raise SystemExit(f"Another instance is already running for {lock_key}") from ex
