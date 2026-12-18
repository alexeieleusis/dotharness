import importlib.util
import json
import logging
import re
import sys
from pathlib import Path

import pytest

from dotharness.spec_prism_flow import decompose, generator, prose_review
from dotharness.spec_prism_flow.chunk import Chunk, ChunkNode, write_tree
from dotharness.spec_prism_flow.cli import cli
from dotharness.spec_prism_flow.config import (
    AgentConfig,
    HarnessSection,
    PlanConfig,
    SpecPrismFlowConfig,
)
from dotharness.spec_prism_flow.decompose import TREE_FILENAME
from dotharness.spec_prism_flow.draft_phases import (
    DraftPhasesError,
    run_draft_phases,
    stale_phase_paths,
    target_phase_paths,
)
from dotharness.spec_prism_flow.phase_file import parse_phase_file
from dotharness.spec_prism_flow.review import _check_section_coverage
from dotharness.spec_prism_flow.workspace import init_workspace


def _make_cfg(tmp_path) -> SpecPrismFlowConfig:
    return SpecPrismFlowConfig(
        agent=AgentConfig(),
        plan=PlanConfig(workspace_dir=tmp_path / "workspace", phase_dir=tmp_path / "phases"),
        harness=HarnessSection(knowledge_dir=tmp_path / "knowledge"),
    )


def _chunk(path, name, file_scope_estimate, depth) -> Chunk:
    return Chunk(
        path=path,
        name=name,
        file_scope_estimate=file_scope_estimate,
        requirements_slice=f"slice for {path}",
        depth=depth,
    )


def _goals_doc(*goal_texts: str) -> str:
    # Uses "###", never "##": a "## " line inside a mini-doc would collide with
    # phase_file.py's fixed five-header scan once this text is embedded verbatim as a
    # phase file's Requirements body (the real corpus's own phase files never do this either).
    body = "\n".join(f"- **G{i + 1}.** {text}" for i, text in enumerate(goal_texts))
    return f"### Goals\n{body}\n\n### Non-goals\n- Not this.\n"


def _write_tree(cfg, tree: ChunkNode) -> None:
    cfg.require_plan().workspace_dir.mkdir(parents=True, exist_ok=True)
    write_tree(tree, cfg.require_plan().workspace_dir / TREE_FILENAME)


# --- basic drafting -----------------------------------------------------------------------------


async def test_writes_one_phase_file_per_leaf_in_dfs_order_and_skips_internal_nodes(tmp_path):
    cfg = _make_cfg(tmp_path)
    leaf_1 = ChunkNode(chunk=_chunk("A-1", "first", ["a.py"], 1), leaf_doc=_goals_doc("Do the first thing."))
    leaf_2 = ChunkNode(chunk=_chunk("A-2", "second", ["b.py"], 1), leaf_doc=_goals_doc("Do the second thing."))
    branch = ChunkNode(chunk=_chunk("A-1-parent", "branch", [], 1), children=[leaf_1])
    root = ChunkNode(chunk=_chunk("A", "root", [], 0), children=[branch, leaf_2])
    _write_tree(cfg, root)

    result = await run_draft_phases(cfg)

    assert result.leaves_drafted == 2
    assert result.internal_nodes_skipped == 2  # root + branch
    written_names = sorted(p.name for p in cfg.require_plan().phase_dir.glob("*-leaf.md"))
    assert written_names == ["01-first-leaf.md", "02-second-leaf.md"]
    assert len(result.written) == 2


