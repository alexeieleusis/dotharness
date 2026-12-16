"""Prompt templates name no host; the reference host's variables render today's text byte for byte."""

import re
from pathlib import Path

import pytest

from dotharness.code_host.limits import DISCLAIMER
from dotharness.code_host.prompts import (
    HOST_CLI,
    HOST_DISCLAIMER,
    HOST_VARIABLES,
    OPTIONAL_HOST_VARIABLES,
    PromptVariableError,
    render_prompt,
)
from dotharness.code_host.reference import PROMPT_VARIABLES, PROMPT_VARIABLES_NO_DISCLAIMER
from dotharness.code_host.testing import InMemoryCodeHost
from dotharness.pr_review.runners.local_review.prompts import build_file_prompt

REPO_ROOT = Path(__file__).resolve().parents[2]
TEMPLATES = REPO_ROOT / "src" / "dotharness" / "knowledge" / "pr-review"
BASELINE = REPO_ROOT / "tests" / "data" / "prompt_baseline"  # The files as they were before the variables.
ACTION_PROMPTS = (
    "review-summary.md",
    "review-file.md",
    "review-design.md",
    "review-conventions.md",
    "review-traceability.md",
    "focused-review.md",
    "address-comment.md",
)
PROHIBITION_PROMPTS = (
    "local-review-file.md",
    "local-review-design.md",
    "local-review-summary.md",
    "local-review-conventions.md",
    "local-address-finding.md",
    "review-regret.md",
)
ALL_PROMPTS = ACTION_PROMPTS + PROHIBITION_PROMPTS
BASELINE_NO_DISCLAIMER = REPO_ROOT / "tests" / "data" / "prompt_baseline_no_disclaimer"
REVIEW_MARKERS = {
    "review-file.md": "<!-- dotharness-review-inline -->",
    "review-design.md": "<!-- dotharness-review-design -->",
    "review-conventions.md": "<!-- dotharness-review-conventions -->",
    "review-traceability.md": "<!-- dotharness-review-traceability -->",
    "review-test-layers.md": "<!-- dotharness-review-design -->",
}


def _read(path: Path) -> str:
    return path.read_bytes().decode("utf-8")


def test_baseline_covers_every_changed_prompt() -> None:
    assert {p.name for p in BASELINE.glob("*.md")} == set(ALL_PROMPTS)


@pytest.mark.parametrize("name", ALL_PROMPTS)
def test_reference_rendering_equals_the_frozen_baseline(name: str) -> None:
    assert render_prompt(_read(TEMPLATES / name), PROMPT_VARIABLES) == _read(BASELINE / name)


@pytest.mark.parametrize("name", ALL_PROMPTS)
def test_template_names_no_gh_and_declares_what_it_uses(name: str) -> None:
    text = _read(TEMPLATES / name)
    assert not re.search(r"\bgh\b", text)
    declared = set(text.split("\n", 1)[0].removeprefix("<!-- host-variables: ").removesuffix(" -->").split(", "))
    assert declared <= HOST_VARIABLES
    assert re.search(r"\bgh\b", _read(BASELINE / name))


@pytest.mark.parametrize("name", PROHIBITION_PROMPTS)
def test_prohibition_prompts_use_only_the_cli_name(name: str) -> None:
    assert _read(TEMPLATES / name).startswith(f"<!-- host-variables: {HOST_CLI} -->\n\n")


def test_render_is_idempotent_and_leaves_plain_text() -> None:
    rendered = render_prompt(_read(TEMPLATES / "review-summary.md"), PROMPT_VARIABLES)
    assert render_prompt(rendered, PROMPT_VARIABLES) == rendered
    assert render_prompt("no preamble <host-cli>", PROMPT_VARIABLES) == "no preamble <host-cli>"


def test_render_uses_the_variables_the_host_supplies() -> None:
    text = "<!-- host-variables: host-cli -->\n\nRun <host-cli> now."
    assert render_prompt(text, {"host-cli": "tool"}) == "Run tool now."


