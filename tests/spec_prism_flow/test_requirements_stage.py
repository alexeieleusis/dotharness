import logging

import pytest

from dotharness.spec_prism_flow import handoff, prose_review, requirements_stage
from dotharness.spec_prism_flow.cli import cli
from dotharness.spec_prism_flow.config import (
    AgentConfig,
    HarnessSection,
    PlanConfig,
    SpecPrismFlowConfig,
)
from dotharness.spec_prism_flow.overview_stage import OPEN_QUESTIONS_FILENAME, OVERVIEW_FILENAME
from dotharness.spec_prism_flow.requirements_stage import (
    REQUIREMENTS_FILENAME,
    TEMPLATE_FILENAME,
    RequirementsError,
    build_requirements_prompt,
    run_draft_requirements,
)
from dotharness.spec_prism_flow.workspace import init_workspace

TEMPLATE_TEXT = "# Requirements drafting template\n\nSome long unabridged instructions.\n"


def _make_cfg(tmp_path) -> SpecPrismFlowConfig:
    return SpecPrismFlowConfig(
        agent=AgentConfig(),
        plan=PlanConfig(workspace_dir=tmp_path / "workspace", phase_dir=tmp_path / "phases"),
        harness=HarnessSection(knowledge_dir=tmp_path / "knowledge"),
    )


def _write_template(cfg: SpecPrismFlowConfig, text: str = TEMPLATE_TEXT) -> None:
    template_dir = cfg.harness.knowledge_dir / "spec-prism-flow"
    template_dir.mkdir(parents=True, exist_ok=True)
    (template_dir / TEMPLATE_FILENAME).write_text(text)


def test_build_requirements_prompt_contains_full_unabridged_template_then_overview():
    prompt = build_requirements_prompt(TEMPLATE_TEXT, "overview body", None, None)

    assert TEMPLATE_TEXT in prompt
    assert prompt.index(TEMPLATE_TEXT) == 0
    assert prompt.index("overview body") > prompt.index(TEMPLATE_TEXT)


def test_build_requirements_prompt_includes_open_questions_and_conventions_when_present():
    prompt = build_requirements_prompt(TEMPLATE_TEXT, "overview body", "unresolved question", "convention rules")

    assert "unresolved question" in prompt
    assert "convention rules" in prompt
    assert prompt.index("overview body") < prompt.index("unresolved question") < prompt.index("convention rules")


def test_build_requirements_prompt_omits_optional_sections_when_absent():
    prompt = build_requirements_prompt(TEMPLATE_TEXT, "overview body", None, None)

    assert "Open questions" not in prompt
    assert "Architecture / convention constraints" not in prompt


async def test_run_draft_requirements_raises_when_manifest_missing(tmp_path):
    cfg = _make_cfg(tmp_path)
    cfg.require_plan().workspace_dir.mkdir(parents=True)

    with pytest.raises(RequirementsError, match="Manifest not found"):
        await run_draft_requirements(cfg)


async def test_run_draft_requirements_raises_when_overview_missing(tmp_path):
    brief = tmp_path / "brief.md"
    brief.write_text("brief content")
    cfg = _make_cfg(tmp_path)
    init_workspace(cfg.require_plan().workspace_dir, brief, None, None, [])

    with pytest.raises(RequirementsError, match="Overview not found"):
        await run_draft_requirements(cfg)


async def test_run_draft_requirements_raises_when_template_missing(tmp_path):
    brief = tmp_path / "brief.md"
    brief.write_text("brief content")
    cfg = _make_cfg(tmp_path)
    init_workspace(cfg.require_plan().workspace_dir, brief, None, None, [])
    (cfg.require_plan().workspace_dir / OVERVIEW_FILENAME).write_text("overview")

    with pytest.raises(RequirementsError, match="template not found"):
        await run_draft_requirements(cfg)


async def test_run_draft_requirements_raises_when_conventions_path_invalid(tmp_path):
    brief = tmp_path / "brief.md"
    brief.write_text("brief content")
    conventions = tmp_path / "CONVENTIONS.md"
    cfg = _make_cfg(tmp_path)
    init_workspace(cfg.require_plan().workspace_dir, brief, None, conventions, [])
    (cfg.require_plan().workspace_dir / OVERVIEW_FILENAME).write_text("overview")
    _write_template(cfg)

    with pytest.raises(RequirementsError, match="Conventions file not found"):
        await run_draft_requirements(cfg)


