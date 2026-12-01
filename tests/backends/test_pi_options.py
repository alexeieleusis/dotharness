"""``PiOptions``: all-off defaults, and immutability."""

import dataclasses

import pytest

from dotharness.backends.pi import PiOptions


def test_defaults_are_all_off() -> None:
    options = PiOptions()
    assert options.model is None
    assert options.thinking is None
    assert options.no_session is False
    assert options.no_context_files is False
    assert options.no_tools is False


def test_is_frozen() -> None:
    with pytest.raises(dataclasses.FrozenInstanceError):
        setattr(PiOptions(), "model", "x")  # noqa: B010
