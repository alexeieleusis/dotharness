from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from dotharness.code_host.limits import DISCLAIMER, DISCLAIMER_SEPARATOR, DISCLAIMER_SUFFIX_LEN, append_disclaimer
from dotharness.sisyphus import prbody
from dotharness.sisyphus.pick import mentions_issue
from dotharness.sisyphus.prbody import (
    MAX_BODY_CHARS,
    MAX_TITLE_CHARS,
    PLAN_NOT_MATCHED_NOTE,
    _refactor_handoff_lines,
    _refactor_record_lines,
    clean_title,
    commit_log_args,
    compose_body,
    derive_title,
    extract_decisions,
    extract_deviations,
    extract_summary,
    fallback_title,
    format_decisions,
    format_refactor_section,
    leaf_stems,
    list_phases,
    locate_phase_dir,
    locate_plan_dir,
    parse_commits,
    plan_dir_matches_brief,
    read_requirements,
    redact_paths,
    sanitise,
    select_handoffs,
    work_item_header,
)
from tests.sisyphus.conftest import forbidden_imports

STEMS = ["01-alpha-leaf", "02-beta-leaf"]


def test_module_imports_neither_harness_nor_spec_prism() -> None:
    assert not forbidden_imports(Path(prbody.__file__).read_text())
    assert PLAN_NOT_MATCHED_NOTE.startswith("Note:")


def test_locate_dirs(tmp_path: Path) -> None:
    spf = tmp_path / "spf.toml"
    spf.write_text('[plan]\nworkspace_dir = "ws"\nphase_dir = "/abs/phases"\n')
    assert locate_plan_dir(spf, tmp_path / "repo") == tmp_path / "repo" / "ws"
    assert locate_phase_dir(spf, tmp_path) == Path("/abs/phases")
    assert locate_plan_dir(tmp_path / "missing.toml", tmp_path) is None
    spf.write_text("not [ toml")
    assert locate_plan_dir(spf, tmp_path) is None
    spf.write_text("[agent]\n")
    assert locate_plan_dir(spf, tmp_path) is None


def test_ownership(tmp_path: Path) -> None:
    brief = tmp_path / "b.md"
    brief.write_text("x")
    plan = tmp_path / "plan"
    plan.mkdir()
    assert not plan_dir_matches_brief(plan, brief)
    (plan / "init_manifest.json").write_text("{bad")
    assert not plan_dir_matches_brief(plan, brief)
    (plan / "init_manifest.json").write_text("{}")
    assert not plan_dir_matches_brief(plan, brief)
    (plan / "init_manifest.json").write_text(json.dumps({"brief": str(tmp_path / "other.md")}))
    assert not plan_dir_matches_brief(plan, brief)
    (plan / "init_manifest.json").write_text(json.dumps({"brief": str(tmp_path / "sub" / ".." / "b.md")}))
    assert plan_dir_matches_brief(plan, brief)


def test_leaf_stems(tmp_path: Path) -> None:
    (tmp_path / "02-b-leaf.md").write_text("")
    (tmp_path / "01-a-leaf.md").write_text("")
    (tmp_path / "notes.md").write_text("")
    assert leaf_stems(tmp_path) == ["01-a-leaf", "02-b-leaf"]
    (tmp_path / "graph.json").write_text("{bad")
    assert leaf_stems(tmp_path) == ["01-a-leaf", "02-b-leaf"]
    (tmp_path / "graph.json").write_text(json.dumps({"nodes": ["02-b-leaf", "01-a-leaf"]}))
    assert leaf_stems(tmp_path) == ["02-b-leaf", "01-a-leaf"]


def test_select_handoffs(tmp_path: Path) -> None:
    for n in ("01-alpha-leaf.md", "01-alpha-leaf-followup.md", "02-02-beta-leaf.md", "1-alpha-leaf.md", "01-other.md"):
        (tmp_path / n).write_text("")
    got = select_handoffs(tmp_path, STEMS)
    assert [p.name for p in got["01-alpha-leaf"]] == ["01-alpha-leaf-followup.md", "01-alpha-leaf.md"]
    assert [p.name for p in got["02-beta-leaf"]] == ["02-02-beta-leaf.md"]


def test_select_handoffs_accepts_short_names(tmp_path: Path) -> None:
    for n in (
        "01-alpha.md",
        "01-alpha-followup.md",
        "01-alpha-leaf.md",
        "02-01-alpha.md",
        "refactor-alpha.md",
        "refactor-alpha-leaf.md",
        "1-alpha.md",
        "1-alpha-leaf.md",
        "01-other.md",
    ):
        (tmp_path / n).write_text("")
    got = select_handoffs(tmp_path, STEMS)
    assert sorted(p.name for p in got["01-alpha-leaf"]) == [
        "01-alpha-followup.md",
        "01-alpha-leaf.md",
        "01-alpha.md",
        "02-01-alpha.md",
    ]
    assert got["02-beta-leaf"] == []


def test_select_handoffs_short_names_not_leaf_only(tmp_path: Path) -> None:
    (tmp_path / "01-alpha.md").write_text("")
    assert select_handoffs(tmp_path, ["01-alpha"]) == {"01-alpha": [tmp_path / "01-alpha.md"]}
    assert select_handoffs(tmp_path, ["01--leaf"])["01--leaf"] == []


def test_select_handoffs_short_names_single_attribution(tmp_path: Path) -> None:
    for n in ("01-alpha.md", "02-beta.md", "02-beta-followup.md"):
        (tmp_path / n).write_text("")
    got = select_handoffs(tmp_path, STEMS)
    assert [p.name for p in got["01-alpha-leaf"]] == ["01-alpha.md"]
    assert [p.name for p in got["02-beta-leaf"]] == ["02-beta-followup.md", "02-beta.md"]


def test_deviations_short_name_handoff(tmp_path: Path) -> None:
    (tmp_path / "01-alpha.md").write_text(_handoff("Used A instead of B."))
    out = extract_deviations(tmp_path, STEMS)
    assert "no handoffs found" not in out
    assert out.startswith("- 01-alpha-leaf: Used A instead of B.")


def test_select_handoffs_ignores_refactor_handoffs(tmp_path: Path) -> None:
    for n in (
        "refactor-generic.md",
        "refactor-fastapi.md",
        "refactor-react.md",
        "refactor-01-alpha-leaf.md",
        "refactor-02-beta-leaf.md",
        "refactor-alpha-leaf.md",
        "refactor-beta-leaf.md",
    ):
        (tmp_path / n).write_text("")
    assert select_handoffs(tmp_path, STEMS) == {"01-alpha-leaf": [], "02-beta-leaf": []}
    (tmp_path / "01-alpha-leaf.md").write_text("")
    got = select_handoffs(tmp_path, STEMS)
    assert [p.name for p in got["01-alpha-leaf"]] == ["01-alpha-leaf.md"]
    assert got["02-beta-leaf"] == []


def test_summary(tmp_path: Path) -> None:
    (tmp_path / "requirements.md").write_text(
        "# T\n## 1. Purpose\nP\n## 2. Problem\nQ\nmore\n## 3. Goals\nG\n## 5. Glossary\nX\n"
    )
    out = extract_summary(tmp_path)
    assert "P" in out and "Q\nmore" in out and "G" in out and "Glossary" not in out
    assert "## 4." not in out


def test_summary_degradation(tmp_path: Path) -> None:
    assert extract_summary(tmp_path).startswith("Note:")
    (tmp_path / "requirements.md").write_text("## 5. Other\nx\n")
    assert extract_summary(tmp_path).startswith("Note:")
    assert "\n" not in extract_summary(tmp_path)


def _phase_dir(tmp_path: Path) -> Path:
    (tmp_path / "graph.json").write_text(json.dumps({"nodes": STEMS}))
    return tmp_path


def test_commit_log_args_and_parse() -> None:
    assert commit_log_args("main")[-1] == "origin/main..HEAD"
    assert parse_commits("abc\tPhase 01: x\nbad line\n\n") == [("abc", "Phase 01: x")]


