"""``PiOptions``: all-off defaults, immutability and membership in ``BackendOptions``."""

import dataclasses
import typing

import pytest

from dotharness import ai_backend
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


def test_importable_from_ai_backend() -> None:
    assert ai_backend.PiOptions is PiOptions
    assert "PiOptions" in ai_backend.__all__


def test_member_of_backend_options() -> None:
    assert PiOptions in typing.get_args(ai_backend.BackendOptions)
