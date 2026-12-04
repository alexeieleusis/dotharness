from types import SimpleNamespace

from dotharness.pr_review.runners.review_requested import _build_summary_prompt


def _pr():
    return SimpleNamespace(url="https://h/pr/7", number=7)


def test_minimal_summary_prompt():
    out = _build_summary_prompt("INSTR", None, _pr(), "repo", ["a.py", "b.py"], None, None)
    assert out == "INSTR\n\nPR URL: https://h/pr/7\nPR number: 7\nRepo: repo\nFiles reviewed:\na.py\nb.py"


def test_summary_prompt_with_optional_sections():
    out = _build_summary_prompt("INSTR", "KNOW", _pr(), "repo", ["a.py"], "DESC", "LINT")
    assert out.startswith("INSTR\n\n## Additional Review Guide\nKNOW\n\nPR URL:")
    assert out.endswith("a.py\n\nDESC\n\n## Static Analysis\nLINT")
