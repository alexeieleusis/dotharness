from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING, cast

import pytest

from dotharness.sisyphus import doctor
from dotharness.sisyphus.config import DigestConfig, ProjectConfig, SisyphusConfig
from dotharness.sisyphus.doctor import Check, CheckContext, check_config_loads, template_checks, workspace_dir_check

if TYPE_CHECKING:
    from dotharness.sisyphus.cli import Services

_NOT_ROOT = pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root ignores permissions")


def _cfg(brief: str | None = "<workspace_dir>/<item-id>.md", digest: str | None = None, ws: str | None = "/w"):
    d = DigestConfig() if digest is None else DigestConfig(path_template=digest)
    return SisyphusConfig(project=ProjectConfig(workspace_dir=ws, brief_path_template=brief), digest=d)


def test_config_loads_passes(tmp_path: Path) -> None:
    ctx = CheckContext(config=_cfg(), config_path=tmp_path / ".sisyphus.toml", services=cast("Services", None))
    c = check_config_loads(ctx)
    assert isinstance(c, Check)
    assert (c.group, c.name, c.status) == ("Config", "Config loads", "pass")


def test_registered_in_config_group() -> None:
    names = {n for g, n, _ in doctor._REGISTRY if g == "Config"}
    assert {"Config loads", "Template placeholders", "workspace_dir"} <= names


def test_all_good_and_default_digest_pass() -> None:
    brief, digest = template_checks(_cfg())
    assert (brief.status, digest.status) == ("pass", "pass")


def test_unknown_token_in_brief_template() -> None:
    brief, digest = template_checks(_cfg(brief="<workspace_dir>/<foo>.md"))
    assert brief.status == "fail"
    assert "[project].brief_path_template" in brief.detail
    assert "<foo>" in brief.detail
    assert digest.status == "pass"


def test_unknown_token_in_digest_template() -> None:
    brief, digest = template_checks(_cfg(digest="<item-id>-<date>.md"))
    assert brief.status == "pass"
    assert digest.status == "fail"
    assert "[digest].path_template" in digest.detail
    assert "<item-id>" in digest.detail


def test_two_unknown_tokens_ordered_and_deduplicated() -> None:
    brief, _ = template_checks(_cfg(brief="<b>/<a>/<b>/<item-id>"))
    assert brief.detail.count("<b>") == 1
    assert brief.detail.index("<b>") < brief.detail.index("<a>")


@pytest.mark.parametrize("ws", [None, ""])
def test_workspace_token_without_workspace_dir_names_both_keys(ws: str | None) -> None:
    brief, digest = template_checks(_cfg(ws=ws))
    for c, key in ((brief, "[project].brief_path_template"), (digest, "[digest].path_template")):
        assert c.status == "fail"
        assert "[project].workspace_dir" in c.detail
        assert key in c.detail


def test_unknown_token_and_missing_workspace_combine_in_one_detail() -> None:
    brief, _ = template_checks(_cfg(brief="<workspace_dir>/<x>", ws=None))
    assert brief.status == "fail"
    assert "<x>" in brief.detail
    assert "[project].workspace_dir" in brief.detail


@pytest.mark.parametrize("brief", [None, ""])
def test_brief_template_unset_or_empty_warns(brief: str | None) -> None:
    c, _ = template_checks(_cfg(brief=brief))
    assert c.status == "warn"
    assert "[project].brief_path_template" in c.detail


def test_no_workspace_token_without_workspace_passes() -> None:
    brief, digest = template_checks(_cfg(brief="b/<item-id>.md", digest="d-<date>.md", ws=None))
    assert (brief.status, digest.status) == ("pass", "pass")


def test_workspace_missing_dir_fails(tmp_path: Path) -> None:
    c = workspace_dir_check(str(tmp_path / "nope"))
    assert c.status == "fail"
    assert "[project].workspace_dir" in c.detail
    assert str(tmp_path / "nope") in c.detail
    assert not (tmp_path / "nope").exists()


def test_workspace_writable_dir_passes_and_unchanged(tmp_path: Path) -> None:
    before = sorted(tmp_path.rglob("*"))
    assert workspace_dir_check(str(tmp_path)).status == "pass"
    assert sorted(tmp_path.rglob("*")) == before == []


def test_workspace_tilde_expanded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    assert workspace_dir_check("~").status == "pass"


def test_workspace_is_file_fails(tmp_path: Path) -> None:
    f = tmp_path / "f"
    f.write_text("x")
    c = workspace_dir_check(str(f))
    assert c.status == "fail"
    assert "[project].workspace_dir" in c.detail
    assert f.read_text() == "x"


@_NOT_ROOT
@pytest.mark.parametrize("mode", [0o500, 0o200])
def test_workspace_unwritable_fails(tmp_path: Path, mode: int) -> None:
    d = tmp_path / "ws"
    d.mkdir()
    d.chmod(mode)
    try:
        c = workspace_dir_check(str(d))
    finally:
        d.chmod(0o700)
    assert c.status == "fail"
    assert "[project].workspace_dir" in c.detail
    assert list(d.iterdir()) == []


@pytest.mark.parametrize("ws", [None, ""])
def test_workspace_unset_passes_not_set(ws: str | None) -> None:
    # D-A1c-3 default: brief-literal PASS "not set" (deviation from code: intake always needs workspace_dir).
    c = workspace_dir_check(ws)
    assert c.status == "pass"
    assert "not set" in c.detail


def test_every_fail_names_a_fix() -> None:
    for c in [*template_checks(_cfg(brief="<z>", ws=None)), workspace_dir_check("/definitely/not/here")]:
        if c.status == "fail":
            assert c.fix