def test_list_phases(tmp_path: Path) -> None:
    log = "aaa\tPhase 01: whatever\nbbb\tsomething\nccc\tPhase 01: beta-leaf done\n"
    out = list_phases(_phase_dir(tmp_path), log).splitlines()
    assert out[0] == "- 01-alpha-leaf: aaa Phase 01: whatever"
    # stem match wins over the number match
    assert out[1] == "- 02-beta-leaf: ccc Phase 01: beta-leaf done"
    assert out[-2:] == ["Commits not matched to a phase:", "- bbb something"]


def test_list_phases_leaf_without_commit(tmp_path: Path) -> None:
    out = list_phases(_phase_dir(tmp_path), "")
    assert out == "- 01-alpha-leaf\n- 02-beta-leaf"


def test_list_phases_degradation(tmp_path: Path) -> None:
    assert list_phases(_phase_dir(tmp_path), None).startswith("Note:")
    assert list_phases(tmp_path / "nope", "").startswith("Note:")


def _handoff(deviation: str) -> str:
    return f"### Handoff\n- Done: x\n- Deviations from the plan: {deviation}\n- Context: y\n"


def test_deviations(tmp_path: Path) -> None:
    (tmp_path / "01-alpha-leaf.md").write_text(
        "- Done: x\n- Deviations from the plan: Used A\n  instead of B.\n\nmore\n- Context: y\n"
    )
    (tmp_path / "02-beta-leaf.md").write_text(_handoff("None."))
    out = extract_deviations(tmp_path, STEMS)
    assert out == "- 01-alpha-leaf: Used A\n  instead of B.\n\nmore"


def test_deviations_all_none(tmp_path: Path) -> None:
    (tmp_path / "01-alpha-leaf.md").write_text(_handoff("none"))
    (tmp_path / "02-beta-leaf.md").write_text(_handoff("None!"))
    assert extract_deviations(tmp_path, STEMS) == "None reported."


def test_deviations_notes(tmp_path: Path) -> None:
    (tmp_path / "01-alpha-leaf.md").write_text("- Done: x\n")
    out = extract_deviations(tmp_path, STEMS)
    assert "no deviations bullet found in handoff 01-alpha-leaf.md" in out
    assert "no handoff found for 02-beta-leaf" in out
    assert "None reported" not in out


def test_deviations_missing_dir(tmp_path: Path) -> None:
    out = extract_deviations(tmp_path / "handoffs", STEMS)
    assert out.startswith("Note:") and "\n" not in out


def test_deviation_with_none_and_a_missing_handoff_is_not_none_reported(tmp_path: Path) -> None:
    (tmp_path / "01-alpha-leaf.md").write_text(_handoff("None"))
    out = extract_deviations(tmp_path, STEMS)
    assert out == "Note: no handoff found for 02-beta-leaf."


def test_deviations_none_with_explanation(tmp_path: Path) -> None:
    (tmp_path / "01-alpha-leaf.md").write_text(_handoff("None. Defaults D-1 applied."))
    (tmp_path / "02-beta-leaf.md").write_text(_handoff("None (used defaults)"))
    assert extract_deviations(tmp_path, STEMS) == "None reported."
    (tmp_path / "02-beta-leaf.md").write_text(_handoff("None, see notes"))
    assert extract_deviations(tmp_path, STEMS) == "None reported."


def test_deviations_none_lookalikes_are_deviations(tmp_path: Path) -> None:
    (tmp_path / "01-alpha-leaf.md").write_text(_handoff("None of the checks ran"))
    (tmp_path / "02-beta-leaf.md").write_text(_handoff("Nonexistent files were touched"))
    out = extract_deviations(tmp_path, STEMS).splitlines()
    assert out == ["- 01-alpha-leaf: None of the checks ran", "- 02-beta-leaf: Nonexistent files were touched"]


def test_deviations_all_missing_is_one_line(tmp_path: Path) -> None:
    out = extract_deviations(tmp_path, STEMS)
    assert out == "Note: no handoffs found for any of the 2 leaves; deviations could not be checked."


BRIEF = "# B\n\n## Open decisions log\n\n- D-1: Who owns it? Status: resolved - the item.\n- D-2: Resolved: use GitHub.\n- D-3: open?\n"


def test_format_decisions() -> None:
    out = format_decisions(BRIEF).splitlines()
    assert len(out) == 2
    assert out[0].startswith("- 1. ") and "Who owns it?" in out[0] and "the item" in out[0]
    assert "use GitHub" in out[1]


def test_format_decisions_empty() -> None:
    assert format_decisions("# B\n\nnothing\n") == ""


def test_extract_decisions(tmp_path: Path) -> None:
    brief = tmp_path / "b.md"
    brief.write_text(BRIEF)
    assert "Who owns it?" in extract_decisions(brief)
    assert extract_decisions(tmp_path / "missing.md").startswith("Note:")


# ------------------------------------------------------ sanitise and compose


def test_sanitise_blocks_mentions_and_issue_refs() -> None:
    text = "#5 start\nsee (#6), x:#7. @alice and @bob-x\n```\n#8 @carol\n```\nowner/repo#9 a@b"
    out = sanitise(text)
    for n in (5, 6, 7, 8, 9):
        assert not mentions_issue(out, n)
    assert "@alice" not in out and "@carol" not in out and "@bob" not in out
    assert "a@\u200bb" in out
    assert "</details>" not in sanitise("x </DETAILS> y </details>")


def test_redact_paths_each_form_longest_first(tmp_path: Path) -> None:
    home = tmp_path / "home"
    ws = home / "ws"
    plan = ws / "plan-1"
    text = f"{plan}/requirements.md {ws}/handoffs {home}/x $HOME/y ${{HOME}}/z ~/ok"
    out = redact_paths(text, ws, plan, home)
    assert out == "<plan-dir>/requirements.md <workspace>/handoffs ~/x ~/y ~/z ~/ok"


def _compose(
    tmp_path: Path,
    *,
    summary: str = "",
    phases: str = "",
    decisions: str = "",
    deviations: str = "",
    requirements: str | None = None,
    max_chars: int = MAX_BODY_CHARS,
    disclaimer: bool = False,
) -> str:
    ws = tmp_path / "ws"
    return compose_body(
        "o/r#109",
        summary=summary,
        phases=phases,
        decisions=decisions,
        deviations=deviations,
        requirements=requirements,
        workspace=ws,
        plan_dir=ws / "plan",
        home=tmp_path,
        max_chars=max_chars,
        disclaimer=disclaimer,
    )


def test_compose_order_and_header(tmp_path: Path) -> None:
    body = _compose(
        tmp_path,
        summary="S #109 @bob",
        phases="P",
        decisions="D",
        deviations="V",
        requirements=f"# Req {tmp_path}/ws/x\n</details>\n#12",
    )
    assert body.startswith("Closes o/r#109\n\n## Summary")
    idx = [body.index(m) for m in ("## Summary", "## Phases", "## Decisions", "## Deviations", "<details>")]
    assert idx == sorted(idx)
    assert body.count("</details>") == 1 and body.endswith("</details>")
    assert str(tmp_path) not in body
    assert "<summary>Full requirements</summary>\n\n# Req" in body
    assert not mentions_issue(body, 109) and not mentions_issue(body, 12)
    assert (
        compose_body("o/r#109", workspace=tmp_path, disclaimer=False)
        == "Closes o/r#109\n\nNote: `requirements.md` is missing or unreadable; full requirements omitted."
    )


def test_compose_oversize_drops_details_first(tmp_path: Path) -> None:
    body = _compose(tmp_path, summary="short", requirements="x" * (MAX_BODY_CHARS + 10))
    assert "<details>" not in body and "short" in body
    assert "<plan-dir>/requirements.md" in body and len(body) <= MAX_BODY_CHARS


def test_compose_oversize_truncates_remaining(tmp_path: Path) -> None:
    body = _compose(tmp_path, summary="```\n" + "y" * (MAX_BODY_CHARS * 2), phases="late", requirements="r")
    assert len(body) <= MAX_BODY_CHARS
    assert body.startswith("Closes o/r#109")
    assert "late" not in body and "truncated" in body and "<plan-dir>/requirements.md" in body
    assert body.count("```") % 2 == 0


def test_compose_max_chars_truncates_with_note_last(tmp_path: Path) -> None:
    body = _compose(tmp_path, summary="word " * 2000, requirements="r", max_chars=4000)
    assert len(body) <= 4000
    assert body.startswith("Closes o/r#109\n\n")
    assert body.endswith(prbody.TRUNCATED_NOTE)


