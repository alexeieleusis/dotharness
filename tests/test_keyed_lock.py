from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest

import dotharness.lock as common
from dotharness.lock import LockHeld, clone_lock, lock_key, lock_path
from dotharness.sisyphus import lock as shim


def test_shim_reexports_same_objects() -> None:
    assert shim.LockHeld is common.LockHeld
    assert shim.clone_lock is common.clone_lock
    assert shim.lock_key is common.lock_key
    assert shim.lock_path is common.lock_path
    assert shim.DEFAULT_LOCK_DIR == common.DEFAULT_LOCK_DIR


def test_key_stable_and_works_without_path(tmp_path: Path) -> None:
    missing = tmp_path / "nope" / "repo"
    assert lock_key(missing) == lock_key(str(missing))
    assert len(lock_key(missing)) == 16
    assert lock_path(missing, tmp_path).name == f"{lock_key(missing)}.lock"


def test_contention_raises_lock_held(tmp_path: Path) -> None:
    ident, locks = tmp_path / "ident", tmp_path / "locks"
    with clone_lock(ident, locks), pytest.raises(LockHeld), clone_lock(ident, locks):
        pass
    with clone_lock(ident, locks):
        pass


def test_default_lock_dir_is_sisyphus_path() -> None:
    assert common.DEFAULT_LOCK_DIR.endswith("/sisyphus/locks")


def test_common_module_has_no_sisyphus_import() -> None:
    tree = ast.parse(Path(common.__file__).read_text())
    for n in ast.walk(tree):
        names = (
            [a.name for a in n.names]
            if isinstance(n, ast.Import)
            else [n.module or ""]
            if isinstance(n, ast.ImportFrom)
            else []
        )
        assert not any(m.startswith("dotharness.sisyphus") for m in names)
    code = "import sys, dotharness.lock; sys.exit(any(m.startswith('dotharness.sisyphus') for m in sys.modules))"
    assert subprocess.run([sys.executable, "-c", code], check=False).returncode == 0


def test_keyed_lock_string_key(tmp_path):
    from dotharness.lock import keyed_lock

    locks = tmp_path / "locks"
    with keyed_lock("a:b", locks), pytest.raises(LockHeld), keyed_lock("a:b", locks):
        pass
    with keyed_lock("a:b", locks), keyed_lock("a:c", locks):
        pass
