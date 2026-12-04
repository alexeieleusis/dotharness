from dotharness.pr_review.runners.review_sections import build_summary_prompt


def test_minimal_summary_prompt():
    out = build_summary_prompt("INSTR", None, "https://h/pr/7", 7, "repo", ["a.py", "b.py"], None, None)
    assert out == "INSTR\n\nPR URL: https://h/pr/7\nPR number: 7\nRepo: repo\nFiles reviewed:\na.py\nb.py"


def test_summary_prompt_with_optional_sections():
    out = build_summary_prompt("INSTR", "KNOW", "https://h/pr/7", 7, "repo", ["a.py"], "DESC", "LINT")
    assert out.startswith("INSTR\n\n## Additional Review Guide\nKNOW\n\nPR URL:")
    assert out.endswith("a.py\n\nDESC\n\n## Static Analysis\nLINT")