async def test_requirements_verbatim_scope_and_depends_on_chain(tmp_path):
    cfg = _make_cfg(tmp_path)
    leaf_1 = ChunkNode(chunk=_chunk("A-1", "first", ["a.py", "b.py"], 1), leaf_doc=_goals_doc("First goal."))
    leaf_2 = ChunkNode(chunk=_chunk("A-2", "second", ["c.py"], 1), leaf_doc=_goals_doc("Second goal."))
    root = ChunkNode(chunk=_chunk("A", "root", [], 0), children=[leaf_1, leaf_2])
    _write_tree(cfg, root)

    await run_draft_phases(cfg)

    phase_1 = parse_phase_file(cfg.require_plan().phase_dir / "01-first-leaf.md")
    phase_2 = parse_phase_file(cfg.require_plan().phase_dir / "02-second-leaf.md")
    assert "### Goals" in phase_1.requirements
    assert "First goal." in phase_1.requirements
    assert phase_1.scope == ["a.py", "b.py"]
    assert phase_1.depends_on == "None (first phase)."
    assert phase_2.depends_on == "Phase 1 merged."


async def test_rerun_against_unchanged_tree_is_byte_identical(tmp_path):
    cfg = _make_cfg(tmp_path)
    leaf = ChunkNode(chunk=_chunk("A-1", "only", ["a.py"], 1), leaf_doc=_goals_doc("Only goal."))
    root = ChunkNode(chunk=_chunk("A", "root", [], 0), children=[leaf])
    _write_tree(cfg, root)

    await run_draft_phases(cfg)
    first_bytes = (cfg.require_plan().phase_dir / "01-only-leaf.md").read_bytes()

    await run_draft_phases(cfg)
    second_bytes = (cfg.require_plan().phase_dir / "01-only-leaf.md").read_bytes()

    assert first_bytes == second_bytes


async def test_escalated_node_raises_draft_phases_error(tmp_path):
    cfg = _make_cfg(tmp_path)
    escalated = ChunkNode(chunk=_chunk("A-1", "stuck", ["a.py"], 1), escalation_reason="depth cap reached")
    root = ChunkNode(chunk=_chunk("A", "root", [], 0), children=[escalated])
    _write_tree(cfg, root)

    with pytest.raises(DraftPhasesError, match="escalation_reason"):
        await run_draft_phases(cfg)


async def test_missing_tree_file_raises_draft_phases_error(tmp_path):
    cfg = _make_cfg(tmp_path)

    with pytest.raises(DraftPhasesError, match="plan decompose"):
        await run_draft_phases(cfg)


# --- target_phase_paths ---------------------------------------------------------------------------


async def test_target_phase_paths_matches_what_run_draft_phases_writes(tmp_path):
    cfg = _make_cfg(tmp_path)
    leaf_1 = ChunkNode(chunk=_chunk("A-1", "first", ["a.py"], 1), leaf_doc=_goals_doc("First goal."))
    leaf_2 = ChunkNode(chunk=_chunk("A-2", "second", ["b.py"], 1), leaf_doc=_goals_doc("Second goal."))
    root = ChunkNode(chunk=_chunk("A", "root", [], 0), children=[leaf_1, leaf_2])
    _write_tree(cfg, root)

    paths_before_write = target_phase_paths(cfg)
    result = await run_draft_phases(cfg)

    assert paths_before_write == result.written


async def test_failure_during_rendering_leaves_existing_corpus_intact(tmp_path, monkeypatch):
    cfg = _make_cfg(tmp_path)
    leaf = ChunkNode(chunk=_chunk("A-1", "first", ["a.py"], 1), leaf_doc=_goals_doc("Goal."))
    root = ChunkNode(chunk=_chunk("A", "root", [], 0), children=[leaf])
    _write_tree(cfg, root)
    cfg.require_plan().phase_dir.mkdir(parents=True, exist_ok=True)
    old = cfg.require_plan().phase_dir / "01-old-leaf.md"
    old.write_text("hand-reviewed")
    monkeypatch.setattr("dotharness.spec_prism_flow.draft_phases.PHASE_FILE_NAME_PATTERN", re.compile(r"^never$"))

    with pytest.raises(DraftPhasesError):
        await run_draft_phases(cfg)

    assert old.read_text() == "hand-reviewed"


