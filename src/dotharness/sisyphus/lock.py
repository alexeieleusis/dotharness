"""Non-blocking per-clone lock (flock), keyed on the resolved clone directory.

Thin re-export of the common implementation in ``dotharness.lock`` (shared with
spec_prism_flow); the default lock dir stays ``DATA_DIR/sisyphus/locks``.
"""

from __future__ import annotations

from dotharness.lock import DEFAULT_LOCK_DIR, LockHeld, clone_lock, lock_key, lock_path

__all__ = ["DEFAULT_LOCK_DIR", "LockHeld", "clone_lock", "lock_key", "lock_path"]
