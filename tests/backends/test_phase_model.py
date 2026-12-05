"""Model-support check, its warning in resolve_phase, and with_model."""

import logging
from dataclasses import dataclass

import pytest

from dotharness import backends
from dotharness.backends import BackendName
from dotharness.backends.claude import ClaudeOptions
from dotharness.backends.opencode import OpencodeOptions
from dotharness.backends.phases import resolve_phase, supports_model, with_model
from dotharness.backends.pi import PiOptions

VALID = ("plan", "build")


@dataclass(frozen=True)
class _NoModelOptions:
    effort: str = "low"


class _NoModelBackend:
    """Stand-in for a backend whose options have no model field."""

    def __init__(self, real: backends.Backend) -> None:
        self._real = real
        self.options_type = _NoModelOptions

    def __getattr__(self, attr: str) -> object:
        return getattr(self._real, attr)


@pytest.fixture
def stand_in(monkeypatch: pytest.MonkeyPatch) -> BackendName:
    registry = dict(backends._REGISTRY)
    registry["pi"] = _NoModelBackend(registry["pi"])  # ty: ignore[invalid-assignment]
    monkeypatch.setattr(backends, "_REGISTRY", registry)
    return BackendName.PI


def _warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.levelno == logging.WARNING]


def test_supports_model_true_for_every_registered_backend() -> None:
    assert all(supports_model(n) for n in backends.names())


def test_supports_model_false_for_stand_in(stand_in: BackendName) -> None:
    assert supports_model(stand_in) is False
    assert supports_model("claude") is True


def test_unsupported_model_warns_once_and_returns_result(
    stand_in: BackendName, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        result = resolve_phase(
            {"plan": {"backend": "pi", "model": "m1"}}, "plan", None, "claude", VALID, "agent.phases"
        )
    assert (result.phase, result.backend, result.model, result.source) == ("plan", stand_in, "m1", "phase")
    (record,) = _warnings(caplog)
    message = record.getMessage()
    assert "agent.phases" in message
    assert "plan" in message
    assert "pi" in message
    assert "ignored" in message


def test_unsupported_model_warns_for_tool_level_backend(
    stand_in: BackendName, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        result = resolve_phase({"build": {"model": "m"}}, "build", "pi", "claude", VALID, "s")
    assert result.backend == stand_in
    assert len(_warnings(caplog)) == 1


def test_no_warning_without_model(stand_in: BackendName, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        resolve_phase({"plan": {"backend": "pi"}}, "plan", None, "claude", VALID, "s")
        resolve_phase({}, "plan", "pi", "claude", VALID, "s")
    assert _warnings(caplog) == []


def test_empty_model_does_not_warn(stand_in: BackendName, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING), pytest.raises(ValueError, match="must not be empty"):
        resolve_phase({"plan": {"backend": "pi", "model": ""}}, "plan", None, "claude", VALID, "s")
    assert _warnings(caplog) == []


def test_supported_model_does_not_warn(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        for name in backends.names():
            resolve_phase({"plan": {"backend": name, "model": "m"}}, "plan", None, "claude", VALID, "s")
    assert _warnings(caplog) == []


def test_with_model_unchanged_for_options_without_model() -> None:
    options = _NoModelOptions()
    assert with_model(options, "m") is options


@pytest.mark.parametrize("options_type", [ClaudeOptions, OpencodeOptions, PiOptions])
def test_with_model_sets_model(options_type: type) -> None:
    options = options_type()
    updated = with_model(options, "m")
    assert updated.model == "m"
    assert updated is not options
    assert options.model is None


@pytest.mark.parametrize("options_type", [ClaudeOptions, OpencodeOptions, PiOptions])
def test_with_model_none_returns_same_object(options_type: type) -> None:
    options = options_type(model="keep")
    assert with_model(options, None) is options


def test_with_model_replaces_profile_model() -> None:
    assert with_model(ClaudeOptions(model="old"), "new").model == "new"