def test_compose_max_chars_non_bmp_counts_code_points(tmp_path: Path) -> None:
    body = _compose(tmp_path, summary="\U0001f600" * 5000, requirements="r", max_chars=1000)
    assert len(body) <= 1000
    assert body.startswith("Closes o/r#109")
    assert body.endswith(prbody.TRUNCATED_NOTE)


def test_compose_max_chars_default_matches_explicit_60000(tmp_path: Path) -> None:
    cases: list[dict[str, Any]] = [
        {"summary": "short", "requirements": "x" * (MAX_BODY_CHARS + 10)},
        {"summary": "```\n" + "y" * (MAX_BODY_CHARS * 2), "phases": "late", "requirements": "r"},
    ]
    for kw in cases:
        assert _compose(tmp_path, max_chars=60000, **kw) == _compose(tmp_path, **kw)
    full_note = _compose(tmp_path, max_chars=60000, summary="short", requirements="x" * (MAX_BODY_CHARS + 10))
    assert prbody.FULL_FILE_NOTE in full_note and prbody.TRUNCATED_NOTE not in full_note
    trunc = _compose(tmp_path, max_chars=60000, summary="y" * (MAX_BODY_CHARS * 2), requirements="r")
    assert len(trunc) == MAX_BODY_CHARS and trunc.endswith(prbody.TRUNCATED_NOTE)


def test_compose_max_chars_small_limits_keep_header(tmp_path: Path) -> None:
    header = prbody.work_item_header("o/r#109")
    kw: dict[str, Any] = {"summary": "s" * 500, "requirements": "r"}
    # Limit fits the header but not the note: header plus as much as fits, no exception.
    body = _compose(tmp_path, max_chars=len(header) + 5, **kw)
    assert body.startswith(header) and len(body) == len(header) + 5
    # Limit below the header, and zero or negative: the header unchanged.
    for limit in (len(header) - 3, 0, -10):
        assert _compose(tmp_path, max_chars=limit, **kw) == header
    # Absurdly large limit: nothing is cut.
    big = _compose(tmp_path, max_chars=10**9, summary="y" * (MAX_BODY_CHARS * 2), requirements="r")
    assert prbody.TRUNCATED_NOTE not in big and len(big) > MAX_BODY_CHARS


def test_read_requirements_degrades(tmp_path: Path) -> None:
    assert read_requirements(None) is None
    assert read_requirements(tmp_path) is None
    (tmp_path / "requirements.md").write_bytes(b"\xff\xfe")
    assert read_requirements(tmp_path) is None
    (tmp_path / "requirements.md").write_text("ok")
    assert read_requirements(tmp_path) == "ok"


async def _build(
    tmp_path: Path,
    plan: Path,
    git_out: str | None = "abc\tPhase 01: alpha\n",
    max_chars: int = MAX_BODY_CHARS,
    disclaimer: bool = False,
) -> str:
    async def run_git(_args: object) -> str | None:
        return git_out

    return await prbody.build_body(
        "w",
        brief_path=tmp_path / "b.md",
        plan_dir=plan,
        phase_dir=_phase_dir(tmp_path / "phases"),
        base_branch="main",
        workspace=tmp_path,
        run_git=run_git,
        max_chars=max_chars,
        disclaimer=disclaimer,
    )


async def test_build_body_forwards_max_chars(tmp_path: Path) -> None:
    (tmp_path / "phases").mkdir()
    (tmp_path / "b.md").write_text("x")
    plan = tmp_path / "plan"
    plan.mkdir()
    (plan / "requirements.md").write_text("## 1. Goal\n\n" + "Ship it. " * 500)
    (plan / "init_manifest.json").write_text(json.dumps({"brief": str(tmp_path / "b.md")}))
    body = await _build(tmp_path, plan, max_chars=800)
    assert len(body) <= 800 and body.startswith("Closes w") and body.endswith(prbody.TRUNCATED_NOTE)
    assert len(await _build(tmp_path, plan)) > 800


async def test_build_body_full_and_degraded(tmp_path: Path) -> None:
    (tmp_path / "phases").mkdir()
    (tmp_path / "b.md").write_text("x")
    plan = tmp_path / "plan"
    plan.mkdir()
    (plan / "requirements.md").write_text("## 1. Goal\n\nShip it.\n")
    (plan / "init_manifest.json").write_text(json.dumps({"brief": str(tmp_path / "b.md")}))
    body = await _build(tmp_path, plan)
    assert "Ship it." in body
    assert "01-alpha-leaf: abc Phase 01: alpha" in body
    assert "Phases unavailable: git log failed" in await _build(tmp_path, plan, None)
    (plan / "init_manifest.json").unlink()
    assert PLAN_NOT_MATCHED_NOTE in await _build(tmp_path, plan)


async def _build_refactor(tmp_path: Path, **kw: Any) -> str:
    plan = tmp_path / "plan"
    plan.mkdir(exist_ok=True)
    (tmp_path / "phases").mkdir(exist_ok=True)
    (tmp_path / "b.md").write_text("x")
    (plan / "requirements.md").write_text("## 1. Goal\n\nShip it.\n")
    (plan / "init_manifest.json").write_text(json.dumps({"brief": str(tmp_path / "b.md")}))

    async def run_git(_args: object) -> str | None:
        return "abc\tPhase 01: alpha\n"

    return await prbody.build_body(
        "w",
        brief_path=tmp_path / "b.md",
        plan_dir=plan,
        phase_dir=_phase_dir(tmp_path / "phases"),
        base_branch="main",
        workspace=tmp_path,
        run_git=run_git,
        **kw,
    )


def _spy_refactor(monkeypatch: Any) -> dict[str, list[Any]]:
    calls: dict[str, list[Any]] = {"extract": [], "format": []}

    def extract(paths: Sequence[Path]) -> list[Any]:
        calls["extract"].append(list(paths))
        return [prbody.RefactorHandoff(p.name[len("refactor-") : -3], None, ()) for p in paths]

    def fmt(records: Sequence[Any], results: Any) -> str:
        calls["format"].append((list(records), results))
        return "X"

    monkeypatch.setattr(prbody, "extract_refactor_handoffs", extract)
    monkeypatch.setattr(prbody, "format_refactor_section", fmt)
    return calls


def _rec(name: Any) -> dict[str, Any]:
    return {"set": name, "files": [], "evidence": [], "fallback": False}


async def test_build_body_refactor_none_or_empty(tmp_path: Path, monkeypatch: Any) -> None:
    base = await _build_refactor(tmp_path)
    calls = _spy_refactor(monkeypatch)
    assert "## Refactor" not in base
    assert await _build_refactor(tmp_path, refactor_records=[], refactor_handoff_dir=tmp_path) == base
    assert await _build_refactor(tmp_path, refactor_records=["s", None, {"x": 1}, {"set": 3}]) == base
    assert calls == {"extract": [], "format": []}


async def test_build_body_refactor_paths_and_formatter(tmp_path: Path, monkeypatch: Any) -> None:
    calls = _spy_refactor(monkeypatch)
    hd = tmp_path / "h"
    hd.mkdir()
    (hd / "refactor-a.md").write_text("x")
    recs = [_rec("a"), _rec("b")]
    body = await _build_refactor(tmp_path, refactor_records=recs, refactor_handoff_dir=hd)
    assert calls["extract"] == [[hd / "refactor-a.md"]]
    ((got_recs, got_results),) = calls["format"]
    assert got_recs == recs
    assert set(got_results) == {"a"}
    assert body.index("## Deviations") < body.index("## Refactor\n\nX")


async def test_build_body_refactor_defensive_records(tmp_path: Path, monkeypatch: Any) -> None:
    calls = _spy_refactor(monkeypatch)
    good = _rec("g")
    await _build_refactor(tmp_path, refactor_records=["s", None, {"files": []}, {"set": 3}, good])
    assert calls["format"][0][0] == [good]


