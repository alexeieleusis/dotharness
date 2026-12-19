"""Quint review text rules: the harness-posted comment bodies, the mutation-check description, the host command
placeholder fill and the model-file readers. Pure functions and constants, no I/O beyond reading a model file.

Re-exported from ``quint_review`` so that module stays the public surface.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from pathlib import Path

from dotharness.pr_review.runners import quint_analysis
from dotharness.pr_review.runners.common import QUINT_REVIEW_MARKER
from dotharness.pr_review.runners.common.markers import QUINT_INCOMPLETE_MARKER

# D-C1: runs of the pass per PR, counting the first. The last failed run posts the final marked comment.
MAX_ATTEMPTS = 2
# Seconds of budget_minutes held back so the incomplete comment can still be posted (OD-6); at most a tenth of it.
POST_RESERVE_SECONDS = 60.0
_DISCLOSURE = (
    "These findings come from an agent-written model of the change, not from the code itself or from running it."
)

# O-A33-1: the D-15 failure comment is a fixed constant. It names no step, backend or Quint text (FR-7.4, NG8).
FAILURE_COMMENT = (
    "Quint review did not complete: the throwaway model of this change still failed its checks after the repair "
    "attempts, so no result is reported for this pull request."
)

_INVARIANT_RE = re.compile(r"^\s*(?:pure\s+)?val\s+(inv\w*)", re.IGNORECASE | re.MULTILINE)
_OBSERVATION_RE = re.compile(r"^\s*(?:pure\s+)?observation\s+(\w+)", re.MULTILINE)


def _fill_post_placeholders(
    variables: Mapping[str, str], pr_number: int, repo_name: str, commit: str = ""
) -> dict[str, str]:
    """Host command values with ``{PR_NUMBER}``, ``{REPO}`` and ``{COMMIT}`` filled in (each only when known). The
    report agent runs in a temp dir that is not a clone, so it cannot find the repository by itself and would post
    nowhere."""
    fill = {"{PR_NUMBER}": str(pr_number)}
    if repo_name:
        fill["{REPO}"] = repo_name
    if commit:
        fill["{COMMIT}"] = commit
    out = dict(variables)
    for name, value in out.items():
        for placeholder, text in fill.items():
            value = value.replace(placeholder, text)
        out[name] = value
    return out


def _format_elapsed(seconds: float) -> str:
    whole = max(int(seconds), 0)
    hours, rest = divmod(whole, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}h {minutes}m {secs}s"
    return f"{minutes}m {secs}s" if minutes else f"{secs}s"


def incomplete_comment_body(
    checks: Sequence[quint_analysis.CheckRecord], elapsed_seconds: float, *, attempt: int, final: bool
) -> str:
    """The harness-posted comment for a model triage that ended without a report (R-2.1, R-2.4, R-2.7).

    Only the check names the harness itself chose appear (no Quint output). The non-final comment carries
    QUINT_INCOMPLETE_MARKER, the final one QUINT_REVIEW_MARKER, so only the final one ends the pass.
    """
    finished = [c.name for c in checks if c.status == quint_analysis.STATUS_DONE]
    unfinished = [c.name for c in checks if c.status != quint_analysis.STATUS_DONE]
    if final:
        head = f"Quint review could not complete after {attempt} attempts. No further attempt will be made."
    else:
        head = f"Quint review did not complete (attempt {attempt} of {MAX_ATTEMPTS}). It will be tried again."
    lines = [
        head,
        "",
        f"Checks that finished: {', '.join(finished) if finished else 'none'}",
        f"Checks that did not finish: {', '.join(unfinished) if unfinished else 'none'}",
        f"Elapsed time: {_format_elapsed(elapsed_seconds)}",
        "",
        _DISCLOSURE,
        "",
        QUINT_REVIEW_MARKER if final else QUINT_INCOMPLETE_MARKER,
    ]
    return "\n".join(lines)


def failure_comment_body() -> str:
    """The harness-posted D-15 failure comment: fixed text plus the shared marker, no Quint text."""
    return f"{FAILURE_COMMENT}\n\n{QUINT_REVIEW_MARKER}"


def discover_names(model: Path) -> tuple[list[str], list[str]]:
    """Invariant and observation names declared in ``model``: ``val inv*`` and ``observation <name>`` (D-C8)."""
    text = model.read_text(encoding="utf-8", errors="replace")
    return list(dict.fromkeys(_INVARIANT_RE.findall(text))), list(dict.fromkeys(_OBSERVATION_RE.findall(text)))


def extract_assumptions(model: Path) -> list[str]:
    """The ``// ASSUMPTION:`` lines of ``model``, in file order, without the comment marker."""
    lines = model.read_text(encoding="utf-8", errors="replace").splitlines()
    return [ln.strip()[2:].strip() for ln in lines if ln.strip().startswith("// ASSUMPTION:")]


MUTATION_HEADING = "Mutation check of the cross-component invariants:"


def describe_mutation(result: quint_analysis.MutationResult | None, labels: Mapping[Path, str]) -> str:
    """The mutation-check lines of the analysis section (R-3.10); empty when there is nothing to say.

    Entries whose verdict did not change go to the report's "Does not cover" list. Entries that were not checked say
    so and are not claimed covered. Callees appear by their source file path, never a temporary path.
    """
    if result is None or not result.entries:
        return ""
    out = ["", MUTATION_HEADING]
    for e in result.entries:
        callee = labels.get(e.callee, "a modelled module") if e.callee is not None else None
        if e.status == quint_analysis.MUTATION_UNCHANGED:
            out.append(
                f"- {e.invariant}: does not cover {callee} (same result when that module is replaced by a reduced"
                ' stand-in). List it under "Does not cover".'
            )
        elif e.status == quint_analysis.MUTATION_NOT_CHECKED:
            against = f" against {callee}" if callee else ""
            out.append(f"- {e.invariant}: not mutation-checked{against}. Say so. Do not claim it covers a module.")
        else:
            out.append(f"- {e.invariant}: constrains {callee} (the result changed).")
    return "\n".join(out) + "\n"