@pytest.mark.parametrize(
    ("text", "values"),
    [
        ("<!-- host-variables: host-cli -->\n\nNothing used.", {"host-cli": "x"}),
        ("<!-- host-variables: host-cli -->\n\n<host-cli> <host-other>", {"host-cli": "x", "host-other": "y"}),
        ("<!-- host-variables: host-cli -->\n\n<host-cli>", {}),
    ],
)
def test_render_rejects_mismatched_or_unsupplied_variables(text: str, values: dict[str, str]) -> None:
    with pytest.raises(PromptVariableError):
        render_prompt(text, values)


def test_local_review_builders_render_the_template() -> None:
    template = render_prompt(_read(TEMPLATES / "local-review-file.md"), PROMPT_VARIABLES)
    baseline = _read(BASELINE / "local-review-file.md")
    out = (REPO_ROOT / "out.md").resolve()
    expected = baseline.replace("{OUTPUT_FILE}", str(out)) + "\n\nSECTION\n\nCTX"
    assert build_file_prompt(template, out, "\n\nSECTION", "\n\nCTX") == expected


def test_render_keeps_runner_placeholders_in_host_values() -> None:
    text = '<!-- host-variables: host-post-inline-comment-cmd -->\n\n<host-post-inline-comment-cmd>"x"'
    rendered = render_prompt(text, {"host-post-inline-comment-cmd": PROMPT_VARIABLES["host-post-inline-comment-cmd"]})
    assert "{REPO}" in rendered
    assert "{PR_NUMBER}" in rendered
    assert "{COMMIT}" in rendered
    assert "<host-" not in rendered


@pytest.mark.parametrize("name", ["review-file.md", "review-design.md", "review-traceability.md"])
def test_inline_comment_flags_come_from_the_host(name: str) -> None:
    text = _read(TEMPLATES / name)
    assert not re.search(r"\s-[fF]\s", text)
    fake = {**PROMPT_VARIABLES, "host-post-inline-comment-cmd": "fake-post --inline"}
    rendered = render_prompt(text, fake)
    assert "fake-post --inline" in rendered
    assert not re.search(r"\s-[fF]\s", rendered)


async def test_prompt_variables_come_from_the_active_host() -> None:
    fake = {**PROMPT_VARIABLES, "host-post-inline-comment-cmd": "fake-post --inline"}
    host = InMemoryCodeHost(prompt_variables=fake)
    variables = await host.code_host().discussion.prompt_variables()
    rendered = render_prompt(_read(TEMPLATES / "review-file.md"), variables)
    assert "fake-post --inline" in rendered
    assert "gh api" not in rendered
    assert await InMemoryCodeHost().code_host().discussion.prompt_variables() == PROMPT_VARIABLES


def test_reference_host_supplies_exactly_the_valid_variables() -> None:
    assert PROMPT_VARIABLES.keys() == HOST_VARIABLES
    assert PROMPT_VARIABLES_NO_DISCLAIMER.keys() | OPTIONAL_HOST_VARIABLES == HOST_VARIABLES


def test_render_rejects_a_declared_name_outside_the_valid_set() -> None:
    with pytest.raises(PromptVariableError):
        render_prompt("<!-- host-variables: host-bogus -->\n\n<host-bogus>", {"host-bogus": "x"})


_PREAMBLE = "<!-- host-variables: host-disclaimer -->\n\n"
_BLOCK = "Before.\n\n<!-- if host-disclaimer -->\nEnd with: <host-disclaimer>\n<!-- endif host-disclaimer -->\nAfter.\n"


def test_disclaimer_variable_is_declared_and_valued() -> None:
    assert HOST_DISCLAIMER in HOST_VARIABLES
    assert PROMPT_VARIABLES[HOST_DISCLAIMER] == DISCLAIMER
    assert {HOST_DISCLAIMER} == OPTIONAL_HOST_VARIABLES


async def test_the_fake_supplies_the_disclaimer() -> None:
    variables = await InMemoryCodeHost().code_host().discussion.prompt_variables()
    assert variables[HOST_DISCLAIMER] == DISCLAIMER


