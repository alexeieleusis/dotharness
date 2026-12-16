"""Pure prompt-section builders and test-layer helpers shared by the PR-level review runners.

Moved as-is out of ``common`` (which re-exports every name): no I/O beyond reading a file's line count in
``build_file_review_section``, and no host or git access.
"""

import os
from dataclasses import dataclass

from dotharness.code_host import ChangeRequest


@dataclass(frozen=True)
class LinkedTicket:
    """A ticket a change request answers, as the traceability prompt renders it.

    ``repo`` is display text only (``Repository.display_name`` of a work item's repository, or ``"Linear"``).
    ``source`` is ``"closing_keyword"``, ``"comment"``, ``"linear_linkback"`` or ``"body"``.
    """

    number: int | str
    repo: str
    title: str
    body: str
    source: str


def _build_prior_findings_section(
    prior_flagged_locations: list[tuple[str, int]], findings_label: str, comment_label: str
) -> str:
    """Shared by every PR-level pass's prompt builder (design review, requirement-
    traceability review, ...): renders prior_flagged_locations as a "## Already-flagged
    ... findings" section telling the backend not to re-flag them, or "" when empty."""
    if not prior_flagged_locations:
        return ""
    locations = "\n".join(f"- {path}:{line}" for path, line in prior_flagged_locations)
    return (
        f"\n\n## Already-flagged {findings_label} findings\n"
        f"The following file/line locations already have an inline {comment_label} comment "
        f"from a previous attempt on this PR. Do not post a new inline comment for any of "
        f"them:\n{locations}"
    )


def _build_pr_metadata_trailer(
    pr_url: str,
    pr_number: int,
    repo_name: str,
    commit_sha: str,
    pr_description: str | None,
    vibe_heal_context: str | None,
) -> str:
    """Shared by every PR-level pass's prompt builder: the PR URL/number/repo/commit
    line, plus the optional description and static-analysis sections that follow it."""
    return (
        f"\n\nPR URL: {pr_url}\nPR number: {pr_number}\n"
        f"Repo: {repo_name}\nCommit: {commit_sha}"
        + (f"\n\n{pr_description}" if pr_description else "")
        + (f"\n\n## Static Analysis\n{vibe_heal_context}" if vibe_heal_context else "")
    )


def build_summary_prompt(
    summary_instructions: str,
    extra_knowledge: str | None,
    pr_url: str,
    pr_number: int,
    repo_name: str,
    files: list[str],
    pr_description: str | None,
    vibe_heal_context: str | None,
) -> str:
    """Shared by self_review.py and review_requested.py: the summary pass's prompt (instructions, optional
    review guide, PR URL/number/repo, reviewed files, then the optional description and static analysis)."""
    return (
        summary_instructions
        + (f"\n\n## Additional Review Guide\n{extra_knowledge}" if extra_knowledge else "")
        + f"\n\nPR URL: {pr_url}\nPR number: {pr_number}\n"
        + f"Repo: {repo_name}\nFiles reviewed:\n"
        + "\n".join(files)
        + (f"\n\n{pr_description}" if pr_description else "")
        + (f"\n\n## Static Analysis\n{vibe_heal_context}" if vibe_heal_context else "")
    )