async def test_build_body_refactor_unsafe_set_names(tmp_path: Path, monkeypatch: Any) -> None:
    calls = _spy_refactor(monkeypatch)
    hd = tmp_path / "h"
    hd.mkdir()
    # Real files for every candidate path the guard must reject, plus a positive control.
    for n in ("..", ".", "", "a\\b"):
        (hd / f"refactor-{n}.md").write_text("x")
    (hd / "refactor-..").mkdir()
    (hd / "refactor-..").joinpath("x.md").write_text("x")  # candidate for "../x"
    (hd / "refactor-a").mkdir()
    (hd / "refactor-a" / "b.md").write_text("x")  # candidate for "a/b"
    (hd / "refactor-ok.md").write_text("x")
    names = ["../x", "a/b", "a\\b", "..", ".", "", "a\0b", "ok"]
    recs = [_rec(n) for n in names]
    await _build_refactor(tmp_path, refactor_records=recs, refactor_handoff_dir=hd)
    assert calls["extract"] == [[hd / "refactor-ok.md"]]
    assert calls["format"][0][0] == recs


async def test_build_body_refactor_no_dir_and_directory(tmp_path: Path, monkeypatch: Any) -> None:
    calls = _spy_refactor(monkeypatch)
    recs = [_rec("a")]
    await _build_refactor(tmp_path, refactor_records=recs)
    hd = tmp_path / "h"
    (hd / "refactor-a.md").mkdir(parents=True)
    await _build_refactor(tmp_path, refactor_records=recs, refactor_handoff_dir=hd)
    assert calls["extract"] == [[], []]
    assert [c[0] for c in calls["format"]] == [recs, recs]


async def test_build_body_refactor_integration_fallback(tmp_path: Path) -> None:
    hd = tmp_path / "h"
    hd.mkdir()
    (hd / "refactor-generic.md").write_text("- Deviations from the plan: None\n")
    rec = {"set": "generic", "files": ["a.py"], "evidence": ["no manifest found"], "fallback": True}
    body = await _build_refactor(tmp_path, refactor_records=[rec], refactor_handoff_dir=hd)
    assert "## Refactor" in body and "### generic" in body
    assert "- Fallback: yes" in body and "no manifest found" in body


async def test_build_body_refactor_is_keyword_only(tmp_path: Path) -> None:
    async def run_git(_args: object) -> str | None:
        return None

    build: Any = prbody.build_body
    with pytest.raises(TypeError):
        await build("w", tmp_path, tmp_path, tmp_path, "main", tmp_path, run_git, [], None)


async def test_build_body_reads_handoffs_from_plan_dir(tmp_path: Path) -> None:
    (tmp_path / "phases").mkdir()
    (tmp_path / "b.md").write_text("x")
    plan = tmp_path / "plan"
    (plan / "handoffs").mkdir(parents=True)
    (plan / "requirements.md").write_text("## 1. Goal\n\nShip it.\n")
    (plan / "init_manifest.json").write_text(json.dumps({"brief": str(tmp_path / "b.md")}))
    (plan / "handoffs" / "01-alpha-leaf.md").write_text("- Deviations from the plan: Used A instead of B.\n")
    assert "Used A instead of B." in await _build(tmp_path, plan)


async def test_build_body_deviation_notes(tmp_path: Path) -> None:
    (tmp_path / "phases").mkdir()
    (tmp_path / "b.md").write_text("x")
    plan = tmp_path / "plan"
    plan.mkdir()
    (plan / "requirements.md").write_text("## 1. Goal\n\nShip it.\n")
    (plan / "init_manifest.json").write_text(json.dumps({"brief": str(tmp_path / "b.md")}))
    (plan / "handoffs").mkdir()
    body = await _build(tmp_path, plan)
    assert "Note: no handoffs found for any of the 2 leaves; deviations could not be checked." in body
    assert "no handoff found for" not in body
    (plan / "handoffs" / "01-alpha-leaf.md").write_text(_handoff("None."))
    body = await _build(tmp_path, plan)
    assert "Note: no handoff found for 02-beta-leaf." in body
    assert "for any of" not in body


# ---------------------------------------------------------------- title


def _owned_plan(tmp_path: Path, requirements: str | None, brief_text: str = "") -> tuple[Path, Path]:
    brief = tmp_path / "brief.md"
    brief.write_text(brief_text)
    plan = tmp_path / "plan"
    plan.mkdir()
    (plan / "init_manifest.json").write_text(json.dumps({"brief": str(brief)}))
    if requirements is not None:
        (plan / "requirements.md").write_text(requirements)
    return brief, plan


def test_title_requirements_h1_wins_over_brief(tmp_path: Path) -> None:
    brief, plan = _owned_plan(tmp_path, "# Requirements: from reqs (#1)\n", "# Brief: from brief (#2)\n")
    assert derive_title(brief, plan, tmp_path) == "from reqs (#1)"


def test_title_brief_when_plan_not_owned(tmp_path: Path) -> None:
    brief, plan = _owned_plan(tmp_path, "# Requirements: from reqs\n", "# Brief: from brief (#2)\n")
    (plan / "init_manifest.json").write_text(json.dumps({"brief": str(tmp_path / "other.md")}))
    assert derive_title(brief, plan, tmp_path) == "from brief (#2)"
    assert derive_title(brief, None, tmp_path) == "from brief (#2)"


def test_title_brief_when_requirements_missing_or_headless(tmp_path: Path) -> None:
    brief, plan = _owned_plan(tmp_path, None, "# Brief: from brief\n")
    assert derive_title(brief, plan, tmp_path) == "from brief"
    (plan / "requirements.md").write_text("no heading\n## Sub\n")
    assert derive_title(brief, plan, tmp_path) == "from brief"
    (plan / "requirements.md").write_text("# Requirements:   \n")
    assert derive_title(brief, plan, tmp_path) == "from brief"


def test_title_none_without_h1_or_with_empty_h1(tmp_path: Path) -> None:
    brief, plan = _owned_plan(tmp_path, "## only sub\n", "#\n# Brief:\n## x\n")
    assert derive_title(brief, plan, tmp_path) is None
    assert derive_title(tmp_path / "missing.md", None, tmp_path) is None


def test_title_prefix_stripping(tmp_path: Path) -> None:
    for heading, expected in [
        ("# Requirements: auto-approve CI check (dotharness #118)", "auto-approve CI check (dotharness #118)"),
        ("# Brief: Sisyphus is done (#124)", "Sisyphus is done (#124)"),
        ("# requirements:\tlower case", "lower case"),
        ("# BRIEF:x", "x"),
        ("# Plain heading", "Plain heading"),
        ("# Requirements: Brief: twice", "Brief: twice"),
    ]:
        brief = tmp_path / "b.md"
        brief.write_text(heading + "\n")
        assert derive_title(brief, None, tmp_path) == expected


def test_title_h1_outside_fences_only_first_counts(tmp_path: Path) -> None:
    brief = tmp_path / "b.md"
    brief.write_text("## sub\n```\n# in fence\n```\n~~~\n# tilde fence\n~~~\n# Real one\n# Second\n")
    assert derive_title(brief, None, tmp_path) == "Real one"


def test_title_mentions_neutralised_issue_refs_untouched(tmp_path: Path) -> None:
    brief = tmp_path / "b.md"
    brief.write_text("# Brief: ping @alice about #12 and a@b\n")
    title = derive_title(brief, None, tmp_path)
    assert title == "ping @​alice about #12 and a@​b"


def test_title_single_line() -> None:
    assert clean_title("a\r\nb\t\tc \n d", Path("/ws"), None, Path("/nohome")) == "a b c d"


def test_title_cap_with_ellipsis() -> None:
    ws = Path("/ws")
    for n, expected_len in [(255, 255), (256, 256), (257, 256), (1000, 256)]:
        out = clean_title("x" * n, ws, None, Path("/nohome"))
        assert len(out) == expected_len
    assert clean_title("x" * 256, ws, None, Path("/nohome")) == "x" * 256
    long = clean_title("x" * 257, ws, None, Path("/nohome"))
    assert long == "x" * 253 + "..."
    assert MAX_TITLE_CHARS == 256