def test_no_disclaimer_map_is_the_reference_map_minus_the_disclaimer() -> None:
    assert {k: v for k, v in PROMPT_VARIABLES.items() if k != HOST_DISCLAIMER} == PROMPT_VARIABLES_NO_DISCLAIMER
    assert set(PROMPT_VARIABLES_NO_DISCLAIMER) | OPTIONAL_HOST_VARIABLES == HOST_VARIABLES


def test_render_substitutes_the_disclaimer() -> None:
    out = render_prompt(_PREAMBLE + "Say <host-disclaimer>", {HOST_DISCLAIMER: DISCLAIMER})
    assert out == f"Say {DISCLAIMER}"


def test_block_is_kept_without_its_markers_when_supplied() -> None:
    out = render_prompt(_PREAMBLE + _BLOCK, {HOST_DISCLAIMER: DISCLAIMER})
    assert out == f"Before.\n\nEnd with: {DISCLAIMER}\nAfter.\n"


def test_block_is_dropped_whole_when_not_supplied() -> None:
    out = render_prompt(_PREAMBLE + _BLOCK, {})
    assert out == "Before.\n\nAfter.\n"
    assert "host-disclaimer" not in out
    assert "if" not in out.replace("After", "").replace("Before", "")
    assert "\n\n\n" not in out
    assert render_prompt(_PREAMBLE + _BLOCK, PROMPT_VARIABLES_NO_DISCLAIMER) == out


def test_block_at_end_of_file_without_trailing_newline() -> None:
    text = _PREAMBLE + "A\n<!-- if host-disclaimer -->\n<host-disclaimer>\n<!-- endif host-disclaimer -->"
    assert render_prompt(text, {}) == "A\n"
    assert render_prompt(text, {HOST_DISCLAIMER: "D"}) == "A\nD\n"


@pytest.mark.parametrize(
    "text",
    [
        "<!-- host-variables: host-cli -->\n\n<!-- if host-cli -->\n<host-cli>\n<!-- endif host-cli -->\n",
        _PREAMBLE + "<!-- if host-disclaimer -->\n<host-disclaimer>\n",
        _PREAMBLE + "<host-disclaimer>\n<!-- endif host-disclaimer -->\n",
        _PREAMBLE
        + "<!-- if host-disclaimer -->\n<!-- if host-disclaimer -->\n<host-disclaimer>\n<!-- endif host-disclaimer -->\n",
        _PREAMBLE + "no use here\n",
    ],
)
def test_malformed_blocks_and_unused_disclaimer_raise(text: str) -> None:
    with pytest.raises(PromptVariableError):
        render_prompt(text, {HOST_DISCLAIMER: DISCLAIMER, HOST_CLI: "x"})
    with pytest.raises(PromptVariableError):
        render_prompt(text, {HOST_CLI: "x"})


def test_optional_variable_used_outside_a_block_raises_when_unsupplied() -> None:
    with pytest.raises(PromptVariableError):
        render_prompt(_PREAMBLE + "Say <host-disclaimer>", {})


def test_non_optional_declared_name_missing_still_raises() -> None:
    with pytest.raises(PromptVariableError):
        render_prompt("<!-- host-variables: host-cli -->\n\n<host-cli>", PROMPT_VARIABLES_NO_DISCLAIMER_WITHOUT_CLI)


PROMPT_VARIABLES_NO_DISCLAIMER_WITHOUT_CLI = {k: v for k, v in PROMPT_VARIABLES.items() if k != HOST_CLI}


def _declares_disclaimer(name: str) -> bool:
    return "host-disclaimer" in _read(TEMPLATES / name).split("\n", 1)[0]


def test_no_disclaimer_baseline_covers_every_prompt_that_declares_it() -> None:
    expected = {name for name in ALL_PROMPTS if _declares_disclaimer(name)}
    assert {p.name for p in BASELINE_NO_DISCLAIMER.glob("*.md")} == expected


