from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path

from dotharness.spec_prism_flow import linearize, prose_review, sizing
from dotharness.spec_prism_flow.chunk import ChunkNode, load_tree
from dotharness.spec_prism_flow.config import SpecPrismFlowConfig
from dotharness.spec_prism_flow.decompose import TREE_FILENAME
from dotharness.spec_prism_flow.errors import DecomposeError
from dotharness.spec_prism_flow.markdown_utils import extract_list_items
from dotharness.spec_prism_flow.phase_file import (
    PHASE_FILE_NAME_PATTERN,
    PhaseFile,
    PhaseFileError,
    parse_phase_file,
    parse_phase_file_text,
    phase_file_name,
    render_phase_file,
)
from dotharness.spec_prism_flow.requirements_stage import (
    REQUIREMENTS_FILENAME,
    SECTION_TOKEN_PATTERN,
    parse_numbered_headings,
)

logger = logging.getLogger(__name__)

_HEADING_PATTERN = re.compile(r"^#{1,6}\s")
_GOALS_HEADING_PATTERN = re.compile(r"^#{1,6}\s+goals?\b", re.IGNORECASE)
_LIST_ITEM_PATTERN = re.compile(r"^-\s+(.*)$")
_GOAL_MARKER_PATTERN = re.compile(r"^\*{0,2}G\d+\.\*{0,2}\s*")

_NO_TESTABLE_REQUIREMENTS_NOTE = (
    "No structured, testable requirements could be derived from this leaf's mini-doc "
    "(no 'Goals' section and no 'G<N>.' markers found) — replace this placeholder with "
    "real criteria after a human review of the Requirements section above."
)


class DraftPhasesError(Exception):
    pass


@dataclass(frozen=True)
class DraftPhasesResult:
    written: list[Path]
    leaves_drafted: int
    internal_nodes_skipped: int
    outliers: list[str]


def _count_total_nodes(node: ChunkNode) -> int:
    if node.children is None:
        return 1
    return 1 + sum(_count_total_nodes(child) for child in node.children)


def _collect_section_body(lines: list[str], heading_index: int) -> list[str]:
    body = []
    for line in lines[heading_index + 1 :]:
        if _HEADING_PATTERN.match(line):
            break
        body.append(line)
    return body


def _derive_acceptance_criteria(leaf_doc: str) -> list[str]:
    """Heuristic: a mini-doc follows the same drafting template as the root requirements.md,

    so a 'Goals' heading's bullets (e.g. '- **G1.** ...') are its most reliable testable
    requirements (the template's own "Testable, not aspirational" property is written
    specifically against Goals items). If no such heading exists, fall back to scanning the
    whole doc for bare 'G<N>.'-marked bullets. If neither is found, emit a single flagged
    placeholder rather than an empty (and un-render-able) criteria list.
    """
    lines = leaf_doc.splitlines()
    goals_heading_index = next((i for i, line in enumerate(lines) if _GOALS_HEADING_PATTERN.match(line.strip())), None)
    if goals_heading_index is not None:
        items = extract_list_items(_collect_section_body(lines, goals_heading_index), _LIST_ITEM_PATTERN)
    else:
        items = [item for item in extract_list_items(lines, _LIST_ITEM_PATTERN) if _GOAL_MARKER_PATTERN.match(item)]
    criteria = [c for c in (_GOAL_MARKER_PATTERN.sub("", item).strip() for item in items) if c]
    return criteria or [_NO_TESTABLE_REQUIREMENTS_NOTE]


def _derive_manual_test_checklist(acceptance_criteria: list[str]) -> list[str]:
    if acceptance_criteria == [_NO_TESTABLE_REQUIREMENTS_NOTE]:
        return [_NO_TESTABLE_REQUIREMENTS_NOTE]
    return [f"Manually verify: {criterion}" for criterion in acceptance_criteria]


_SOURCE_SECTIONS_HEADING = "### Source sections"


def _source_section_numbers(headings: list[tuple[str, str, str]], leaves: list[linearize.LeafVisit]) -> list[list[str]]:
    """Per leaf, the parent requirements.md section numbers its `requirements_slice` came from.

    A section belongs to a leaf when the slice quotes its heading line or cites it as `§N`. Sections no
    leaf claims (typically cross-cutting ones: purpose, goals, glossary, open decisions, next step) go
    on phase 1, so every section is referenced by at least one phase file.
    """
    per_leaf: list[list[str]] = []
    claimed: set[str] = set()
    for leaf in leaves:
        slice_lines = {line.strip() for line in leaf.chunk.requirements_slice.splitlines()}
        cited = set(SECTION_TOKEN_PATTERN.findall(leaf.chunk.requirements_slice))
        numbers = [number for number, _, line in headings if line in slice_lines or number in cited]
        claimed.update(numbers)
        per_leaf.append(numbers)
    if per_leaf:
        phase_one = set(per_leaf[0]) | {number for number, _, _ in headings if number not in claimed}
        per_leaf[0] = [number for number, _, _ in headings if number in phase_one]
    return per_leaf


def _render_source_sections(numbers: list[str], titles: dict[str, str]) -> str:
    if not numbers:
        return ""
    items = "\n".join(f"- §{number} ({titles[number]})" for number in numbers)
    return f"\n\n{_SOURCE_SECTIONS_HEADING}\n{items}"


def _depends_on_text(depends_on_number: int | None) -> str:
    return "None (first phase)." if depends_on_number is None else f"Phase {depends_on_number} merged."


