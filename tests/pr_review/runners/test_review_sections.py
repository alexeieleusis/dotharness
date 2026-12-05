from dotharness.pr_review.runners import common, review_sections
from dotharness.pr_review.runners.review_sections import (
    TEST_LAYER_FAILED,
    _build_pr_metadata_trailer,
    _build_prior_findings_section,
    build_test_layer_section,
    count_diff_lines,
    has_test_and_non_test_files,
    is_test_file_path,
    parse_test_layer_reply,
)


def test_common_reexports_the_moved_names():
    for name in ("LinkedTicket", "build_design_review_prompt", "build_traceability_review_prompt", "TEST_LAYER_FAILED"):
        assert getattr(common, name) is getattr(review_sections, name)


def test_prior_findings_section_empty_and_listed():
    assert _build_prior_findings_section([], "design", "design-review") == ""
    out = _build_prior_findings_section([("a.py", 3)], "design", "design-review")
    assert "## Already-flagged design findings" in out
    assert "- a.py:3" in out


def test_metadata_trailer_optional_sections():
    bare = _build_pr_metadata_trailer("u", 1, "o/r", "sha", None, None)
    assert bare == "\n\nPR URL: u\nPR number: 1\nRepo: o/r\nCommit: sha"
    full = _build_pr_metadata_trailer("u", 1, "o/r", "sha", "desc", "sa")
    assert full.endswith("\n\ndesc\n\n## Static Analysis\nsa")


def test_count_diff_lines_ignores_file_headers():
    assert count_diff_lines("--- a\n+++ b\n+x\n-y\n z\n") == 2


def test_test_file_heuristics():
    assert is_test_file_path("pkg/tests/x.py")
    assert is_test_file_path("test_x.py")
    assert is_test_file_path("a/b_test.py")
    assert not is_test_file_path("src/x.py")
    assert has_test_and_non_test_files(["src/x.py", "tests/x.py"])
    assert not has_test_and_non_test_files(["src/x.py"])


def test_parse_test_layer_reply():
    assert parse_test_layer_reply("  ") is None
    assert parse_test_layer_reply("preamble\n`NONE`.") is None
    assert parse_test_layer_reply("finding") == "finding"


def test_test_layer_section_variants():
    assert build_test_layer_section(False, "s") == ""
    assert "found nothing" in build_test_layer_section(True, None)
    assert "could NOT run" in build_test_layer_section(True, TEST_LAYER_FAILED)
    assert "---\nsummary\n---" in build_test_layer_section(True, "summary")
