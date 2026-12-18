from __future__ import annotations

from pathlib import Path

from dotharness.spec_prism_flow import handoff
from dotharness.spec_prism_flow.config import SpecPrismFlowConfig
from dotharness.spec_prism_flow.workspace import ManifestError, load_manifest

OVERVIEW_FILENAME = "00-overview.md"
OPEN_QUESTIONS_FILENAME = "OPEN_QUESTIONS.md"

_STAGE_NAME = "draft_overview"


class OverviewError(Exception):
    pass


def build_overview_prompt(manifest: dict) -> str:
    lines = [
        f"# Draft {OVERVIEW_FILENAME}",
        "",
        f"You are drafting `{OVERVIEW_FILENAME}` for this project's phase corpus, modeled on "
        "Neighboku's `00-overview.md`. Read the brief below. Also read any code, conventions, "
        "or links listed below. Then produce a single markdown document with these sections, "
        "in order:",
        "",
        "1. Problem statement",
        "2. Goals",
        "3. Non-goals",
        "4. Glossary",
        "5. Key decisions already implied by the brief",
        "",
        "Turn every ambiguity that you cannot resolve using the brief into a concrete, answerable "
        f"question. Write the question to `{OPEN_QUESTIONS_FILENAME}`. Do not leave an "
        "ambiguity implicit or silently assume one. "
        f"Omit `{OPEN_QUESTIONS_FILENAME}` entirely if the brief leaves nothing unresolved.",
        "",
        "## Inputs",
        "",
        f"- Brief: {manifest['brief']}",
        f"- Existing code: {manifest.get('code') or '(none provided)'}",
        f"- Conventions doc: {manifest.get('conventions') or '(none provided)'}",
    ]
    links = manifest.get("links") or []
    if links:
        lines.append("- Reference links:")
        lines.extend(f"  - {link}" for link in links)
    else:
        lines.append("- Reference links: (none provided)")
    return "\n".join(lines) + "\n"


def run_draft_overview(cfg: SpecPrismFlowConfig) -> tuple[Path, Path | None]:
    try:
        manifest = load_manifest(cfg.require_plan().workspace_dir)
    except ManifestError as e:
        raise OverviewError(str(e)) from e
    prompt_text = build_overview_prompt(manifest)

    overview_path = cfg.require_plan().workspace_dir / OVERVIEW_FILENAME
    open_questions_path = cfg.require_plan().workspace_dir / OPEN_QUESTIONS_FILENAME
    open_questions_before = open_questions_path.read_bytes() if open_questions_path.exists() else None

    try:
        handoff.run_handoff(
            prompt_text,
            cfg.require_plan().workspace_dir,
            stage_name=_STAGE_NAME,
            target_language=cfg.target_language,
            output_filename=OVERVIEW_FILENAME,
        )
    except handoff.HandoffError as e:
        raise OverviewError(str(e)) from e

    overview_written = overview_path.exists()
    if not overview_written:
        raise OverviewError(f"Expected output file was not written by this run: {overview_path}")  # noqa: TRY003

    # Unlike overview_path, run_handoff never unlinks this file, so content-diff is the
    # only signal available here — it still misses a regen that reproduces identical text.
    open_questions_written = open_questions_path.exists() and open_questions_path.read_bytes() != open_questions_before
    return overview_path, open_questions_path if open_questions_written else None