def _load_linearized(cfg: SpecPrismFlowConfig) -> tuple[ChunkNode, linearize.LinearizationResult]:
    tree_path = cfg.require_plan().workspace_dir / TREE_FILENAME
    if not tree_path.exists():
        raise DraftPhasesError(  # noqa: TRY003
            f"Decomposition tree not found: {tree_path}; run 'plan decompose' first"
        )
    try:
        tree = load_tree(tree_path)
    except DecomposeError as e:
        raise DraftPhasesError(str(e)) from e

    try:
        result = linearize.linearize(tree)
    except DecomposeError as e:
        raise DraftPhasesError(  # noqa: TRY003
            f"{e}\nResolve any remaining 'escalation_reason' node directly in {tree_path} "
            "(the same manual-edit checkpoint 'plan decompose' pauses for) and re-run 'plan draft-phases'."
        ) from e

    return tree, result


def target_phase_paths(cfg: SpecPrismFlowConfig) -> list[Path]:
    """Compute the `docs/phases/*.md` paths a `run_draft_phases` call would write, without rendering them.

    Lets the CLI layer check for pre-existing files (and confirm before overwriting them) the same
    way sibling commands check their single target_path, even though draft-phases' targets aren't
    known until the tree has been loaded and linearized.
    """
    _, result = _load_linearized(cfg)
    paths = []
    for stem in result.graph.nodes:
        if not PHASE_FILE_NAME_PATTERN.match(stem + ".md"):
            raise DraftPhasesError(  # noqa: TRY003
                f"Derived graph node {stem!r} does not match the '<NN>-<slug>-leaf' naming pattern"
            )
        paths.append(cfg.require_plan().phase_dir / f"{stem}.md")
    return paths


def _stale_phase_paths(phase_dir: Path, keep_names: set[str]) -> list[Path]:
    if not phase_dir.is_dir():
        return []
    return sorted(
        path
        for path in phase_dir.glob("*-leaf.md")
        if PHASE_FILE_NAME_PATTERN.match(path.name) and path.name not in keep_names
    )


def stale_phase_paths(cfg: SpecPrismFlowConfig) -> list[Path]:
    """Existing phase files a `run_draft_phases` call would delete because no new leaf targets them."""
    keep = {path.name for path in target_phase_paths(cfg)}
    return _stale_phase_paths(cfg.require_plan().phase_dir, keep)


async def run_draft_phases(cfg: SpecPrismFlowConfig) -> DraftPhasesResult:
    tree, result = _load_linearized(cfg)

    internal_nodes_skipped = _count_total_nodes(tree) - len(result.leaves)

    requirements_path = cfg.require_plan().workspace_dir / REQUIREMENTS_FILENAME
    headings = parse_numbered_headings(requirements_path.read_text()) if requirements_path.exists() else []
    titles = {number: title for number, title, _ in headings}
    source_sections = _source_section_numbers(headings, result.leaves)

    # Validate and render everything in memory first, so a failure never touches the existing corpus.
    rendered_files: list[tuple[str, str]] = []
    outliers: list[str] = []
    # result.graph.nodes is built by linearize() from the same `leaves` list, in the same
    # order (one stem per leaf) — see linearize.py's `stems` computation. Reusing that stem
    # (rather than re-deriving a slug independently here) guarantees the phase file this
    # writes always matches the graph.json node `plan decompose` already wrote for it.
    for leaf, stem, section_numbers in zip(result.leaves, result.graph.nodes, source_sections, strict=True):
        name_match = PHASE_FILE_NAME_PATTERN.match(stem + ".md")
        if not name_match:
            raise DraftPhasesError(  # noqa: TRY003
                f"Derived graph node {stem!r} does not match the '<NN>-<slug>-leaf' naming pattern"
            )
        name = name_match.group(2)

        acceptance_criteria = _derive_acceptance_criteria(leaf.leaf_doc)
        phase = PhaseFile(
            number=leaf.number,
            name=name,
            scope=list(leaf.chunk.file_scope_estimate),
            requirements=leaf.leaf_doc.rstrip() + _render_source_sections(section_numbers, titles),
            acceptance_criteria=acceptance_criteria,
            manual_test_checklist=_derive_manual_test_checklist(acceptance_criteria),
            depends_on=_depends_on_text(leaf.depends_on_number),
        )

        label = phase_file_name(phase.number, phase.name)
        file_scope_result = sizing.check_file_scope(phase.scope)
        if not file_scope_result.in_band:
            outliers.append(f"{label}: {file_scope_result.note}")
        word_count_result = sizing.check_word_count(leaf.leaf_doc)
        if not word_count_result.in_band:
            outliers.append(f"{label}: {word_count_result.note}")

        rendered = render_phase_file(phase)
        try:
            parse_phase_file_text(label, rendered)
        except PhaseFileError as exc:
            raise DraftPhasesError(f"Rendered phase file {label} failed validation: {exc}") from exc  # noqa: TRY003
        rendered_files.append((label, rendered))

    cfg.require_plan().phase_dir.mkdir(parents=True, exist_ok=True)
    for stale_path in _stale_phase_paths(cfg.require_plan().phase_dir, {label for label, _ in rendered_files}):
        stale_path.unlink()

    written: list[Path] = []
    for label, rendered in rendered_files:
        out_path = cfg.require_plan().phase_dir / label
        out_path.write_text(rendered)
        await prose_review.review_document(cfg.prose_review, out_path, target_language=cfg.target_language)
        try:
            parse_phase_file(out_path)
        except PhaseFileError as exc:
            logger.warning(
                "prose review of %s produced a malformed phase file (%s); reverting to pre-review content",
                out_path,
                exc,
            )
            out_path.write_text(rendered)
        written.append(out_path)

    return DraftPhasesResult(
        written=written,
        leaves_drafted=len(result.leaves),
        internal_nodes_skipped=internal_nodes_skipped,
        outliers=outliers,
    )
