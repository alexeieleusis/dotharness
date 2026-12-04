from __future__ import annotations

import ast
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

import pytest

from dotharness.sisyphus import digest
from dotharness.sisyphus.config import DigestConfig, ProjectConfig, SisyphusConfig
from dotharness.sisyphus.digest import (
    SECTIONS,
    DeclinedEntry,
    DigestReport,
    DigestWriteError,
    DoneEntry,
    NeedsYou,
    StageTiming,
    render_digest,
    write_digest,
)
from dotharness.sisyphus.runrecord import RunRecord


def _config(path: str | None, workspace: str | None = None) -> SisyphusConfig:
    return SisyphusConfig(
        project=ProjectConfig(workspace_dir=workspace), digest=DigestConfig(path_template=cast(str, path))
    )


def _headings(text: str) -> list[str]:
    return [line[3:] for line in text.splitlines() if line.startswith("## ")]


def test_success_run_has_six_sections_in_order(tmp_path: Path) -> None:
    rec = RunRecord.open(tmp_path / "ws", "ENG-1")
    rec.mark_stage("build", "complete")
    report = DigestReport(done=(DoneEntry("PR #5 opened", ("make check ok", "make test ok")),))
    text = render_digest([rec], report)
    assert _headings(text) == list(SECTIONS)
    assert "PR #5 opened (evidence: make check ok; make test ok)" in text
    assert "## Needs you\n\nNone" in text
    assert "## Declined\n\nNone" in text


def test_early_failure_run_has_six_sections(tmp_path: Path) -> None:
    rec = RunRecord.open(tmp_path / "ws", "ENG-2")
    rec.mark_stage("intake")
    rec.set_checkpoint("C1")
    text = render_digest([rec])
    assert _headings(text) == list(SECTIONS)
    assert "1. [C1] ENG-2:" in text
    assert "Stage reached: intake (in_progress)" in text


def test_empty_run_still_renders() -> None:
    text = render_digest([])
    assert _headings(text) == list(SECTIONS)
    assert text.count("\nNone\n") == 6


def test_report_entries_and_limits(tmp_path: Path) -> None:
    rec = RunRecord.open(tmp_path / "ws", "ENG-3")
    rec.set_checkpoint("C6")
    report = DigestReport(
        needs_you=(NeedsYou("ENG-3", "C6", "Raise max_run_minutes?"),),
        declined=(DeclinedEntry("CI job lint on PR 9", "did not reproduce locally"),),
        deviations=("leaf 3 renamed a module",),
        limits_hit=("max_leaves_per_run reached",),
        timings=(StageTiming("ENG-3", "build", 12.4, 1000), StageTiming("ENG-3", "plan", 3.0)),
    )
    text = render_digest([rec], report)
    assert "1. [C6] ENG-3: Raise max_run_minutes?" in text
    assert text.count("[C6] ENG-3") == 1  # not duplicated by the record
    assert "did not reproduce locally" in text
    assert "leaf 3 renamed a module" in text
    assert "max_leaves_per_run reached" in text
    assert "ENG-3: checkpoint C6 raised" in text
    assert "ENG-3 / build: 12s, 1000 tokens" in text
    assert "ENG-3 / plan: 3s, tokens not reported" in text


def test_write_digest_expands_template(tmp_path: Path) -> None:
    cfg = _config("<workspace_dir>/out/digest-<date>.md", str(tmp_path))
    path = write_digest([], cfg, today=datetime(2026, 10, 16, tzinfo=UTC))
    assert path == tmp_path / "out" / "digest-2026-10-16.md"
    assert _headings(path.read_text()) == list(SECTIONS)
    assert len(list((tmp_path / "out").iterdir())) == 1


def test_second_write_same_day_keeps_first_digest(tmp_path: Path) -> None:
    cfg = _config(str(tmp_path / "digest-<date>.md"))
    today = datetime(2026, 10, 16, tzinfo=UTC)
    first = write_digest([], cfg, DigestReport(deviations=("first run",)), today=today)
    first_text = first.read_text()
    second = write_digest([], cfg, DigestReport(deviations=("second run",)), today=today)
    third = write_digest([], cfg, today=today)
    assert first == tmp_path / "digest-2026-10-16.md"
    assert second == tmp_path / "digest-2026-10-16-2.md"
    assert third == tmp_path / "digest-2026-10-16-3.md"
    assert first.read_text() == first_text
    assert "first run" in first_text
    assert "second run" in second.read_text()
    assert {p.name for p in tmp_path.iterdir()} == {first.name, second.name, third.name}


