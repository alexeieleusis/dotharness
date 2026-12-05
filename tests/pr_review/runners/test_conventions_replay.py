"""Replay of a synthetic pre-review diff through the convention pass prompt builders.

Pure string work: no backend, subprocess or network. "Finding inputs present" means the prompt
carries the case's marker, its hunk text and the reference material a reviewer needs to flag it.
"""

from pathlib import Path

import pytest

from dotharness.pr_review.runners.local_review.prompts import build_conventions_prompt
from dotharness.pr_review.runners.review_sections import build_conventions_review_prompt
from tests.pr_review.runners.runner_support import make_change_request

FIXTURE = Path(__file__).resolve().parents[2] / "data" / "conventions_replay"

# class -> (marker token, hunk text, reference material that must also reach the prompt)
CLASSES = {
    "hook": ("REPLAY_CASE_HOOK", "export function useLocalDebounce", "useDebouncedValue"),
    "layout": ("REPLAY_CASE_LAYOUT", 'flexDirection: "column"', '<Stack gap="md">'),
    "control": ("REPLAY_CASE_CONTROL", '<button className="save-bar-button"', '<Button variant="primary">'),
    "default-prop": ("REPLAY_CASE_DEFAULT_PROP", '<Avatar src={url} size="md" />', 'declares `size = "md"`'),
    "doc-rule": ("REPLAY_CASE_DOC_RULE", "issuedAt.toLocaleDateString()", "REPLAY_RULE_DATE_FORMAT"),
}


def _read(name: str) -> str:
    return (FIXTURE / name).read_text(encoding="utf-8")


def _pr_prompt() -> str:
    pr = make_change_request(7)
    return build_conventions_review_prompt(
        "INSTRUCTIONS",
        "### CONVENTIONS.md\n" + _read("CONVENTIONS.md"),
        "\n\n" + _read("pre-review.diff"),
        pr,
        7,
        "acme/frontend",
        "abc123",
        None,
        None,
        [],
    )


def _local_prompt() -> str:
    return build_conventions_prompt(
        "INSTRUCTIONS {OUTPUT_FILE}",
        Path("out/conventions.md"),
        "### CONVENTIONS.md\n" + _read("CONVENTIONS.md"),
        "\n\n" + _read("pre-review.diff"),
        "\n\nRepo: acme/frontend",
    )


BUILDERS = {"pr": _pr_prompt, "local": _local_prompt}


def test_fixture_has_exactly_one_marker_per_class():
    diff = _read("pre-review.diff")
    assert len(CLASSES) == 5
    for marker, _hunk, _reference in CLASSES.values():
        assert diff.count(marker) == 1


@pytest.mark.parametrize("flow", BUILDERS)
@pytest.mark.parametrize("reuse_class", CLASSES)
def test_conventions_prompt_carries_inputs_for_class(flow, reuse_class):
    marker, hunk, reference = CLASSES[reuse_class]
    prompt = BUILDERS[flow]()
    assert marker in prompt
    assert hunk in prompt
    assert reference in prompt
