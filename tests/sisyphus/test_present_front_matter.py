"""Tests for the pure front-matter stripping used by ``present.skill_body``."""

from __future__ import annotations

from dotharness.sisyphus.present import strip_front_matter


def test_strips_front_matter_and_surrounding_newlines() -> None:
    assert strip_front_matter("---\nname: x\n---\n\nBody\nmore\n\n") == "Body\nmore"


def test_without_front_matter_only_trims_newlines() -> None:
    assert strip_front_matter("\nBody\n") == "Body"


def test_unterminated_front_matter_is_kept() -> None:
    assert strip_front_matter("---\nname: x") == "---\nname: x"


def test_empty() -> None:
    assert strip_front_matter("") == ""
