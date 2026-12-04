"""Non-blocking per-clone lock (flock), keyed on the resolved clone directory.

Thin re-export of the common implementation in ``dotharness.lock`` (shared with
spec_prism_flow); the default lock dir stays ``DATA_DIR/sisyphus/locks``.
"""

from __future__ import annotations

import fcntl
import os

from dotharness.lock import DEFAULT_LOCK_DIR, LockHeld, clone_lock, lock_key, lock_path

__all__ = ["DEFAULT_LOCK_DIR", "LockHeld", "clone_lock", "lock_is_held", "lock_key", "lock_path"]


def lock_is_held(clone_dir: str | os.PathLike[str], lock_dir: str | os.PathLike[str] | None = None) -> bool:
    """Whether another process holds the lock for ``clone_dir``, without taking it.

    Read-only: never creates the lock file or its directory (an absent file means nobody holds it). Probes with a
    shared non-blocking flock, released at once; a holder's exclusive lock refuses it.
    """
    try:
        fd = os.open(lock_path(clone_dir, lock_dir), os.O_RDONLY)
    except FileNotFoundError:
        return False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)
