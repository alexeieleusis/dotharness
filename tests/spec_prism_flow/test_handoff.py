import io
import subprocess

import pytest

from dotharness.spec_prism_flow import handoff
from dotharness.spec_prism_flow.handoff import HandoffError, run_handoff


def _confirm_and_write(output_path, content):
    def _confirm(*args, **kwargs):
        output_path.write_text(content)
        return True

    return _confirm


def test_writes_prompt_file_and_prints_paths(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(handoff.typer, "confirm", _confirm_and_write(tmp_path / "stage_output.md", "output content"))

    result = run_handoff("do the thing", tmp_path, "stage")

    assert (tmp_path / "stage_prompt.md").read_text() == "do the thing"
    assert result == "output content"
    captured = capsys.readouterr()
    assert str(tmp_path / "stage_prompt.md") in captured.out
    assert str(tmp_path / "stage_output.md") in captured.out


def test_uses_explicit_output_filename(tmp_path, monkeypatch):
    monkeypatch.setattr(handoff.typer, "confirm", _confirm_and_write(tmp_path / "00-overview.md", "overview content"))

    result = run_handoff("prompt", tmp_path, "stage", output_filename="00-overview.md")

    assert result == "overview content"


def test_raises_handoff_error_when_output_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(handoff.typer, "confirm", lambda *a, **k: True)

    with pytest.raises(HandoffError) as exc_info:
        run_handoff("prompt", tmp_path, "stage")
    assert str(tmp_path / "stage_output.md") in str(exc_info.value)


def test_stale_output_from_prior_attempt_is_rejected(tmp_path, monkeypatch):
    monkeypatch.setattr(handoff.typer, "confirm", lambda *a, **k: True)
    (tmp_path / "stage_output.md").write_text("stale content from a prior run")

    with pytest.raises(HandoffError) as exc_info:
        run_handoff("prompt", tmp_path, "stage")
    assert str(tmp_path / "stage_output.md") in str(exc_info.value)


def test_no_answer_reprompts_before_yes(tmp_path, monkeypatch):
    answers = iter([False, False, True])
    output_path = tmp_path / "stage_output.md"

    def _confirm(*args, **kwargs):
        answer = next(answers)
        if answer:
            output_path.write_text("output content")
        return answer

    monkeypatch.setattr(handoff.typer, "confirm", _confirm)

    result = run_handoff("prompt", tmp_path, "stage")

    assert result == "output content"
    assert next(answers, "exhausted") == "exhausted"


def test_does_not_spawn_any_subprocess(tmp_path, monkeypatch):
    def _forbidden_run(*args, **kwargs):
        raise AssertionError

    monkeypatch.setattr(subprocess, "run", _forbidden_run)
    monkeypatch.setattr(handoff.typer, "confirm", _confirm_and_write(tmp_path / "stage_output.md", "output content"))
    monkeypatch.setenv("TMUX", "fake-tmux-socket,12345,0")

    result = run_handoff("prompt", tmp_path, "stage")

    assert result == "output content"


def test_handoff_contract_strings_with_real_confirm(tmp_path, monkeypatch, capsys):
    output_path = tmp_path / "stage_output.md"
    monkeypatch.setattr("sys.stdin", io.StringIO("n\ny\n"))

    real_confirm = handoff.typer.confirm

    def _confirm(*args, **kwargs):
        result = real_confirm(*args, **kwargs)
        if result:
            output_path.write_text("output content")
        return result

    monkeypatch.setattr(handoff.typer, "confirm", _confirm)

    run_handoff("prompt", tmp_path, "stage")

    out = capsys.readouterr().out
    assert f"Prompt written to: {tmp_path / 'stage_prompt.md'}" in out
    assert f"Expected output at: {output_path}" in out
    assert out.count("Agent finished writing output? [y/N]") == 2


def test_en_prompt_file_is_byte_identical(tmp_path, monkeypatch):
    monkeypatch.setattr(handoff.typer, "confirm", _confirm_and_write(tmp_path / "stage_output.md", "x"))

    run_handoff("do the thing\n", tmp_path, "stage", target_language="en")

    assert (tmp_path / "stage_prompt.md").read_bytes() == b"do the thing\n"


def test_es_prompt_file_starts_with_input_and_ends_with_directive(tmp_path, monkeypatch):
    from dotharness.language import language_directive

    monkeypatch.setattr(handoff.typer, "confirm", _confirm_and_write(tmp_path / "stage_output.md", "x"))

    run_handoff("do the thing", tmp_path, "stage", target_language="es")

    text = (tmp_path / "stage_prompt.md").read_text()
    assert text.startswith("do the thing")
    assert text.endswith(language_directive("es"))


def _cfg(tmp_path, language):
    from dotharness.spec_prism_flow.config import AgentConfig, HarnessSection, PlanConfig, SpecPrismFlowConfig

    return SpecPrismFlowConfig(
        agent=AgentConfig(),
        plan=PlanConfig(workspace_dir=tmp_path, phase_dir=tmp_path / "phases"),
        harness=HarnessSection(knowledge_dir=tmp_path / "knowledge"),
        target_language=language,
    )


def _prompts_via_real_handoff(tmp_path, monkeypatch, language):
    """Run all three handoff stages with the real run_handoff; return {stage: prompt bytes}."""
    from dotharness.spec_prism_flow import generator, overview_stage, requirements_stage
    from dotharness.spec_prism_flow.chunk import Chunk
    from dotharness.spec_prism_flow.requirements_stage import TEMPLATE_FILENAME
    from dotharness.spec_prism_flow.workspace import init_workspace

    cfg = _cfg(tmp_path, language)
    ws = cfg.plan.workspace_dir
    tmp_path.mkdir(parents=True, exist_ok=True)
    brief = tmp_path / "brief.md"
    brief.write_text("brief content")
    init_workspace(ws, brief, None, None, [])
    template_dir = cfg.harness.knowledge_dir / "spec-prism-flow"
    template_dir.mkdir(parents=True)
    (template_dir / TEMPLATE_FILENAME).write_text("template text\n")

    outputs = iter([
        ("decompose_A-1_output.md", "LEAF\ndoc"),
        ("00-overview.md", "overview"),
        ("requirements.md", "requirements"),
    ])

    def _confirm(*args, **kwargs):
        name, content = next(outputs)
        (ws / name).write_text(content)
        return True

    monkeypatch.setattr(handoff.typer, "confirm", _confirm)
    chunk = Chunk(path="A-1", name="auth", file_scope_estimate=[], requirements_slice="slice", depth=1)
    generator.run_generator(chunk, cfg)
    overview_stage.run_draft_overview(cfg)
    # Stub the review so only the handoff prompt is exercised.
    monkeypatch.setattr(requirements_stage.prose_review, "review_document", _noop_review)
    import asyncio

    asyncio.run(requirements_stage.run_draft_requirements(cfg))
    return {f.name: f.read_bytes().replace(str(tmp_path).encode(), b"<root>") for f in ws.glob("*_prompt.md")}


async def _noop_review(*args, **kwargs):
    return None


def test_three_stage_prompts_en_have_no_directive_and_es_append_it(tmp_path, monkeypatch):
    from dotharness.language import language_directive

    en = _prompts_via_real_handoff(tmp_path / "en", monkeypatch, "en")
    es = _prompts_via_real_handoff(tmp_path / "es", monkeypatch, "es")

    directive = language_directive("es")
    assert len(en) == len(es) == 3
    assert len(directive) < 600
    for name, en_bytes in en.items():
        assert directive.encode() not in en_bytes
        assert es[name] == en_bytes + b"\n\n" + directive.encode()


@pytest.mark.parametrize("language", ["en", "es"])
async def test_review_document_passes_language_and_does_not_skip(tmp_path, monkeypatch, language):
    from types import SimpleNamespace

    from dotharness.spec_prism_flow import prose_review
    from dotharness.spec_prism_flow.config import ProseReviewConfig

    seen = {}

    async def _launch(backend, prompt, **kwargs):
        seen.update(kwargs)
        return SimpleNamespace(timed_out=False, not_found=False, returncode=0)

    async def _toplevel(_p):
        return tmp_path

    monkeypatch.setattr(prose_review, "launch", _launch)
    monkeypatch.setattr(prose_review, "git_toplevel", _toplevel)
    target = tmp_path / "doc.md"
    target.write_text("x")

    await prose_review.review_document(ProseReviewConfig(enabled=True), target, language)

    assert seen["target_language"] == language


async def test_review_document_default_language_is_en(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from dotharness.spec_prism_flow import prose_review
    from dotharness.spec_prism_flow.config import ProseReviewConfig

    seen = {}

    async def _launch(backend, prompt, **kwargs):
        seen.update(kwargs)
        return SimpleNamespace(timed_out=False, not_found=False, returncode=0)

    async def _toplevel(_p):
        return tmp_path

    monkeypatch.setattr(prose_review, "launch", _launch)
    monkeypatch.setattr(prose_review, "git_toplevel", _toplevel)
    target = tmp_path / "doc.md"
    target.write_text("x")

    await prose_review.review_document(ProseReviewConfig(enabled=True), target)

    assert seen["target_language"] == "en"