def build_traceability_review_prompt(
    traceability_instructions: str,
    extra_knowledge: str | None,
    diff_sections: str,
    pr: ChangeRequest,
    pr_number: int,
    repo_name: str,
    commit_sha: str,
    pr_description: str | None,
    vibe_heal_context: str | None,
    prior_flagged_locations: list[tuple[str, int]],
    tickets: list[LinkedTicket],
    early_comment_context: str,
) -> str:
    """Shared by self_review.py and review_requested.py, mirroring
    build_design_review_prompt's shape (requirement-traceability-requirements.md §7.1).
    Only ever called once resolve_linked_tickets has already found at least one ticket —
    callers post the "no linked ticket found" comment directly instead of building this
    prompt when there are none (§7.3). `tickets` and `early_comment_context` become the
    `## Linked Ticket(s)`/`## Early PR Comments` sections review-traceability.md expects
    as input; prior_flagged_locations becomes `## Already-flagged scope-creep findings`,
    same shape as build_design_review_prompt's equivalent section."""
    tickets_section = "\n\n## Linked Ticket(s)\n" + "\n\n".join(
        f"### #{t.number} ({t.repo}) — source: {t.source}\n**Title:** {t.title}\n\n{t.body}" for t in tickets
    )
    early_comments_section = f"\n\n## Early PR Comments\n{early_comment_context}" if early_comment_context else ""
    prior_findings_section = _build_prior_findings_section(
        prior_flagged_locations, "scope-creep", "traceability-review"
    )
    return (
        traceability_instructions
        + (f"\n\n## Additional Review Guide\n{extra_knowledge}" if extra_knowledge else "")
        + tickets_section
        + early_comments_section
        + diff_sections
        + prior_findings_section
        + _build_pr_metadata_trailer(pr.url, pr_number, repo_name, commit_sha, pr_description, vibe_heal_context)
    )


def count_diff_lines(diff: str) -> int:
    """The number of added + removed lines in a unified diff: every line starting with
    + or -, excluding the +++/--- file headers. The same count build_file_review_section
    uses to decide whether a diff covers most of a file, extracted so consumers that gate
    on changed-line size (regret-review's bugfix-shaped gate) share the rule instead of
    re-implementing it."""
    return sum(1 for line in diff.splitlines() if line.startswith(("+", "-")) and not line.startswith(("+++", "---")))


def build_file_review_section(file: str, diff: str, abs_path: str) -> str:
    """Return the file section for the review prompt.

    If the file is new or the diff covers ≥75% of the file's lines, omit the diff
    and ask the reviewer to look at the full file instead.
    """
    file_ref = f"@{abs_path}" if os.path.exists(abs_path) else ""

    omit = False
    reason = ""

    if file_ref:
        if "--- /dev/null" in diff:
            omit = True
            reason = "This is a new file — the diff is the entire file."
        else:
            diff_lines = count_diff_lines(diff)
            try:
                with open(abs_path, encoding="utf-8", errors="replace") as fh:
                    total_lines = sum(1 for _ in fh)
            except Exception:
                total_lines = 0
            if total_lines > 0 and diff_lines >= total_lines * 3 / 4:
                omit = True
                pct = diff_lines * 100 // total_lines
                reason = f"The diff touches {diff_lines} of {total_lines} lines ({pct}% of the file)."

    if omit:
        note = f"Note: {reason} The diff has been omitted. Please review the whole file instead."
        return f"\n\n{file_ref}\n\n## File: {file}\n{note}"
    return f"\n\n{file_ref}\n\n## Diff for {file}\n{diff}"


def build_design_review_prompt(
    design_instructions: str,
    extra_knowledge: str | None,
    diff_sections: str,
    pr: ChangeRequest,
    pr_number: int,
    repo_name: str,
    commit_sha: str,
    pr_description: str | None,
    vibe_heal_context: str | None,
    prior_flagged_locations: list[tuple[str, int]],
) -> str:
    """Shared by self_review.py and review_requested.py so the design pass's prompt
    shape lives in one place rather than being assembled twice.

    prior_flagged_locations (design-review-requirements.md §7.1) is required, not
    optional: callers must fetch it via get_design_review_flagged_locations on every
    invocation, since it's what lets a retry after a partial failure skip re-flagging
    inline findings it already posted."""
    prior_findings_section = _build_prior_findings_section(prior_flagged_locations, "design", "design-review")
    return (
        design_instructions
        + (f"\n\n## Additional Review Guide\n{extra_knowledge}" if extra_knowledge else "")
        + diff_sections
        + prior_findings_section
        + _build_pr_metadata_trailer(pr.url, pr_number, repo_name, commit_sha, pr_description, vibe_heal_context)
    )