def test_title_paths_redacted(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    plan = ws / "plan"
    brief = tmp_path / "b.md"
    brief.write_text(f"# Brief: fix {plan} and {ws} in\n")
    assert derive_title(brief, None, ws, tmp_path / "nohome") == "fix <workspace>/plan and <workspace> in"
    assert derive_title(brief, plan, ws, tmp_path / "nohome") == "fix <plan-dir> and <workspace> in"


def test_fallback_title_and_cap() -> None:
    assert fallback_title("item 7") == "Sisyphus: item 7"
    out = fallback_title("y" * 400)
    assert len(out) == 256
    assert out.startswith("Sisyphus: yyy")
    assert out.endswith("...")


def test_work_item_header_is_closing_reference() -> None:
    assert work_item_header("o/r#109") == "Closes o/r#109"


def _rh(tmp_path, name, text):
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return p


def test_refactor_handoffs_deviation_bullet(tmp_path):
    p = _rh(tmp_path, "refactor-fastapi.md", "- Deviations from the plan: split the router\n")
    [r] = prbody.extract_refactor_handoffs([p])
    assert r == prbody.RefactorHandoff("fastapi", "- fastapi: split the router", ())


def test_refactor_handoffs_no_deviations_bullet(tmp_path):
    p = _rh(tmp_path, "refactor-a.md", "- Edits to existing files: a.py: r\n")
    [r] = prbody.extract_refactor_handoffs([p])
    assert r.deviation is None
    assert r.notes == ("Note: no deviations bullet found in handoff refactor-a.md.",)


def test_refactor_handoffs_unreadable(tmp_path):
    note = ("Note: cannot read handoff refactor-x.md.",)
    [r] = prbody.extract_refactor_handoffs([tmp_path / "refactor-x.md"])
    assert (r.deviation, r.notes) == (None, note)
    p = tmp_path / "refactor-x.md"
    p.write_bytes(b"\xff\xfe\x00bad")
    [r] = prbody.extract_refactor_handoffs([p])
    assert (r.deviation, r.notes) == (None, note)


def test_refactor_handoffs_set_name(tmp_path):
    names = ["refactor-react.md", "refactor-refactor-x.md", "notes.md", "refactor-x", "refactor-x.MD"]
    sub = tmp_path / "refactor-dir"
    sub.mkdir()
    got = [r.set for r in prbody.extract_refactor_handoffs([sub / n for n in names])]
    assert got == ["react", "refactor-x", "notes", "x", "x.MD"]


def test_refactor_handoffs_order(tmp_path):
    paths = [_rh(tmp_path, f"refactor-{n}.md", "") for n in "cab"]
    assert [r.set for r in prbody.extract_refactor_handoffs(paths)] == ["c", "a", "b"]


def test_refactor_handoffs_empty():
    assert prbody.extract_refactor_handoffs([]) == []


def test_refactor_handoffs_deviation_none(tmp_path):
    p = _rh(tmp_path, "refactor-a.md", "- Deviations from the plan: None\n- Edits to existing files: a.py: r\n")
    [r] = prbody.extract_refactor_handoffs([p])
    assert r.deviation is None
    assert r.notes == ()


def test_refactor_handoffs_is_namedtuple(tmp_path):
    p = _rh(tmp_path, "refactor-a.md", "")
    [r] = prbody.extract_refactor_handoffs([p])
    assert isinstance(r, tuple)
    assert r._fields == ("set", "deviation", "notes")
    assert isinstance(r.notes, tuple)


def _record(**over: object) -> dict[str, object]:
    base: dict[str, object] = {"set": "fastapi", "files": ["a.py"], "evidence": ["x: 1"], "fallback": False}
    base.update(over)
    return base


def test_refactor_record_lines_fallback_yes() -> None:
    ev = ["pyproject.toml: fastapi>=0.1", "app/main.py: from fastapi import FastAPI"]
    lines = _refactor_record_lines(_record(set="generic", evidence=ev, fallback=True))
    assert "- Fallback: yes" in lines
    assert all(f"  - {e}" in lines for e in ev)


def test_refactor_record_lines_fallback_no() -> None:
    lines = _refactor_record_lines(_record())
    assert "- Fallback: no" in lines
    assert "- Fallback: yes" not in lines


def test_refactor_record_lines_empty_evidence() -> None:
    lines = _refactor_record_lines(_record(evidence=[]))
    assert "- Evidence: none" in lines
    assert not any(line.startswith("  - ") for line in lines[lines.index("- Evidence: none") :])


def test_refactor_record_lines_ignores_extra_keys() -> None:
    lines = _refactor_record_lines(_record(tests=["tests/test_a.py"], head_before="abc1234"))
    assert not any("tests/test_a.py" in line or "abc1234" in line for line in lines)


def test_refactor_record_lines_keeps_order_and_inputs() -> None:
    files, ev = ["b.py", "a.py"], ["z: 1", "a: 2"]
    lines = _refactor_record_lines(_record(files=files, evidence=ev))
    assert lines[3:5] == ["  - z: 1", "  - a: 2"]
    assert not any("b.py" in line or "a.py" in line for line in lines)
    assert files == ["b.py", "a.py"]
    assert ev == ["z: 1", "a: 2"]


def test_refactor_record_lines_full_layout() -> None:
    rec = _record(files=["a.py", "b.py"], evidence=["pyproject.toml: fastapi"])
    assert _refactor_record_lines(rec) == [
        "### fastapi",
        "",
        "- Evidence:",
        "  - pyproject.toml: fastapi",
        "- Fallback: no",
    ]


def test_refactor_record_lines_deterministic() -> None:
    rec = _record()
    assert _refactor_record_lines(rec) == _refactor_record_lines(rec)


def _handoff_result(deviation: str | None = "x", notes: list[str] | None = None) -> dict:
    return {"set": "generic", "deviation": deviation, "notes": notes if notes is not None else []}


def test_refactor_handoff_lines_deviation() -> None:
    result = _handoff_result("Kept the helper in place.")
    assert _refactor_handoff_lines("generic", result) == ["- Deviations: Kept the helper in place."]


def test_refactor_handoff_lines_none_result() -> None:
    lines = _refactor_handoff_lines("fastapi", None)
    assert lines == ["Note: no handoff found for set fastapi."]
    assert not any(x.startswith("- Deviations:") for x in lines)


def test_refactor_handoff_lines_deviation_none() -> None:
    assert _refactor_handoff_lines("generic", _handoff_result(None)) == ["- Deviations: none"]


def test_refactor_handoff_lines_deviation_unparsed_note() -> None:
    note = "Note: no deviations bullet found in handoff refactor-generic.md."
    assert _refactor_handoff_lines("generic", _handoff_result(None, [note])) == [
        "- Deviations: unknown (see note)",
        note,
    ]


def test_refactor_handoff_lines_notes_order() -> None:
    lines = _refactor_handoff_lines("generic", _handoff_result(notes=["Note: a", "Note: b"]))
    assert lines == ["- Deviations: x", "Note: a", "Note: b"]


def test_refactor_handoff_lines_multiline() -> None:
    lines = _refactor_handoff_lines("generic", _handoff_result("line one\nline two"))
    assert lines[:2] == ["- Deviations: line one", "line two"]
    assert "- Deviations: line one\nline two" in "\n".join(lines)


def test_refactor_handoff_lines_empty_text_and_empty_note() -> None:
    lines = _refactor_handoff_lines("generic", _handoff_result("", [""]))
    assert lines == ["- Deviations:", ""]


def test_refactor_handoff_lines_deterministic_and_non_mutating() -> None:
    import copy

    result = _handoff_result(notes=["Note: a"])
    before = copy.deepcopy(result)
    first = _refactor_handoff_lines("generic", result)
    assert first == _refactor_handoff_lines("generic", result)
    assert result == before
    assert first is not result["notes"]


def test_refactor_handoff_lines_does_not_embed() -> None:
    lines = _refactor_handoff_lines("generic", _handoff_result("ping @someone see #12"))
    assert lines[0] == "- Deviations: ping @someone see #12"


def test_format_refactor_section_keeps_input_order() -> None:
    records = [_record(set="react"), _record(set="generic"), _record(set="fastapi")]
    results = {str(r["set"]): _handoff_result() for r in records}
    text = format_refactor_section(records, results)
    heads = [line for line in text.split("\n") if line.startswith("### ")]
    assert heads == ["### react", "### generic", "### fastapi"]


def test_format_refactor_section_empty() -> None:
    assert format_refactor_section([], {}) == ""


def test_format_refactor_section_deterministic() -> None:
    records = [_record(set="react"), _record(set="generic")]
    results = {"react": _handoff_result()}
    assert format_refactor_section(records, results) == format_refactor_section(records, results)


def test_format_refactor_section_missing_handoff() -> None:
    text = format_refactor_section([_record(set="react")], {})
    assert "Note: no handoff found for set react." in text
    assert "### react" in text
    for label in ("- Evidence:", "- Fallback:"):
        assert label in text


def test_format_refactor_section_layout() -> None:
    records = [_record(set="react"), _record(set="fastapi")]
    results = {str(r["set"]): _handoff_result() for r in records}
    text = format_refactor_section(records, results)
    assert text.count("\n\n### ") == 1
    assert "\n\n\n" not in text
    assert text.startswith("### react")
    assert not text.startswith("## Refactor")
    assert not text.endswith("\n")


def test_format_refactor_section_ignores_extra_keys() -> None:
    plain = _record(set="react")
    extra = _record(set="react", tests=["t.py"], head_before="abc")
    results = {"react": _handoff_result()}
    assert format_refactor_section([extra], results) == format_refactor_section([plain], results)


def test_format_refactor_section_does_not_mutate() -> None:
    import copy

    records = [_record(set="react"), _record(set="generic")]
    results = {"react": _handoff_result(notes=["Note: a"])}
    before = (copy.deepcopy(records), copy.deepcopy(results))
    format_refactor_section(records, results)
    assert (records, results) == before


def _compose_refactor(tmp_path: Path, **kw: Any) -> str:
    ws = tmp_path / "ws"
    kw.setdefault("disclaimer", False)
    return compose_body("o/r#109", workspace=ws, plan_dir=ws / "plan", home=tmp_path, **kw)


def test_compose_refactor_omitted_is_identical(tmp_path: Path) -> None:
    base = {"summary": "S", "phases": "P", "decisions": "D", "deviations": "V", "requirements": "R"}
    expected = _compose_refactor(tmp_path, **base)
    assert _compose_refactor(tmp_path, refactor="", **base) == expected
    assert _compose_refactor(tmp_path, refactor="  \n\t", **base) == expected
    assert "## Refactor" not in expected
    assert expected == (
        "Closes o/r#109\n\n## Summary\n\nS\n\n## Phases\n\nP\n\n## Decisions\n\nD\n\n## Deviations\n\nV"
        "\n\n" + prbody.requirements_block("R")
    )


def test_compose_refactor_renders_section(tmp_path: Path) -> None:
    body = _compose_refactor(tmp_path, refactor="Set: generic", requirements="")
    assert "\n\n## Refactor\n\nSet: generic" in body


def test_compose_refactor_order(tmp_path: Path) -> None:
    body = _compose_refactor(
        tmp_path, summary="S", phases="P", decisions="D", deviations="V", refactor="F", requirements="R"
    )
    idx = [
        body.index(m) for m in ("## Summary", "## Phases", "## Decisions", "## Deviations", "## Refactor", "<details>")
    ]
    assert idx == sorted(idx)


def test_compose_refactor_embedded(tmp_path: Path) -> None:
    text = f"{tmp_path}/ws/x @user #12 </details>"
    body = _compose_refactor(tmp_path, refactor=text, deviations=text, requirements="")
    refactor_part = body.split("## Refactor\n\n", 1)[1]
    deviations_part = body.split("## Deviations\n\n", 1)[1].split("\n\n## Refactor")[0]
    assert refactor_part == deviations_part
    assert str(tmp_path) not in body and "</details>" not in body
    assert not mentions_issue(body, 12)


def test_compose_refactor_truncated_first(tmp_path: Path) -> None:
    body = _compose_refactor(
        tmp_path,
        summary="SUMMARYSTART " + "s" * 100,
        deviations="DEV",
        refactor="r" * (MAX_BODY_CHARS * 2),
        requirements="",
    )
    assert len(body) <= MAX_BODY_CHARS
    assert body.endswith(prbody.TRUNCATED_NOTE)
    assert "SUMMARYSTART" in body and "## Deviations\n\nDEV" in body
    assert "## Refactor" in body and "r" * (MAX_BODY_CHARS * 2) not in body
    body = _compose_refactor(tmp_path, summary="SUMMARYSTART " + "s" * (MAX_BODY_CHARS * 2), refactor="REFACTORTEXT")
    assert len(body) <= MAX_BODY_CHARS and body.endswith(prbody.TRUNCATED_NOTE)
    assert "SUMMARYSTART" in body and "REFACTORTEXT" not in body


def test_compose_refactor_is_keyword_only() -> None:
    import pytest

    with pytest.raises(TypeError):
        compose_body("o/r#109", "", "", "", "", "refactor", workspace=Path("."))  # ty: ignore[too-many-positional-arguments]


# --- orchestrator call site: refactor-input.json -> build_body ---


class _NoGit:
    async def __call__(self, argv: Sequence[str], cwd: Path | None) -> Any:
        from dotharness.sisyphus.subproc import CommandResult

        return CommandResult(1, "", "no git")


def _call_site_run(tmp_path: Path) -> Any:
    from dotharness.sisyphus import orchestrator
    from tests.sisyphus.test_orchestrator import ITEM, World

    w = World(tmp_path)
    return orchestrator._Run(ITEM, w.config(), w.options(), w.agent, _NoGit(), w, w.clock, w)


def _input_path(run: Any) -> Path:
    run.handoff_dir.mkdir(parents=True, exist_ok=True)
    return run.handoff_dir / "refactor-input.json"


_GENERIC_RECORD = {
    "set": "generic",
    "files": ["a.py"],
    "tests": ["tests/test_a.py"],
    "evidence": ["marker-evidence-xyz"],
    "fallback": True,
    "head_before": "a" * 40,
}


async def test_call_site_missing_file_passes_empty(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run = _call_site_run(tmp_path)
    seen: dict[str, Any] = {}
    real = prbody.build_body

    async def spy(*args: Any, **kwargs: Any) -> str:
        seen.update(kwargs)
        return await real(*args, **kwargs)

    monkeypatch.setattr(prbody, "build_body", spy)
    body = await run.build_pr_body()
    assert seen["refactor_records"] == []
    assert seen["refactor_handoff_dir"] == run.handoff_dir
    assert body != prbody.work_item_header(run.item)
    assert run.notes == []


async def test_call_site_valid_record_passed_and_rendered(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run = _call_site_run(tmp_path)
    _input_path(run).write_text(json.dumps([_GENERIC_RECORD]), encoding="utf-8")
    seen: dict[str, Any] = {}
    real = prbody.build_body

    async def spy(*args: Any, **kwargs: Any) -> str:
        seen.update(kwargs)
        return await real(*args, **kwargs)

    monkeypatch.setattr(prbody, "build_body", spy)
    body = await run.build_pr_body()
    assert seen["refactor_records"] == [_GENERIC_RECORD]
    assert seen["refactor_handoff_dir"] == run.handoff_dir
    assert "marker-evidence-xyz" in body
    assert "Refactor" in body


@pytest.mark.parametrize(
    "content",
    [b"\xff\xfe", b"{not json", b"{}", b'"x"', b"3", b"null", b"true", b"[" * 100000, b"[]"],
)
async def test_call_site_unusable_file_leaves_body_unchanged(tmp_path: Path, content: bytes) -> None:
    run = _call_site_run(tmp_path)
    baseline = await run.build_pr_body()
    _input_path(run).write_bytes(content)
    assert await run.build_pr_body() == baseline
    assert baseline != prbody.work_item_header(run.item)
    assert run.notes == []


async def test_call_site_directory_and_permission_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run = _call_site_run(tmp_path)
    baseline = await run.build_pr_body()
    _input_path(run).mkdir()
    assert await run.build_pr_body() == baseline
    _input_path(run).rmdir()
    _input_path(run).write_text("[]", encoding="utf-8")

    real_read = Path.read_text

    def deny(self: Path, *a: Any, **k: Any) -> str:
        if self.name == "refactor-input.json":
            raise PermissionError("denied")
        return real_read(self, *a, **k)

    monkeypatch.setattr(Path, "read_text", deny)
    assert await run.build_pr_body() == baseline
    assert run.notes == []


def test_read_refactor_records_returns_list_unchanged(tmp_path: Path) -> None:
    from dotharness.sisyphus.orchestrator import _read_refactor_records

    path = tmp_path / "refactor-input.json"
    path.write_text(json.dumps([1, "x", {"a": None}, []]), encoding="utf-8")
    assert _read_refactor_records(path) == [1, "x", {"a": None}, []]
    assert _read_refactor_records(tmp_path / "missing.json") == []


def test_refactor_text_degrades_on_malformed_records() -> None:
    from dotharness.sisyphus.prbody import _refactor_text

    bad = [
        {"set": "generic"},
        {"set": "str-files", "files": "a.py", "evidence": [], "fallback": False},
    ]
    text = _refactor_text(bad, None)
    assert "Note: malformed selection record for generic." in text
    assert "Note: malformed selection record for str-files." in text
    good = {"set": "ok", "files": ["a.py"], "evidence": [], "fallback": False}
    mixed = _refactor_text([bad[0], good], None)
    assert "### ok" in mixed
    assert "malformed selection record for generic" in mixed


def test_refactor_record_lines_modified_present() -> None:
    mod = [{"path": "a.py", "ratio": 0.62}, {"path": "b/c.py", "ratio": 1.0}]
    lines = _refactor_record_lines(_record(modified=mod))
    assert lines[:5] == [
        "### fastapi",
        "",
        "- Modified files (share of file changed in this branch):",
        "- a.py: 62%",
        "- b/c.py: 100%",
    ]
    assert lines[5] == "- Evidence:"


@pytest.mark.parametrize(
    "modified",
    [
        [],
        None,
        "a.py",
        5,
        {"path": "a.py", "ratio": 0.6},
        ["a.py"],
        [{"path": "a.py"}],
        [{"ratio": 0.5}],
        [{"path": 1, "ratio": 0.5}],
        [{"path": "a.py", "ratio": "x"}],
        [{"path": "a.py", "ratio": float("nan")}],
        [{"path": "a.py", "ratio": float("inf")}],
        [{"path": "a.py", "ratio": float("-inf")}],
        [{"path": "a.py", "ratio": -0.5}],
        [{"path": "a.py", "ratio": 2.5}],
        [{"path": "a.py\n- injected", "ratio": 0.5}],
    ],
)
def test_refactor_record_lines_modified_missing_or_malformed(modified: object) -> None:
    lines = _refactor_record_lines(_record(modified=modified))
    assert not any("Modified files" in line for line in lines)
    assert lines == _refactor_record_lines(_record())


def test_refactor_record_lines_modified_skips_bad_items() -> None:
    lines = _refactor_record_lines(_record(modified=["x", {"path": "a.py", "ratio": 0.5}]))
    assert "- a.py: 50%" in lines


def test_record_well_formed_without_modified() -> None:
    assert prbody._is_well_formed_record(_record())
    assert prbody._is_well_formed_record(_record(modified="junk"))


def test_format_refactor_section_modified_before_evidence() -> None:
    text = format_refactor_section([_record(modified=[{"path": "a.py", "ratio": 0.5}])], {})
    assert text.index("- Modified files") < text.index("- Evidence:")


# ------------------------------------------------------------------ pre-work PR


def _pw_record(name: str = "generic", files: tuple[str, ...] = ("a.py",)) -> dict[str, Any]:
    return {"set": name, "files": list(files), "tests": [], "evidence": [], "fallback": True}


def test_prework_title_prefixes_the_feature_title_and_is_capped() -> None:
    assert prbody.prework_title("Add the thing") == "Prework: Add the thing"
    assert prbody.prework_title(fallback_title("ENG-1")) == "Prework: Sisyphus: ENG-1"
    assert len(prbody.prework_title("x" * 1000)) == MAX_TITLE_CHARS


def test_prework_body_states_the_purpose_first_and_has_no_closing_keyword(tmp_path: Path) -> None:
    body = prbody.compose_prework_body("ENG-1", files=["a.py"], workspace=tmp_path)
    assert body.splitlines()[0] == "Code-health preparation for ENG-1: no feature change. The feature PR follows."
    assert "Closes" not in body
    assert "## Files processed" in body
    assert "- a.py" in body


def test_prework_body_lists_commits_per_tool_and_groups(tmp_path: Path) -> None:
    handoffs = tmp_path / "handoffs"
    handoffs.mkdir()
    (handoffs / "prework-generic.md").write_text(
        "- Deviations from the plan: skipped one file\n- Edits to existing files: other.py\n"
    )
    body = prbody.compose_prework_body(
        "ENG-1",
        files=["a.py", "b.py"],
        health_commits=[("abc1234", "fix a")],
        pattern_commits=[("def5678", "apply pattern")],
        records=[_pw_record(files=("a.py", "b.py"))],
        handoff_dir=handoffs,
        workspace=tmp_path,
    )
    assert "- vibe_heal (1):\n  - abc1234 fix a" in body
    assert "- Pattern agent (1):\n  - def5678 apply pattern" in body
    assert "### generic" in body
    assert "- Files: a.py, b.py" in body
    assert "skipped one file" in body
    assert "other.py" in body


def test_prework_body_notes_a_missing_handoff(tmp_path: Path) -> None:
    body = prbody.compose_prework_body("ENG-1", records=[_pw_record()], handoff_dir=tmp_path, workspace=tmp_path)
    assert "Note: no handoff found for set generic." in body


def test_prework_body_omits_empty_sections(tmp_path: Path) -> None:
    body = prbody.compose_prework_body("ENG-1", workspace=tmp_path, disclaimer=False)
    assert body == prbody.prework_statement("ENG-1")


@pytest.mark.parametrize("limit", [150, 400, 2000])
def test_prework_body_never_exceeds_the_limit_when_the_statement_fits(tmp_path: Path, limit: int) -> None:
    files = [f"src/module{i}/file{i}.py" for i in range(200)]
    body = prbody.compose_prework_body("ENG-1", files=files, workspace=tmp_path, disclaimer=False, max_chars=limit)
    assert len(body) <= limit
    assert body.startswith(prbody.prework_statement("ENG-1"))
    if limit < 2000:
        assert body.endswith(prbody.PREWORK_TRUNCATED_NOTE)


def test_prework_body_keeps_the_statement_when_the_limit_is_tiny(tmp_path: Path) -> None:
    body = prbody.compose_prework_body("ENG-1", files=["a.py"], workspace=tmp_path, disclaimer=False, max_chars=10)
    assert body == prbody.prework_statement("ENG-1")


def test_prework_body_default_limit_is_the_feature_pr_limit(tmp_path: Path) -> None:
    files = [f"src/{'d' * 50}/file{i}.py" for i in range(5000)]
    body = prbody.compose_prework_body("ENG-1", files=files, workspace=tmp_path)
    assert len(body) <= MAX_BODY_CHARS


def test_prework_body_redacts_paths_and_neutralises_mentions(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    home = tmp_path / "home"
    handoffs = tmp_path / "handoffs"
    handoffs.mkdir()
    (handoffs / "prework-generic.md").write_text(
        f"- Deviations from the plan: see {ws}/plan and @alice, #12, </details>\n"
    )
    body = prbody.compose_prework_body(
        "ENG-1",
        files=[f"{ws}/x.py"],
        records=[_pw_record()],
        handoff_dir=handoffs,
        workspace=ws,
        plan_dir=None,
        home=home,
    )
    assert str(ws) not in body
    assert "<workspace>" in body
    assert "@alice" not in body
    assert "#12" not in body
    assert "</details>" not in body


def test_compose_body_adds_exactly_one_prework_link_line_after_the_header(tmp_path: Path) -> None:
    link = prbody.prework_link_line("https://example.test/pr/7")
    body = compose_body("ENG-1", summary="s", prework_link=link, workspace=tmp_path)
    lines = body.split("\n\n")
    assert lines[0] == "Closes ENG-1"
    assert lines[1] == "Stacked on the pre-work PR: https://example.test/pr/7"
    assert body.count("pre-work PR") == 1
    assert "pre-work" not in compose_body("ENG-1", summary="s", workspace=tmp_path)


def test_handoff_helpers_accept_the_prework_prefix(tmp_path: Path) -> None:
    path = tmp_path / "prework-java.md"
    path.write_text("- Deviations from the plan: none\n")
    (result,) = prbody.extract_refactor_handoffs([path], "prework")
    assert result.set == "java"


# ------------------------------------------------------------- disclaimer (phase 07)


def _long(tmp_path: Path, max_chars: int, disclaimer: bool) -> str:
    return _compose(tmp_path, summary="s " * 100000, requirements="", max_chars=max_chars, disclaimer=disclaimer)


def test_compose_body_ends_with_disclaimer_by_default(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    body = compose_body("o/r#109", summary="S", workspace=ws, plan_dir=ws / "plan", home=tmp_path, requirements="R")
    assert body.endswith(DISCLAIMER_SEPARATOR + DISCLAIMER)
    assert body.count(DISCLAIMER) == 1
    assert body == append_disclaimer(_compose(tmp_path, summary="S", requirements="R"))


def test_compose_body_disclaimer_off_is_unchanged(tmp_path: Path) -> None:
    body = _compose(tmp_path, summary="S", requirements="R", disclaimer=False)
    assert DISCLAIMER not in body
    assert body == _compose(tmp_path, summary="S", requirements="R")


@pytest.mark.parametrize("extra", [0, 1, 2, 60, 500])
def test_compose_body_at_the_limit_with_disclaimer_fits(tmp_path: Path, extra: int) -> None:
    limit = prbody.min_viable_chars("o/r#109") + extra
    body = _long(tmp_path, limit, True)
    assert len(body) <= limit
    assert body.endswith(DISCLAIMER)
    assert prbody.TRUNCATED_NOTE in body


def test_compose_body_truncated_ends_note_then_disclaimer(tmp_path: Path) -> None:
    body = _long(tmp_path, MAX_BODY_CHARS, True)
    assert len(body) <= MAX_BODY_CHARS
    assert body.endswith(prbody.TRUNCATED_NOTE + DISCLAIMER_SEPARATOR + DISCLAIMER)


def test_compose_body_exact_fit_without_truncation(tmp_path: Path) -> None:
    plain = _compose(tmp_path, summary="S", requirements="R")
    exact = len(plain) + DISCLAIMER_SUFFIX_LEN
    assert _compose(tmp_path, summary="S", requirements="R", max_chars=exact, disclaimer=True) == append_disclaimer(
        plain
    )
    tight = _compose(tmp_path, summary="S", requirements="R", max_chars=exact - 1, disclaimer=True)
    assert len(tight) <= exact - 1 and tight.endswith(DISCLAIMER)


def test_min_viable_chars_adds_the_reserve_only_when_enabled() -> None:
    off = prbody.min_viable_chars("o/r#109", False)
    assert off == len("Closes o/r#109") + 2 + 2 + len(prbody.TRUNCATED_NOTE)
    assert prbody.min_viable_chars("o/r#109") == off + DISCLAIMER_SUFFIX_LEN
    assert prbody.min_viable_chars("o/r#109", True) == prbody.min_viable_chars("o/r#109")


def test_compose_body_disclaimer_off_budget_unchanged(tmp_path: Path) -> None:
    limit = prbody.min_viable_chars("o/r#109", False) + 100
    body = _long(tmp_path, limit, False)
    assert len(body) == limit and body.endswith(prbody.TRUNCATED_NOTE)


def test_compose_body_tiny_limit_keeps_header_then_disclaimer(tmp_path: Path) -> None:
    body = _compose(tmp_path, summary="S", requirements="R", max_chars=1, disclaimer=True)
    assert body == append_disclaimer("Closes o/r#109")


def test_compose_body_is_idempotent_over_the_disclaimer(tmp_path: Path) -> None:
    body = _compose(tmp_path, summary="S" + DISCLAIMER_SEPARATOR + DISCLAIMER, requirements="", disclaimer=True)
    assert body.count(DISCLAIMER) == 1


def test_compose_body_title_functions_are_unchanged() -> None:
    assert DISCLAIMER not in prbody.fallback_title("o/r#109")
    assert DISCLAIMER not in prbody.prework_title("T")


async def test_build_body_forwards_the_disclaimer_flag(tmp_path: Path) -> None:
    (tmp_path / "phases").mkdir()
    (tmp_path / "b.md").write_text("x")
    plan = tmp_path / "plan"
    plan.mkdir()
    (plan / "requirements.md").write_text("## 1. Goal\n\n" + "Ship it. " * 500)
    (plan / "init_manifest.json").write_text(json.dumps({"brief": str(tmp_path / "b.md")}))
    on = await _build(tmp_path, plan, max_chars=800, disclaimer=True)
    off = await _build(tmp_path, plan, max_chars=800, disclaimer=False)
    assert len(on) <= 800 and on.endswith(DISCLAIMER)
    assert DISCLAIMER not in off


def test_prework_body_ends_with_disclaimer_by_default(tmp_path: Path) -> None:
    body = prbody.compose_prework_body("ENG-1", workspace=tmp_path)
    assert body == append_disclaimer(prbody.prework_statement("ENG-1"))
    assert prbody.compose_prework_body("ENG-1", workspace=tmp_path, disclaimer=False) == prbody.prework_statement(
        "ENG-1"
    )


@pytest.mark.parametrize("extra", [0, 1, 60, 300, 1500])
def test_prework_body_at_the_limit_with_disclaimer_fits(tmp_path: Path, extra: int) -> None:
    files = [f"src/module{i}/file{i}.py" for i in range(500)]
    statement = prbody.prework_statement("ENG-1")
    limit = len(statement) + 2 + 2 + len(prbody.PREWORK_TRUNCATED_NOTE) + DISCLAIMER_SUFFIX_LEN + extra
    body = prbody.compose_prework_body("ENG-1", files=files, workspace=tmp_path, max_chars=limit)
    assert len(body) <= limit
    assert body.endswith(prbody.PREWORK_TRUNCATED_NOTE + DISCLAIMER_SEPARATOR + DISCLAIMER)
    off = prbody.compose_prework_body("ENG-1", files=files, workspace=tmp_path, max_chars=limit, disclaimer=False)
    assert len(off) == limit and off.endswith(prbody.PREWORK_TRUNCATED_NOTE)


def test_prework_body_exact_fit_without_truncation(tmp_path: Path) -> None:
    plain = prbody.compose_prework_body("ENG-1", files=["a.py"], workspace=tmp_path, disclaimer=False)
    exact = len(plain) + DISCLAIMER_SUFFIX_LEN
    assert prbody.compose_prework_body(
        "ENG-1", files=["a.py"], workspace=tmp_path, max_chars=exact
    ) == append_disclaimer(plain)
    tight = prbody.compose_prework_body("ENG-1", files=["a.py"], workspace=tmp_path, max_chars=exact - 1)
    assert len(tight) <= exact - 1 and tight.endswith(DISCLAIMER)


def test_prework_body_tiny_limit_keeps_statement_then_disclaimer(tmp_path: Path) -> None:
    body = prbody.compose_prework_body("ENG-1", files=["a.py"], workspace=tmp_path, max_chars=10)
    assert body == append_disclaimer(prbody.prework_statement("ENG-1"))


@pytest.mark.parametrize("flag", [True, False])
async def test_bodies_composed_at_the_host_limit_are_accepted_by_create_draft(tmp_path: Path, flag: bool) -> None:
    from dataclasses import replace

    from dotharness.code_host.models import RepositoryRef
    from dotharness.code_host.testing import DECLARATION, InMemoryCodeHost

    limit = DECLARATION.limits.max_change_request_body_chars
    fake = InMemoryCodeHost(declaration=replace(DECLARATION, limits=replace(DECLARATION.limits)))
    repo = RepositoryRef("o/a")
    build = _long(tmp_path, limit, flag)
    prework = prbody.compose_prework_body(
        "ENG-1", files=[f"f{i}.py" for i in range(20000)], workspace=tmp_path, max_chars=limit, disclaimer=flag
    )
    assert len(build) <= limit and len(prework) <= limit
    for n, body in enumerate((build, prework)):
        created = await fake.code_host().change_requests.create_draft(
            repo, head=f"h{n}", base="main", title="t", body=body
        )
        assert created.body == body
        assert body.endswith(DISCLAIMER) is flag
