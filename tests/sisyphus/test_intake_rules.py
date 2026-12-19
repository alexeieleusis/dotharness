"""Domain tests for the pure intake rules (no git, no I/O)."""

from dotharness.sisyphus.intake_rules import MAX_LISTED_PATHS, _describe_difference, parse_open_decisions

_EMPTY = (b"", {}, b"h", b"b")


def test_identical_snapshots_give_only_the_fixed_sentence() -> None:
    assert _describe_difference("/r", _EMPTY, _EMPTY) == (
        "intake changed the target repository /r: git state differs before and after"
    )


def test_added_removed_changed_head_and_branch_are_named() -> None:
    before = (b"?? gone", {"kept": "1"}, b"h1", b"b1")
    after = (b"?? new", {"kept": "2"}, b"h2", b"b2")
    msg = _describe_difference("/r", before, after)
    assert msg.endswith("; added: new; removed: gone; changed: kept; HEAD changed; branch changed")


def test_listing_is_capped_with_a_count() -> None:
    after = (b"\0".join(f"?? f{i:02d}".encode() for i in range(MAX_LISTED_PATHS + 3)), {}, b"h", b"b")
    assert _describe_difference("/r", _EMPTY, after).endswith("; and 3 more")


def test_mention_without_section_is_a_sentinel() -> None:
    assert [d.number for d in parse_open_decisions("see the open decisions elsewhere")] == [0]