async def test_stale_phase_files_are_removed_after_successful_run(tmp_path):
    cfg = _make_cfg(tmp_path)
    leaf = ChunkNode(chunk=_chunk("A-1", "first", ["a.py"], 1), leaf_doc=_goals_doc("Goal."))
    root = ChunkNode(chunk=_chunk("A", "root", [], 0), children=[leaf])
    _write_tree(cfg, root)
    cfg.require_plan().phase_dir.mkdir(parents=True, exist_ok=True)
    old = cfg.require_plan().phase_dir / "02-old-leaf.md"
    old.write_text("stale")

    assert stale_phase_paths(cfg) == [old]
    await run_draft_phases(cfg)

    assert not old.exists()


# --- sizing outliers -----------------------------------------------------------------------------


def _in_band_scope(prefix: str) -> list[str]:
    return [f"{prefix}{i}.py" for i in range(6)]


def _in_band_words(prefix: str = "word") -> str:
    return " ".join([prefix] * 600)


async def test_sizing_outliers_are_flagged_but_do_not_block_write(tmp_path):
    cfg = _make_cfg(tmp_path)
    oversized_doc = _goals_doc("A goal.") + "\n" + _in_band_words()
    small_scope_leaf = ChunkNode(chunk=_chunk("A-1", "small", ["only.py"], 1), leaf_doc=oversized_doc)
    root = ChunkNode(chunk=_chunk("A", "root", [], 0), children=[small_scope_leaf])
    _write_tree(cfg, root)

    result = await run_draft_phases(cfg)

    assert (cfg.require_plan().phase_dir / "01-small-leaf.md").exists()
    assert any("01-small-leaf.md" in outlier for outlier in result.outliers)


async def test_in_band_leaf_produces_no_outliers(tmp_path):
    cfg = _make_cfg(tmp_path)
    doc = _goals_doc("A goal.") + "\n" + _in_band_words()
    leaf = ChunkNode(chunk=_chunk("A-1", "fine", _in_band_scope("f"), 1), leaf_doc=doc)
    root = ChunkNode(chunk=_chunk("A", "root", [], 0), children=[leaf])
    _write_tree(cfg, root)

    result = await run_draft_phases(cfg)

    assert result.outliers == []


# --- acceptance criteria / manual test checklist derivation -------------------------------------


async def test_acceptance_criteria_derived_from_goals_section(tmp_path):
    cfg = _make_cfg(tmp_path)
    doc = _goals_doc("Support widgets.", "Reject invalid input.")
    leaf = ChunkNode(chunk=_chunk("A-1", "widgets", ["a.py"], 1), leaf_doc=doc)
    root = ChunkNode(chunk=_chunk("A", "root", [], 0), children=[leaf])
    _write_tree(cfg, root)

    await run_draft_phases(cfg)

    phase = parse_phase_file(cfg.require_plan().phase_dir / "01-widgets-leaf.md")
    assert phase.acceptance_criteria == ["Support widgets.", "Reject invalid input."]
    assert phase.manual_test_checklist == [
        "Manually verify: Support widgets.",
        "Manually verify: Reject invalid input.",
    ]


async def test_acceptance_criteria_falls_back_to_bare_goal_markers_without_heading(tmp_path):
    cfg = _make_cfg(tmp_path)
    doc = "Some prose.\n\n- **G1.** Do the thing.\n- Not a goal, just a bullet.\n"
    leaf = ChunkNode(chunk=_chunk("A-1", "flat", ["a.py"], 1), leaf_doc=doc)
    root = ChunkNode(chunk=_chunk("A", "root", [], 0), children=[leaf])
    _write_tree(cfg, root)

    await run_draft_phases(cfg)

    phase = parse_phase_file(cfg.require_plan().phase_dir / "01-flat-leaf.md")
    assert phase.acceptance_criteria == ["Do the thing."]