async def test_run_draft_requirements_writes_output_using_full_prompt(tmp_path, monkeypatch):
    brief = tmp_path / "brief.md"
    brief.write_text("brief content")
    conventions = tmp_path / "CONVENTIONS.md"
    conventions.write_text("convention rules")
    cfg = _make_cfg(tmp_path)
    init_workspace(cfg.require_plan().workspace_dir, brief, None, conventions, [])
    (cfg.require_plan().workspace_dir / OVERVIEW_FILENAME).write_text("overview body")
    (cfg.require_plan().workspace_dir / OPEN_QUESTIONS_FILENAME).write_text("unresolved question")
    _write_template(cfg)

    captured = {}

    def _fake_run_handoff(prompt_text, workspace_dir, stage_name, output_filename=None, target_language="en"):
        captured["prompt_text"] = prompt_text
        assert stage_name == "draft_requirements"
        assert output_filename == REQUIREMENTS_FILENAME
        (workspace_dir / REQUIREMENTS_FILENAME).write_text("requirements")

    monkeypatch.setattr(requirements_stage.handoff, "run_handoff", _fake_run_handoff)

    requirements_path = await run_draft_requirements(cfg)

    assert requirements_path == cfg.require_plan().workspace_dir / REQUIREMENTS_FILENAME
    assert TEMPLATE_TEXT in captured["prompt_text"]
    assert "overview body" in captured["prompt_text"]
    assert "unresolved question" in captured["prompt_text"]
    assert "convention rules" in captured["prompt_text"]


async def test_run_draft_requirements_translates_real_handoff_error_cleanly(tmp_path, monkeypatch):
    brief = tmp_path / "brief.md"
    brief.write_text("brief content")
    cfg = _make_cfg(tmp_path)
    init_workspace(cfg.require_plan().workspace_dir, brief, None, None, [])
    (cfg.require_plan().workspace_dir / OVERVIEW_FILENAME).write_text("overview")
    _write_template(cfg)

    def _raise_handoff_error(*a, **k):
        raise handoff.HandoffError("Expected output file not found: /nowhere")  # noqa: TRY003

    monkeypatch.setattr(requirements_stage.handoff, "run_handoff", _raise_handoff_error)

    with pytest.raises(RequirementsError):
        await run_draft_requirements(cfg)


# --- prose review post-validation -----------------------------------------------------------------


async def test_run_draft_requirements_warns_when_prose_review_blanks_the_document(tmp_path, monkeypatch, caplog):
    brief = tmp_path / "brief.md"
    brief.write_text("brief content")
    cfg = _make_cfg(tmp_path)
    init_workspace(cfg.require_plan().workspace_dir, brief, None, None, [])
    (cfg.require_plan().workspace_dir / OVERVIEW_FILENAME).write_text("overview body")
    _write_template(cfg)
    cfg.prose_review.enabled = True

    def _fake_run_handoff(prompt_text, workspace_dir, stage_name, output_filename=None, target_language="en"):
        (workspace_dir / REQUIREMENTS_FILENAME).write_text("requirements body")

    async def _blanking_review(review_cfg, target_path, **kwargs):
        # Simulate the review backend returning normally while blanking the document.
        target_path.write_text("")

    monkeypatch.setattr(requirements_stage.handoff, "run_handoff", _fake_run_handoff)
    monkeypatch.setattr(prose_review, "review_document", _blanking_review)

    with caplog.at_level(logging.WARNING):
        requirements_path = await run_draft_requirements(cfg)

    # The stage is not blocked: it still returns the path even though the doc is now corrupted.
    assert requirements_path == cfg.require_plan().workspace_dir / REQUIREMENTS_FILENAME
    assert "left the requirements document empty or missing" in caplog.text


async def test_run_draft_requirements_logs_no_warning_when_review_preserves_document(tmp_path, monkeypatch, caplog):
    brief = tmp_path / "brief.md"
    brief.write_text("brief content")
    cfg = _make_cfg(tmp_path)
    init_workspace(cfg.require_plan().workspace_dir, brief, None, None, [])
    (cfg.require_plan().workspace_dir / OVERVIEW_FILENAME).write_text("overview body")
    _write_template(cfg)
    cfg.prose_review.enabled = True

    def _fake_run_handoff(prompt_text, workspace_dir, stage_name, output_filename=None, target_language="en"):
        (workspace_dir / REQUIREMENTS_FILENAME).write_text("requirements body")

    async def _preserving_review(review_cfg, target_path, **kwargs):
        # A healthy review polishes the prose while keeping the document intact.
        target_path.write_text(target_path.read_text().replace("requirements body", "requirements body, polished"))

    monkeypatch.setattr(requirements_stage.handoff, "run_handoff", _fake_run_handoff)
    monkeypatch.setattr(prose_review, "review_document", _preserving_review)

    with caplog.at_level(logging.WARNING):
        await run_draft_requirements(cfg)

    assert "left the requirements document empty or missing" not in caplog.text


MINIMAL_TOML = """
[plan]
workspace_dir = "workspace"
phase_dir = "phases"

[harness]
knowledge_dir = "knowledge"
"""


def test_cli_draft_requirements_writes_requirements_and_prints_next_step(tmp_path, monkeypatch, runner):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".spec-prism-flow.toml").write_text(MINIMAL_TOML)
    brief = tmp_path / "brief.md"
    brief.write_text("brief content")
    init_workspace(tmp_path / "workspace", brief, None, None, [])
    (tmp_path / "workspace" / OVERVIEW_FILENAME).write_text("overview body")
    (tmp_path / "knowledge" / "spec-prism-flow").mkdir(parents=True)
    (tmp_path / "knowledge" / "spec-prism-flow" / TEMPLATE_FILENAME).write_text(TEMPLATE_TEXT)

    def _fake_run_handoff(prompt_text, workspace_dir, stage_name, output_filename=None, target_language="en"):
        (workspace_dir / REQUIREMENTS_FILENAME).write_text("requirements")

    monkeypatch.setattr(requirements_stage.handoff, "run_handoff", _fake_run_handoff)

    result = runner.invoke(cli, ["plan", "draft-requirements"])

    assert result.exit_code == 0, result.output
    assert "plan decompose" in result.output


