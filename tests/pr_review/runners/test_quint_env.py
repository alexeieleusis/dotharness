import subprocess

import pytest

from dotharness.pr_review.config import QuintConfig
from dotharness.pr_review.runners.quint_env import check_quint_availability


class _Run:
    """Fake subprocess.run recording calls; ``version`` is the --version stdout."""

    def __init__(self, version="0.35.0\n", returncode=0, raises=None):
        self.version, self.returncode, self.raises, self.calls = version, returncode, raises, []

    def __call__(self, cmd, **kwargs):
        self.calls.append(cmd)
        if cmd[1:2] == ["--version"]:
            if self.raises:
                raise self.raises
            return subprocess.CompletedProcess(cmd, self.returncode, self.version, "")
        return subprocess.CompletedProcess(cmd, 0, "", "")


def _which(found=("quint", "java")):
    return lambda name: f"/bin/{name}" if name in found else None


def _checkout(tmp_path, synced=True):
    root = tmp_path / "vendor" / "quint"
    if synced:
        (root / "skills").mkdir(parents=True, exist_ok=True)
    return root


def test_quint_availability_disabled_runs_nothing(tmp_path):
    def boom(*a, **k):
        pytest.fail("must not be called")

    res = check_quint_availability(QuintConfig(), checkout=_checkout(tmp_path), which=boom, run=boom)
    assert res.active is False


def test_quint_availability_active(tmp_path):
    run = _Run("0.36.1")
    root = _checkout(tmp_path)
    res = check_quint_availability(QuintConfig(enabled=True), checkout=root, which=_which(), run=run)
    assert res.active is True
    assert res.version == (0, 36, 1)
    assert res.skills_dir == root / "skills"
    assert res.java_available is True
    sync = [c for c in run.calls if "submodule" in c]
    assert len(sync) == 1
    assert sync[0][-4:] == ["submodule", "update", "--init", "vendor/quint"]


def test_quint_availability_java_missing_exposed(tmp_path):
    res = check_quint_availability(
        QuintConfig(enabled=True), checkout=_checkout(tmp_path), which=_which(("quint",)), run=_Run()
    )
    assert res.active is True
    assert res.java_available is False


def test_quint_availability_missing_binary_skips_before_other_checks(tmp_path):
    run = _Run()
    res = check_quint_availability(QuintConfig(enabled=True), checkout=_checkout(tmp_path), which=_which(()), run=run)
    assert res.active is False
    assert "binary" in (res.reason or "")
    assert run.calls == []


def test_quint_availability_uses_quint_path(tmp_path):
    seen = []

    def which(name):
        seen.append(name)
        return name if name == "/opt/q" else None

    res = check_quint_availability(
        QuintConfig(enabled=True, quint_path="/opt/q"), checkout=_checkout(tmp_path), which=which, run=_Run()
    )
    assert res.active is True
    assert res.binary == "/opt/q"
    assert "quint" not in seen


@pytest.mark.parametrize("version", ["garbage", ""])
def test_quint_availability_unparsable_version_like_missing_binary(tmp_path, version):
    res = check_quint_availability(
        QuintConfig(enabled=True), checkout=_checkout(tmp_path), which=_which(), run=_Run(version)
    )
    assert res.active is False
    assert res.reason == "quint binary not found"


def test_quint_availability_version_command_failure_like_missing_binary(tmp_path):
    for run in (_Run(returncode=1), _Run(raises=OSError("nope")), _Run(raises=subprocess.TimeoutExpired("q", 1))):
        res = check_quint_availability(QuintConfig(enabled=True), checkout=_checkout(tmp_path), which=_which(), run=run)
        assert res.active is False
        assert res.reason == "quint binary not found"


def test_quint_availability_old_version_skips(tmp_path):
    res = check_quint_availability(
        QuintConfig(enabled=True), checkout=_checkout(tmp_path), which=_which(), run=_Run("0.34.9")
    )
    assert res.active is False
    assert "0.34.9" in (res.reason or "")


def test_quint_availability_unsynced_submodule_skips(tmp_path):
    res = check_quint_availability(
        QuintConfig(enabled=True), checkout=_checkout(tmp_path, synced=False), which=_which(), run=_Run()
    )
    assert res.active is False
    assert "vendor/quint" in (res.reason or "")