async def test_acceptance_criteria_does_not_treat_non_goals_heading_as_goals(tmp_path):
    cfg = _make_cfg(tmp_path)
    doc = "### Non-Goals\n- Not this.\n"
    leaf = ChunkNode(chunk=_chunk("A-1", "leaf", ["a.py"], 1), leaf_doc=doc)
    root = ChunkNode(chunk=_chunk("A", "root", [], 0), children=[leaf])
    _write_tree(cfg, root)

    await run_draft_phases(cfg)

    phase = parse_phase_file(cfg.require_plan().phase_dir / "01-leaf-leaf.md")
    assert len(phase.acceptance_criteria) == 1
    assert "No structured, testable requirements" in phase.acceptance_criteria[0]


async def test_acceptance_criteria_placeholder_when_nothing_recognizable(tmp_path):
    cfg = _make_cfg(tmp_path)
    leaf = ChunkNode(chunk=_chunk("A-1", "plain", ["a.py"], 1), leaf_doc="Just an unstructured mini-doc.")
    root = ChunkNode(chunk=_chunk("A", "root", [], 0), children=[leaf])
    _write_tree(cfg, root)

    await run_draft_phases(cfg)

    phase = parse_phase_file(cfg.require_plan().phase_dir / "01-plain-leaf.md")
    assert len(phase.acceptance_criteria) == 1
    assert "No structured, testable requirements" in phase.acceptance_criteria[0]
    assert phase.manual_test_checklist == phase.acceptance_criteria


# --- prose review post-validation -----------------------------------------------------------------


async def test_malformed_post_review_file_is_reverted_to_pre_review_content(tmp_path, monkeypatch, caplog):
    cfg = _make_cfg(tmp_path)
    cfg.prose_review.enabled = True
    leaf = ChunkNode(chunk=_chunk("A-1", "only", ["a.py"], 1), leaf_doc=_goals_doc("Only goal."))
    root = ChunkNode(chunk=_chunk("A", "root", [], 0), children=[leaf])
    _write_tree(cfg, root)

    async def corrupting_review(review_cfg, target_path, **kwargs):
        # Simulate the LLM rewriting the file so a header no longer matches the fixed
        # five-header set (it "improved" '## Scope' to '## Scopes').
        target_path.write_text(target_path.read_text().replace("## Scope", "## Scopes"))

    monkeypatch.setattr(prose_review, "review_document", corrupting_review)

    with caplog.at_level(logging.WARNING):
        result = await run_draft_phases(cfg)

    phase_path = cfg.require_plan().phase_dir / "01-only-leaf.md"
    # The corrupted file must have been reverted: it parses again and still carries the
    # exact pre-review '## Scope' header (not the '## Scopes' the review introduced).
    parse_phase_file(phase_path)
    assert "## Scope" in phase_path.read_text().splitlines()
    assert "reverting to pre-review content" in caplog.text
    assert result.written == [phase_path]


async def test_valid_post_review_file_is_kept(tmp_path, monkeypatch):
    cfg = _make_cfg(tmp_path)
    cfg.prose_review.enabled = True
    leaf = ChunkNode(chunk=_chunk("A-1", "only", ["a.py"], 1), leaf_doc=_goals_doc("Only goal."))
    root = ChunkNode(chunk=_chunk("A", "root", [], 0), children=[leaf])
    _write_tree(cfg, root)

    async def preserving_review(review_cfg, target_path, **kwargs):
        # Simulate a review that polishes a sentence while keeping the structure
        # intact (the result still round-trips through parse_phase_file).
        target_path.write_text(target_path.read_text().replace("Only goal.", "Only goal, done well."))

    monkeypatch.setattr(prose_review, "review_document", preserving_review)

    await run_draft_phases(cfg)

    text = (cfg.require_plan().phase_dir / "01-only-leaf.md").read_text()
    assert "Only goal, done well." in text  # reviewed content kept, not reverted


# --- CLI overwrite guard ---------------------------------------------------------------------------

MINIMAL_TOML = """
[plan]
workspace_dir = "workspace"
phase_dir = "phases"
"""