def test_cli_draft_requirements_fails_clearly_when_overview_missing(tmp_path, monkeypatch, runner):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".spec-prism-flow.toml").write_text(MINIMAL_TOML)
    brief = tmp_path / "brief.md"
    brief.write_text("brief content")
    init_workspace(tmp_path / "workspace", brief, None, None, [])

    result = runner.invoke(cli, ["plan", "draft-requirements"])

    assert result.exit_code != 0
    assert isinstance(result.exception, SystemExit)
    assert "Overview not found" in result.output


def test_cli_draft_requirements_fails_clearly_when_real_handoff_error_raised(tmp_path, monkeypatch, runner):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".spec-prism-flow.toml").write_text(MINIMAL_TOML)
    brief = tmp_path / "brief.md"
    brief.write_text("brief content")
    init_workspace(tmp_path / "workspace", brief, None, None, [])
    (tmp_path / "workspace" / OVERVIEW_FILENAME).write_text("overview body")
    (tmp_path / "knowledge" / "spec-prism-flow").mkdir(parents=True)
    (tmp_path / "knowledge" / "spec-prism-flow" / TEMPLATE_FILENAME).write_text(TEMPLATE_TEXT)

    def _raise_handoff_error(*a, **k):
        raise handoff.HandoffError("Expected output file not found: /nowhere")  # noqa: TRY003

    monkeypatch.setattr(requirements_stage.handoff, "run_handoff", _raise_handoff_error)

    result = runner.invoke(cli, ["plan", "draft-requirements"])

    assert result.exit_code != 0
    assert isinstance(result.exception, SystemExit)
    assert "Error:" in result.output


def test_cli_draft_requirements_prompts_before_overwriting_existing_requirements(tmp_path, monkeypatch, runner):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".spec-prism-flow.toml").write_text(MINIMAL_TOML)
    brief = tmp_path / "brief.md"
    brief.write_text("brief content")
    init_workspace(tmp_path / "workspace", brief, None, None, [])
    (tmp_path / "workspace" / OVERVIEW_FILENAME).write_text("overview body")
    (tmp_path / "knowledge" / "spec-prism-flow").mkdir(parents=True)
    (tmp_path / "knowledge" / "spec-prism-flow" / TEMPLATE_FILENAME).write_text(TEMPLATE_TEXT)
    (tmp_path / "workspace" / REQUIREMENTS_FILENAME).write_text("existing requirements")

    def _fake_run_handoff(prompt_text, workspace_dir, stage_name, output_filename=None, target_language="en"):
        (workspace_dir / REQUIREMENTS_FILENAME).write_text("new requirements")

    monkeypatch.setattr(requirements_stage.handoff, "run_handoff", _fake_run_handoff)

    result = runner.invoke(cli, ["plan", "draft-requirements"], input="n\n")

    assert result.exit_code != 0
    assert (tmp_path / "workspace" / REQUIREMENTS_FILENAME).read_text() == "existing requirements"


def test_cli_draft_requirements_yes_skips_confirmation(tmp_path, monkeypatch, runner):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".spec-prism-flow.toml").write_text(MINIMAL_TOML)
    brief = tmp_path / "brief.md"
    brief.write_text("brief content")
    init_workspace(tmp_path / "workspace", brief, None, None, [])
    (tmp_path / "workspace" / OVERVIEW_FILENAME).write_text("overview body")
    (tmp_path / "knowledge" / "spec-prism-flow").mkdir(parents=True)
    (tmp_path / "knowledge" / "spec-prism-flow" / TEMPLATE_FILENAME).write_text(TEMPLATE_TEXT)
    (tmp_path / "workspace" / REQUIREMENTS_FILENAME).write_text("existing requirements")

    def _fake_run_handoff(prompt_text, workspace_dir, stage_name, output_filename=None, target_language="en"):
        (workspace_dir / REQUIREMENTS_FILENAME).write_text("new requirements")

    monkeypatch.setattr(requirements_stage.handoff, "run_handoff", _fake_run_handoff)

    result = runner.invoke(cli, ["plan", "draft-requirements", "--yes"])

    assert result.exit_code == 0, result.output
    assert (tmp_path / "workspace" / REQUIREMENTS_FILENAME).read_text() == "new requirements"


def test_build_requirements_prompt_overview_heading_parameter():
    default = requirements_stage.build_requirements_prompt("T", "O", None, None)
    custom = requirements_stage.build_requirements_prompt("T", "O", None, None, overview_heading="Work item")

    assert default == "T\n\n## Approved overview\n\nO"
    assert custom == "T\n\n## Work item\n\nO"