def test_missing_template_raises() -> None:
    with pytest.raises(DigestWriteError):
        write_digest([], _config(None))
    with pytest.raises(DigestWriteError, match="workspace_dir"):
        write_digest([], _config("<workspace_dir>/d.md"))


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_unwritable_path_raises(tmp_path: Path) -> None:
    ro = tmp_path / "ro"
    ro.mkdir()
    ro.chmod(0o555)
    try:
        with pytest.raises(DigestWriteError, match="cannot write digest"):
            write_digest([], _config(str(ro / "sub" / "d.md")))
    finally:
        ro.chmod(0o755)


FORBIDDEN_IMPORTS = ("dotharness.pr_review", "dotharness.vibe_heal", "dotharness.spec_prism_flow")


def _forbidden_imports(source: str) -> set[str]:
    mods: set[str] = set()
    for n in ast.walk(ast.parse(source)):
        if isinstance(n, ast.ImportFrom) and n.module:
            mods.add(n.module)
            mods |= {f"{n.module}.{a.name}" for a in n.names}
        elif isinstance(n, ast.Import):
            mods |= {a.name for a in n.names}
    return {m for m in mods if any(m == f or m.startswith(f + ".") for f in FORBIDDEN_IMPORTS)}


def test_no_harness_imports() -> None:
    assert not _forbidden_imports(Path(digest.__file__).read_text())


def test_forbidden_import_guard_flags_violations() -> None:
    assert _forbidden_imports("from dotharness.pr_review import backend")
    assert _forbidden_imports("from dotharness import vibe_heal")
    assert _forbidden_imports("import dotharness.spec_prism_flow.config")
    assert not _forbidden_imports("from dotharness.sisyphus import config")


def test_needs_entry_with_text_indents_continuation_under_number() -> None:
    from dotharness.sisyphus.digest import NeedsYou, render_digest

    entries = tuple(
        NeedsYou(
            f"I-{n}", "C3", "Q.", "Do it.", "cmd", "Line one.\n\n2. looks like a list\nkey: value", "/ws/x.json.stop"
        )
        for n in range(1, 11)
    )
    lines = render_digest([], DigestReport(needs_you=entries)).splitlines()
    first = lines.index("1. [C3] I-1: Q.")
    assert lines[first + 1 : first + 4] == ["   Line one.", "", "   2. looks like a list"]
    assert lines[first + 4] == "   key: value"
    assert "   Stop record: `/ws/x.json.stop`" in lines
    ten = lines.index("10. [C3] I-10: Q.")
    assert lines[ten + 1] == "    Line one."  # width of "10. "
    assert "Detail:" not in "\n".join(lines)


def test_c8_question_names_code_host_not_github() -> None:
    from dotharness.sisyphus.rails import Checkpoint

    question = digest.CHECKPOINT_QUESTIONS[Checkpoint.C8.value]
    assert "code host" in question
    assert "Linear" in question
    assert "GitHub" not in question


def test_digest_path_placeholder_constants() -> None:
    from dotharness.sisyphus import intake
    from dotharness.sisyphus.config import WORKSPACE_DIR_PLACEHOLDER

    assert set(digest.DIGEST_PATH_PLACEHOLDERS) == {"<date>", "<workspace_dir>"}
    assert WORKSPACE_DIR_PLACEHOLDER in digest.DIGEST_PATH_PLACEHOLDERS
    assert WORKSPACE_DIR_PLACEHOLDER in intake.BRIEF_PATH_PLACEHOLDERS


def test_resolve_digest_path_tokens_and_error_text_unchanged() -> None:
    today = datetime(2026, 1, 2, tzinfo=UTC)
    ok = digest.resolve_digest_path(_config("<workspace_dir>/<date>.md", workspace="/ws"), today)
    assert ok == Path("/ws/2026-01-02.md")
    with pytest.raises(
        digest.DigestWriteError,
        match=r"path_template uses <workspace_dir> but \[project\]\.workspace_dir is not set",
    ):
        digest.resolve_digest_path(_config("<workspace_dir>/<date>.md"), today)
