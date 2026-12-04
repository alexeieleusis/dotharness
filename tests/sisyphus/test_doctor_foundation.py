from __future__ import annotations

import random

import pytest

from dotharness.sisyphus import doctor
from dotharness.sisyphus.doctor import Check, exit_code, format_line, format_report, run_checks, sort_checks


def _c(group: str = "Config", name: str = "a", status: doctor.Status = "pass", fix: str = "") -> Check:
    return Check(group, name, status, "d", fix)


def test_fail_requires_fix() -> None:
    with pytest.raises(ValueError, match="Config/a"):
        Check("Config", "a", "fail", "d")
    assert Check("Config", "a", "fail", "d", "edit x").fix == "edit x"
    assert Check("Config", "a", "warn", "d").fix == ""


def test_run_checks_pass_fail_warn_and_list() -> None:
    fns = [
        ("Config", "p", lambda: _c(name="p")),
        ("Config", "f", lambda: _c(name="f", status="fail", fix="fix it")),
        ("Config", "w", lambda: _c(name="w", status="warn")),
        ("Config", "l", lambda: [_c(name="l1"), _c(name="l2")]),
    ]
    assert [c.name for c in run_checks(fns)] == ["p", "f", "w", "l1", "l2"]


def test_raising_check_yields_fail_without_message_and_others_run() -> None:
    def boom() -> Check:
        raise RuntimeError("secret-token-123")

    result = run_checks([("Tools and environment", "boom", boom), ("Config", "ok", lambda: _c(name="ok"))])
    assert [c.name for c in result] == ["boom", "ok"]
    bad = result[0]
    assert (bad.group, bad.status) == ("Tools and environment", "fail")
    assert "RuntimeError" in bad.detail
    assert "secret-token-123" not in bad.detail + bad.fix
    assert "boom" in bad.fix


def test_base_exception_propagates() -> None:
    def stop() -> Check:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        run_checks([("Config", "s", stop)])


def test_register_decorator_returns_fn_and_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor, "_REGISTRY", [])

    @doctor.register("Config", "reg")
    def fn() -> Check:
        return _c(name="reg")

    assert fn.__name__ == "fn"
    assert [c.name for c in run_checks()] == ["reg"]


def test_sort_order_and_unknown_groups_last() -> None:
    checks = [
        _c("Zeta", "a"),
        _c("Tools and environment", "a"),
        _c("Alpha", "z"),
        _c("Config", "b"),
        _c("Config", "a"),
        _c("Repo files", "a"),
        _c("Git and code host", "a"),
    ]
    expected = [
        ("Config", "a"),
        ("Config", "b"),
        ("Repo files", "a"),
        ("Git and code host", "a"),
        ("Tools and environment", "a"),
        ("Alpha", "z"),
        ("Zeta", "a"),
    ]
    for seed in range(5):
        shuffled = checks[:]
        random.Random(seed).shuffle(shuffled)  # noqa: S311
        assert [(c.group, c.name) for c in sort_checks(shuffled)] == expected
        assert format_report(shuffled) == format_report(checks)


def test_format_line() -> None:
    assert format_line(_c()) == "PASS Config/a: d"
    assert format_line(_c(fix="ignored")) == "PASS Config/a: d"
    assert format_line(_c(status="fail", fix="do x")) == "FAIL Config/a: d\n  fix: do x"
    assert format_line(_c(status="warn", fix="do y")) == "WARN Config/a: d\n  fix: do y"
    assert format_line(_c(status="warn")) == "WARN Config/a: d"


def test_format_report_summary() -> None:
    checks = [_c(name="a"), _c(name="b", status="warn"), _c(name="c", status="fail", fix="f"), _c(name="d")]
    assert format_report(checks).splitlines()[-1] == "2 passed, 1 failed, 1 warnings"
    assert format_report([]) == "0 passed, 0 failed, 0 warnings"


def test_exit_code_matrix() -> None:
    assert exit_code([]) == 0
    assert exit_code([_c()]) == 0
    assert exit_code([_c(), _c(status="warn")]) == 0
    assert exit_code([_c(status="warn"), _c(status="fail", fix="f")]) == 1