@pytest.mark.parametrize("name", sorted(p.name for p in BASELINE_NO_DISCLAIMER.glob("*.md")))
def test_reference_rendering_without_disclaimer_equals_the_frozen_baseline(name: str) -> None:
    rendered = render_prompt(_read(TEMPLATES / name), PROMPT_VARIABLES_NO_DISCLAIMER)
    assert rendered == _read(BASELINE_NO_DISCLAIMER / name)


@pytest.mark.parametrize("name", sorted(REVIEW_MARKERS))
def test_review_prompt_asks_for_the_disclaimer_after_the_marker(name: str) -> None:
    marker = REVIEW_MARKERS[name]
    template = _read(TEMPLATES / name)
    enabled = render_prompt(template, PROMPT_VARIABLES)
    assert DISCLAIMER in enabled
    # review-design.md also shows the disclaimer in its three example commands.
    assert enabled.count(DISCLAIMER) == (4 if name == "review-design.md" else 1)
    assert marker in enabled
    assert enabled.index(marker) < enabled.index(DISCLAIMER)
    assert "to the end of the body" not in enabled
    assert "<host-disclaimer>" not in enabled


@pytest.mark.parametrize("name", sorted(REVIEW_MARKERS))
def test_review_prompt_without_disclaimer_never_mentions_it(name: str) -> None:
    disabled = render_prompt(_read(TEMPLATES / name), PROMPT_VARIABLES_NO_DISCLAIMER)
    assert REVIEW_MARKERS[name] in disabled
    assert DISCLAIMER not in disabled
    assert "disclaimer" not in disabled.lower()
    assert "automated tool" not in disabled
    assert "<!-- if" not in disabled
    assert "<!-- endif" not in disabled
    assert "\n\n\n" not in disabled


SUMMARY_FOCUSED_ADDRESS = ("review-summary.md", "focused-review.md", "address-comment.md")
FOCUSED_MARKER = "<Marker>"


@pytest.mark.parametrize("name", SUMMARY_FOCUSED_ADDRESS)
def test_summary_focused_and_address_prompts_ask_for_the_disclaimer_last(name: str) -> None:
    enabled = render_prompt(_read(TEMPLATES / name), PROMPT_VARIABLES)
    # focused-review.md also shows the disclaimer in its two `gh api` example bodies.
    assert enabled.count(DISCLAIMER) == (3 if name == "focused-review.md" else 1)
    assert "blank line" in enabled
    assert "last" in enabled[enabled.index(DISCLAIMER) - 80 : enabled.index(DISCLAIMER) + 200]
    assert "<host-disclaimer>" not in enabled


@pytest.mark.parametrize("name", SUMMARY_FOCUSED_ADDRESS)
def test_summary_focused_and_address_prompts_without_disclaimer_never_mention_it(name: str) -> None:
    disabled = render_prompt(_read(TEMPLATES / name), PROMPT_VARIABLES_NO_DISCLAIMER)
    assert DISCLAIMER not in disabled
    assert "disclaimer" not in disabled.lower()
    assert "automated tool" not in disabled
    assert "<!-- if" not in disabled
    assert "<!-- endif" not in disabled
    assert "\n\n\n" not in disabled


def test_focused_review_keeps_the_marker_requirement_and_orders_it_before_the_disclaimer() -> None:
    template = _read(TEMPLATES / "focused-review.md")
    for variables in (PROMPT_VARIABLES, PROMPT_VARIABLES_NO_DISCLAIMER):
        rendered = render_prompt(template, variables)
        assert "Your reply MUST include the marker verbatim." in rendered
        assert rendered.count(FOCUSED_MARKER) == 3
        assert "at the end of the body" not in rendered
        assert "line at the end" not in rendered
    enabled = render_prompt(template, PROMPT_VARIABLES)
    assert enabled.index("After the marker") < enabled.index(DISCLAIMER)
    assert "belongs to that one" in enabled
    assert "immediately before the disclaimer" in enabled
    assert "last line of the text" not in enabled
    assert "last line of the text" in render_prompt(template, PROMPT_VARIABLES_NO_DISCLAIMER)
