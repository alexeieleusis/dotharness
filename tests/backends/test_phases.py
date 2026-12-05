"""Tests for the per-phase resolver and its record."""

import dataclasses

import pytest

from dotharness.backends import BackendName
from dotharness.backends.phases import PhaseResolution, resolve_phase

VALID = ("plan", "build", "ci_fix")
SECTION = "agent.phases"


def resolve(phases=None, phase="build", tool_backend=None, default="claude", valid=VALID, section=SECTION):
    return resolve_phase(phases or {}, phase, tool_backend, default, valid, section)


def test_phase_override_wins():
    got = resolve({"build": {"backend": "pi", "model": "m1"}}, tool_backend="opencode")
    assert (got.phase, got.backend, got.model, got.source) == ("build", "pi", "m1", "phase")


def test_tool_level_beats_default():
    got = resolve({"plan": {"backend": "pi"}}, tool_backend="opencode")
    assert (got.backend, got.model, got.source) == ("opencode", None, "tool-level")


def test_tool_default_last():
    got = resolve({"plan": {"backend": "pi"}})
    assert (got.backend, got.model, got.source) == ("claude", None, "tool default")


def test_empty_map_is_todays_behaviour():
    assert resolve().source == "tool default"
    assert resolve(tool_backend="pi") == PhaseResolution("build", BackendName.PI, None, "tool-level")


def test_model_only_entry_keeps_model_and_lower_level_backend():
    got = resolve({"build": {"model": "m"}}, tool_backend="pi")
    assert (got.backend, got.model, got.source) == ("pi", "m", "tool-level")
    got = resolve({"build": {"model": "m"}})
    assert (got.backend, got.model, got.source) == ("claude", "m", "tool default")


def test_unknown_phase_key_anywhere_in_map():
    with pytest.raises(ValueError) as exc:
        resolve({"plna": {"backend": "pi"}})
    msg = str(exc.value)
    assert SECTION in msg and "plna" in msg
    assert all(k in msg for k in VALID)


def test_unresolvable_phase_key():
    with pytest.raises(ValueError) as exc:
        resolve(phase="nope")
    assert "nope" in str(exc.value) and SECTION in str(exc.value)


@pytest.mark.parametrize(
    "kwargs, needle",
    [
        ({"phases": {"build": {"backend": "codex"}}}, "codex"),
        ({"phases": {"plan": {"backend": "codex"}}}, "codex"),
        ({"tool_backend": "codex"}, "codex"),
        ({"default": "codex"}, "codex"),
    ],
)
def test_unknown_backend_raises(kwargs, needle):
    with pytest.raises(ValueError) as exc:
        resolve(**kwargs)
    msg = str(exc.value)
    assert needle in msg and SECTION in msg and "'claude', 'opencode' or 'pi'" in msg


def test_unknown_backend_message_names_phase():
    with pytest.raises(ValueError, match=r"agent\.phases\.build"):
        resolve({"build": {"backend": "codex"}})


def test_empty_model_raises():
    with pytest.raises(ValueError, match=r"agent\.phases\.build"):
        resolve({"build": {"backend": "pi", "model": ""}})


@pytest.mark.parametrize("model", [3, None, ["m"]])
def test_non_string_model_raises(model):
    with pytest.raises(ValueError):
        resolve({"build": {"model": model}})


def test_timeout_is_rejected():
    with pytest.raises(ValueError, match="timeout"):
        resolve({"build": {"backend": "pi", "timeout": 5}})


def test_entry_must_be_a_table():
    with pytest.raises(ValueError):
        resolve({"build": "pi"})


def test_record_equality_hash_and_frozen():
    a = PhaseResolution("build", BackendName.PI, "m", "phase")
    b = resolve({"build": {"backend": "pi", "model": "m"}})
    assert a == b and hash(a) == hash(b) and len({a, b}) == 1
    assert a != PhaseResolution("build", BackendName.PI, None, "phase")
    assert isinstance(b.backend, BackendName) and b.backend == "pi"
    with pytest.raises(dataclasses.FrozenInstanceError):
        a.model = "x"  # ty: ignore[invalid-assignment]
