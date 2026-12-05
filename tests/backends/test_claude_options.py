"""``ClaudeOptions``: model default, and immutability."""

import dataclasses

import pytest

from dotharness.backends.claude import ClaudeOptions


def test_model_defaults_to_none() -> None:
    assert ClaudeOptions().model is None


def test_is_frozen() -> None:
    with pytest.raises(dataclasses.FrozenInstanceError):
        setattr(ClaudeOptions(), "model", "x")  # noqa: B010