def _write_cli_tree(tmp_path) -> None:
    leaf = ChunkNode(chunk=_chunk("A-1", "only", ["a.py"], 1), leaf_doc=_goals_doc("Only goal."))
    root = ChunkNode(chunk=_chunk("A", "root", [], 0), children=[leaf])
    (tmp_path / "workspace").mkdir(parents=True, exist_ok=True)
    write_tree(root, tmp_path / "workspace" / TREE_FILENAME)


def test_cli_draft_phases_prompts_before_overwriting_existing_phase_file(tmp_path, monkeypatch, runner):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".spec-prism-flow.toml").write_text(MINIMAL_TOML)
    _write_cli_tree(tmp_path)
    phase_dir = tmp_path / "phases"
    phase_dir.mkdir()
    (phase_dir / "01-only-leaf.md").write_text("hand-edited content")

    result = runner.invoke(cli, ["plan", "draft-phases"], input="n\n")

    assert result.exit_code != 0
    assert (phase_dir / "01-only-leaf.md").read_text() == "hand-edited content"


def test_cli_draft_phases_yes_skips_confirmation(tmp_path, monkeypatch, runner):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".spec-prism-flow.toml").write_text(MINIMAL_TOML)
    _write_cli_tree(tmp_path)
    phase_dir = tmp_path / "phases"
    phase_dir.mkdir()
    (phase_dir / "01-only-leaf.md").write_text("hand-edited content")

    result = runner.invoke(cli, ["plan", "draft-phases", "--yes"])

    assert result.exit_code == 0, result.output
    assert (phase_dir / "01-only-leaf.md").read_text() != "hand-edited content"


def test_cli_draft_phases_no_prompt_when_nothing_exists_yet(tmp_path, monkeypatch, runner):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".spec-prism-flow.toml").write_text(MINIMAL_TOML)
    _write_cli_tree(tmp_path)

    result = runner.invoke(cli, ["plan", "draft-phases"])

    assert result.exit_code == 0, result.output
    assert (tmp_path / "phases" / "01-only-leaf.md").exists()


# --- issue #77 -------------------------------------------------------------------------------------


async def test_numbered_mini_doc_headings_produce_phase_file_that_parses(tmp_path):
    cfg = _make_cfg(tmp_path)
    doc = "# Leaf\n## 1. Purpose / origin\ntext\n## 2. Goals\n- **G1.** Do it.\n## 12. Next step\ngo\n"
    leaf = ChunkNode(chunk=_chunk("A-1", "only", ["a.py"], 1), leaf_doc=doc)
    _write_tree(cfg, ChunkNode(chunk=_chunk("A", "root", [], 0), children=[leaf]))

    result = await run_draft_phases(cfg)

    parsed = parse_phase_file(result.written[0])
    assert "### 12. Next step" in parsed.requirements


async def test_no_prose_review_warning_when_disabled(tmp_path, caplog):
    cfg = _make_cfg(tmp_path)
    leaf = ChunkNode(chunk=_chunk("A-1", "only", ["a.py"], 1), leaf_doc=_goals_doc("Goal."))
    _write_tree(cfg, ChunkNode(chunk=_chunk("A", "root", [], 0), children=[leaf]))

    with caplog.at_level(logging.WARNING):
        await run_draft_phases(cfg)

    assert "prose review" not in caplog.text


async def test_invalid_rendered_output_raises_and_writes_nothing(tmp_path, monkeypatch):
    cfg = _make_cfg(tmp_path)
    leaf = ChunkNode(chunk=_chunk("A-1", "only", ["a.py"], 1), leaf_doc=_goals_doc("Goal."))
    _write_tree(cfg, ChunkNode(chunk=_chunk("A", "root", [], 0), children=[leaf]))
    monkeypatch.setattr("dotharness.spec_prism_flow.draft_phases.render_phase_file", lambda phase: "## Bogus\n")

    with pytest.raises(DraftPhasesError, match=r"01-only-leaf\.md"):
        await run_draft_phases(cfg)

    assert not (cfg.require_plan().phase_dir / "01-only-leaf.md").exists()