def build_conventions_review_prompt(
    conventions_instructions: str,
    convention_text: str,
    diff_sections: str,
    pr: ChangeRequest,
    pr_number: int,
    repo_name: str,
    commit_sha: str,
    pr_description: str | None,
    vibe_heal_context: str | None,
    prior_flagged_locations: list[tuple[str, int]],
) -> str:
    """Prompt for the conventions-review pass, in the shape of build_design_review_prompt.
    convention_text is the (already size-reduced) output of the convention discovery step,
    injected as the only source of rules. prior_flagged_locations is required for the same
    reason as in the design pass: it lets a retry skip re-flagging inline findings."""
    prior_findings_section = _build_prior_findings_section(prior_flagged_locations, "convention", "conventions-review")
    return (
        conventions_instructions
        + f"\n\n## Repository Conventions\n{convention_text}"
        + diff_sections
        + prior_findings_section
        + _build_pr_metadata_trailer(pr.url, pr_number, repo_name, commit_sha, pr_description, vibe_heal_context)
    )


_TEST_FILE_SEGMENTS = frozenset({"test", "tests"})
_TEST_FILE_SUFFIXES = ("_test.py", ".test.ts", ".test.tsx", ".test.js", ".spec.ts", ".spec.js")
_TEST_LAYER_NONE_SENTINEL = "NONE"
# Returned by run_test_layer_pass when the backend timed out or exited non-zero, so a failed pass
# is distinguishable from a pass that found nothing (None).
TEST_LAYER_FAILED = "\0test-layer-pass-failed\0"


def is_test_file_path(path: str) -> bool:
    """Path-convention heuristic that only gates the test-layer pass's backend call (the
    prompt, not this function, decides layers): any directory segment named test/tests, or a
    filename starting with test_ or ending in a common test suffix."""
    parts = path.split("/")
    name = parts[-1]
    return (
        any(segment in _TEST_FILE_SEGMENTS for segment in parts[:-1])
        or name in _TEST_FILE_SEGMENTS
        or name.startswith("test_")
        or name.endswith(_TEST_FILE_SUFFIXES)
    )


def has_test_and_non_test_files(files: list[str]) -> bool:
    """True when the changed files include both a test file and a non-test file; otherwise the
    test-layer pass has nothing to compare and needs no backend call."""
    kinds = {is_test_file_path(f) for f in files}
    return kinds == {True, False}


def parse_test_layer_reply(reply: str) -> str | None:
    """The test-layer backend's reply is its summary text for the Design Review comment, or
    nothing / NONE when it has no findings (None here). The sentinel is matched on the last
    non-empty line so agent preamble before a trailing NONE is not mistaken for a finding."""
    text = reply.strip()
    if not text:
        return None
    last_line = text.splitlines()[-1]
    if last_line.strip(" .!`*").upper() == _TEST_LAYER_NONE_SENTINEL:
        return None
    return text


def build_test_layer_section(enabled: bool, summary: str | None) -> str:
    """Appended to the design instructions so the design backend's single PR-level comment is the
    record that the test-layer pass ran. Empty when the pass is disabled (prompt unchanged)."""
    if not enabled:
        return ""
    if summary is None:
        return (
            "\n\n## Test Layers\n"
            "The separate test-layer pass found nothing to report. Omit the `## Test Layers` "
            "subsection from your PR-level comment entirely."
        )
    if summary == TEST_LAYER_FAILED:
        return (
            "\n\n## Test Layers\n"
            "The separate test-layer pass could NOT run (backend failure or timeout), so its result is "
            "unknown. Do not say it found no issues. Include a `## Test Layers` subsection in your "
            "PR-level comment. The subsection must state that the test-layer review did not complete "
            "and needs a re-run."
        )
    return (
        "\n\n## Test Layers\n"
        "A separate test-layer pass has already run and posted its own inline comments. Include the "
        "text between the lines below verbatim in your single `# Design Review` PR-level comment. "
        "Add a `## Test Layers` subheading after your design summary and before the marker. Do not "
        "re-post those inline findings.\n\n"
        f"---\n{summary}\n---"
    )
