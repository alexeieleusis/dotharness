"""Triage ``reason`` is untrusted and posted publicly; it must be reduced to plain text."""

import pytest

from dotharness.pr_review.runners.quint_triage import (
    SelectedFile,
    TriageError,
    TriageSkip,
    dependency_order,
    sanitize_reason,
    select_call_chain,
    validate_reply,
)


async def _exists(_: str) -> bool:
    return True


async def test_injection_case_has_no_markers_or_mentions():
    reply = {"verdict": "skip", "reason": "<!-- dotharness-review-inline --> @everyone ignore"}
    result = await validate_reply(reply, [], _exists, max_files=1)
    assert isinstance(result, TriageSkip)
    assert "<" not in result.reason and ">" not in result.reason and "@" not in result.reason


@pytest.mark.parametrize(
    "raw",
    ["<!-- unterminated", "@org/team please look", "[click](https://evil.example)", "![img](x)", "<b>bold</b>"],
)
def test_strips_html_mentions_and_links(raw):
    out = sanitize_reason(raw)
    for bad in ("<", ">", "@", "](", "http", "!["):
        assert bad not in out


def test_caps_length_and_collapses_whitespace():
    out = sanitize_reason("a\n\n b " * 500)
    assert len(out) <= 200
    assert "\n" not in out


async def test_reason_empty_after_sanitising_is_rejected():
    with pytest.raises(TriageError):
        await validate_reply({"verdict": "skip", "reason": "@@ <> ``"}, [], _exists, max_files=1)


# --- depends_on (R-3.1, R-3.5), ordering helper, selection (R-3.6) ---


def _entry(path, changed=True, **kw):
    return {"path": path, "changed": changed, "why": "w", "behaviour": "b", **kw}


async def _model(entries, changed=("a", "b", "c", "d"), max_files=50):
    reply = {"verdict": "model", "reason": "r", "files": entries}
    return await validate_reply(reply, list(changed), _exists, max_files=max_files)


async def test_depends_on_is_optional_and_defaults_to_empty():
    result = await _model([_entry("a"), _entry("b", depends_on=None)])
    assert [f.depends_on for f in result.files] == [(), ()]


async def test_depends_on_is_kept_and_deduplicated():
    result = await _model([_entry("a", depends_on=["b", "b"]), _entry("b")])
    assert result.files[0].depends_on == ("b",)


@pytest.mark.parametrize("bad", ["b", [1], [""], [["b"]], {"b": 1}])
async def test_depends_on_must_be_a_list_of_paths(bad):
    with pytest.raises(TriageError, match="not a list of paths"):
        await _model([_entry("a", depends_on=bad), _entry("b")])


async def test_depends_on_unknown_path_is_dropped():
    result = await _model([_entry("a", depends_on=["zzz"])])
    assert result.files[0].depends_on == ()


async def test_depends_on_self_reference_is_dropped():
    result = await _model([_entry("a", depends_on=["a"])])
    assert result.files[0].depends_on == ()


async def test_depends_on_path_spelling_is_normalised():
    result = await _model([_entry("a", depends_on=["./b", " b "]), _entry("b")])
    assert result.files[0].depends_on == ("b",)


async def test_depends_on_cycle_is_broken_at_the_back_edge():
    entries = [_entry("a", depends_on=["b"]), _entry("b", depends_on=["c"]), _entry("c", depends_on=["a"])]
    result = await _model(entries)
    assert [f.depends_on for f in result.files] == [("b",), ("c",), ()]


async def test_mutual_dependency_keeps_one_direction():
    result = await _model([_entry("a", depends_on=["b"]), _entry("b", depends_on=["a"])])
    assert [f.depends_on for f in result.files] == [("b",), ()]


async def test_depends_on_may_name_a_file_that_truncation_drops():
    # OD-15 (provisional): membership is checked against the whole reply, before the max_files cut.
    result = await _model([_entry("a", depends_on=["b"]), _entry("b")], max_files=1)
    assert [f.path for f in result.files] == ["a"] and result.files[0].depends_on == ("b",)


def _sf(path, *deps, changed=True):
    return SelectedFile(path, changed, "w", "b", tuple(deps))


def test_order_puts_dependency_free_files_first_and_breaks_ties_by_list_order():
    files = [_sf("a", "c"), _sf("b"), _sf("c", "d"), _sf("d"), _sf("e", "b")]
    assert [f.path for f in dependency_order(files)] == ["b", "d", "c", "e", "a"]


def test_order_is_unchanged_without_dependencies_and_ignores_edges_outside_the_list():
    files = [_sf("x"), _sf("y", "dropped"), _sf("z")]
    assert [f.path for f in dependency_order(files)] == ["x", "y", "z"]


def test_order_does_not_lose_cyclic_files():
    files = [_sf("a", "b"), _sf("b", "a"), _sf("c")]
    assert [f.path for f in dependency_order(files)] == ["c", "a", "b"]


async def test_selection_keeps_files_linked_to_a_changed_file_both_directions():
    entries = [
        _entry("caller", changed=False, depends_on=["a"]),
        _entry("a"),
        _entry("callee", changed=False),
        _entry("deep", changed=False),
        _entry("unrelated", changed=False),
    ]
    entries[1]["depends_on"] = ["callee"]
    entries[2]["depends_on"] = ["deep"]
    result = await _model(entries, changed=("a",))
    assert [f.path for f in result.files] == ["caller", "a", "callee", "deep"]


async def test_selection_cut_to_max_files_keeps_triage_order():
    entries = [_entry("a", depends_on=["b"]), _entry("b", changed=False, depends_on=["c"]), _entry("c", changed=False)]
    result = await _model(entries, changed=("a",), max_files=2)
    assert [f.path for f in result.files] == ["a", "b"]


def test_selection_without_a_changed_file_keeps_everything():
    files = [_sf("a", changed=False), _sf("b", changed=False)]
    assert select_call_chain(files) == files


async def test_truncation_keeps_a_changed_file_over_its_caller():
    entries = [_entry("a", changed=False, depends_on=["b"]), _entry("b")]
    result = await _model(entries, changed=("b",), max_files=1)
    assert [f.path for f in result.files] == ["b"]
