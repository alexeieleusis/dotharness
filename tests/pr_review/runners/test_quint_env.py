import socket
import subprocess

import pytest

from dotharness.pr_review.config import QuintConfig
from dotharness.pr_review.runners import quint_env
from dotharness.pr_review.runners.quint_env import (
    ApalacheServer,
    ApalacheStartError,
    apalache_server,
    check_quint_availability,
    free_port,
)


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


# --- per-pass Apalache server (R-6.1, OD-12) ---


class _Handle:
    def __init__(self):
        self.stopped = 0

    def stop(self):
        self.stopped += 1


def test_free_port_returns_a_bindable_port():
    port = free_port()
    assert 0 < port < 65536
    with socket.socket() as sock:
        sock.bind(("localhost", port))


def test_server_started_once_with_picked_port_and_stopped():
    handle, started = _Handle(), []
    with apalache_server(
        QuintConfig(), java_available=True, pick_port=lambda: 4321, start=lambda p: started.append(p) or handle
    ) as server:
        assert server == ApalacheServer(endpoint="localhost:4321")
        assert handle.stopped == 0
    assert started == [4321]
    assert handle.stopped == 1


def test_server_stopped_when_body_raises():
    handle = _Handle()
    with (
        pytest.raises(RuntimeError),
        apalache_server(QuintConfig(), java_available=True, pick_port=lambda: 1, start=lambda p: handle),
    ):
        raise RuntimeError("boom")
    assert handle.stopped == 1


@pytest.mark.parametrize(("verify", "java"), [(False, True), (True, False), (False, False)])
def test_no_server_unless_verify_and_java(verify, java):
    def start(port):
        raise AssertionError("must not start")  # noqa: TRY003

    with apalache_server(QuintConfig(verify=verify), java_available=java, start=start) as server:
        assert server == ApalacheServer()


@pytest.mark.parametrize("exc", [ApalacheStartError("x"), OSError("port taken")])
def test_start_failure_yields_failed_server_without_retry(exc):
    calls = []

    def start(port):
        calls.append(port)
        raise exc

    with apalache_server(QuintConfig(), java_available=True, pick_port=lambda: 7, start=start) as server:
        assert server == ApalacheServer(failed=True)
    assert calls == [7]


def test_start_failure_log_has_no_argv_or_port(caplog):
    def start(port):
        raise ApalacheStartError("secret-detail")

    with (
        caplog.at_level("INFO"),
        apalache_server(QuintConfig(), java_available=True, pick_port=lambda: 6543, start=start),
    ):
        pass
    text = caplog.text
    assert "secret-detail" not in text and "6543" not in text and "apalache-mc" not in text


def test_start_apalache_server_missing_binary_raises(monkeypatch):
    def popen(*a, **k):
        raise FileNotFoundError("apalache-mc")

    monkeypatch.setattr(quint_env.subprocess, "Popen", popen)
    with pytest.raises(ApalacheStartError):
        quint_env.start_apalache_server(1234)


def test_start_apalache_server_early_exit_raises(monkeypatch):
    class Proc:
        pid = 4321

        def poll(self):
            return 98

    monkeypatch.setattr(quint_env.subprocess, "Popen", lambda *a, **k: Proc())
    with pytest.raises(ApalacheStartError):
        quint_env.start_apalache_server(1234)


def test_start_apalache_server_command_line(monkeypatch):
    seen = []

    class Proc:
        pid = 4321

        def poll(self):
            return None

        def terminate(self):
            seen.append("terminate")

        def wait(self, timeout=None):
            pass

    def popen(argv, **k):
        seen.append(argv)
        return Proc()

    class _Conn:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(quint_env.subprocess, "Popen", popen)
    monkeypatch.setattr(quint_env.socket, "create_connection", lambda *a, **k: _Conn())
    monkeypatch.setattr(quint_env, "killpg", lambda pgid, sig: seen.append(("killpg", pgid, sig.name)))
    handle = quint_env.start_apalache_server(1234)
    assert seen[0] == ["apalache-mc", "server", "--port=1234"]
    handle.stop()
    assert seen[1] == ("killpg", 4321, "SIGTERM")