async def test_source_sections_cover_every_requirements_heading(tmp_path):
    cfg = _make_cfg(tmp_path)
    cfg.require_plan().workspace_dir.mkdir(parents=True, exist_ok=True)
    requirements = (
        "# Req\n## 1. Purpose\nwhy\n## 2. Widgets\nw\n## 3. Gadgets\ng\n### 3.1. Gadget detail\nd\n## 4. Next step\nn\n"
    )
    (cfg.require_plan().workspace_dir / "requirements.md").write_text(requirements)
    chunk_1 = Chunk("A-1", "widgets", ["a.py"], "## 2. Widgets\nw", 1)
    chunk_2 = Chunk("A-2", "gadgets", ["b.py"], "## 3. Gadgets\ng\n### 3.1. Gadget detail\nd", 1)
    _write_tree(
        cfg,
        ChunkNode(
            chunk=_chunk("A", "root", [], 0),
            children=[
                ChunkNode(chunk=chunk_1, leaf_doc=_goals_doc("W.")),
                ChunkNode(chunk=chunk_2, leaf_doc=_goals_doc("G.")),
            ],
        ),
    )

    result = await run_draft_phases(cfg)

    phases = [parse_phase_file(p) for p in result.written]
    assert _check_section_coverage(requirements, phases) == []
    # Cross-cutting sections nobody's slice claimed land on phase 1.
    assert "§1 (Purpose)" in phases[0].requirements
    assert "§4 (Next step)" in phases[0].requirements
    assert "§3" not in phases[0].requirements
    assert "§3.1 (Gadget detail)" in phases[1].requirements


# --- sisyphus data contract: leaf names and corpus readability ---------------------------------


def _load_sisyphus_plan():
    path = Path(__file__).resolve().parents[2] / "src" / "dotharness" / "sisyphus" / "plan.py"
    spec = importlib.util.spec_from_file_location("sisyphus_plan_contract", path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # dataclasses resolves string annotations via sys.modules[cls.__module__].
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(spec.name, None)
        raise
    return module


async def test_produced_corpus_matches_sisyphus_contract(tmp_path, monkeypatch):
    cfg = _make_cfg(tmp_path)
    brief = tmp_path / "brief.md"
    brief.write_text("brief")
    init_workspace(cfg.require_plan().workspace_dir, brief, None, None, [])
    (cfg.require_plan().workspace_dir / "requirements.md").write_text("root requirements")
    monkeypatch.setattr(decompose.handoff, "wait_for_confirmation", lambda prompt: None)
    leaf_doc = _goals_doc("Do it.")
    monkeypatch.setattr(
        decompose.generator,
        "run_generator",
        lambda chunk, cfg_arg, *, forced_split=False: (
            generator.Split(children=[_chunk("A-1", "one", ["a.py"], 1), _chunk("A-2", "two", ["b.py"], 1)])
            if chunk.path == "A"
            else generator.Leaf(leaf_doc)
        ),
    )
    decompose.run_decompose(cfg)
    await run_draft_phases(cfg)

    phase_dir = cfg.require_plan().phase_dir
    leaf_names = sorted(p.name for p in phase_dir.glob("*-leaf.md"))
    assert leaf_names == ["01-one-leaf.md", "02-two-leaf.md"]
    assert all(re.fullmatch(r"\d{2,}-[a-z0-9-]+-leaf\.md", name) for name in leaf_names)

    nodes = json.loads((phase_dir / "graph.json").read_text())["nodes"]
    assert nodes == [name.removesuffix(".md") for name in leaf_names]

    plan = _load_sisyphus_plan()
    assert plan.leaf_stems(phase_dir) == nodes
    (phase_dir / "graph.json").unlink()
    assert plan.leaf_stems(phase_dir) == nodes
