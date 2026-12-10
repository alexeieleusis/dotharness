from dotharness.sisyphus.build_complete_rules import MAX_UNMATCHED_HANDOFFS, missing_handoff_clause


def test_no_handoff_directory_gives_bare_clause() -> None:
    assert missing_handoff_clause(["a", "b"], None) == "no handoff for leaves: a, b"


def test_no_unmatched_files() -> None:
    assert missing_handoff_clause(["a"], []) == (
        "no handoff for leaves: a; handoff directory has no unmatched .md files"
    )


def test_unmatched_files_listed() -> None:
    assert missing_handoff_clause(["a"], ["x.md", "y.md"]) == (
        "no handoff for leaves: a; handoff files not matched to any leaf: x.md, y.md"
    )


def test_unmatched_files_truncated() -> None:
    names = [f"f{i:02d}.md" for i in range(MAX_UNMATCHED_HANDOFFS + 3)]
    clause = missing_handoff_clause(["a"], names)
    assert clause.endswith(f"{names[MAX_UNMATCHED_HANDOFFS - 1]} and 3 more")
    assert names[MAX_UNMATCHED_HANDOFFS] not in clause
