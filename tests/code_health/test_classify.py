import pytest

from dotharness.code_health.classify import Classified, classify_path, classify_paths


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("src/a.py", "source"),
        ("src/A.TSX", "source"),
        ("src/a.jsx", "source"),
        ("src/a.js", "source"),
        ("src/a.ts", "source"),
        ("README.md", None),
        ("src/a.css", None),
        ("tests/a.py", "test"),
        ("a/test/b.ts", "test"),
        ("a/__tests__/b.tsx", "test"),
        ("a/test_b.py", "test"),
        ("a/b_test.py", "test"),
        ("a/b.test.ts", "test"),
        ("a/b.spec.tsx", "test"),
        ("a/tests/x.md", None),
        ("a/test_b.ts", "source"),
        ("a/testing/b.py", "source"),
    ],
)
def test_classify_path(path, expected):
    assert classify_path(path) == expected


def test_classify_paths_sorted_deduplicated_and_drops_others():
    result = classify_paths(["b.py", "a.py", "a.py", "tests/x.py", "doc.md", "a.test.ts"])
    assert result == Classified(sources=("a.py", "b.py"), tests=("a.test.ts", "tests/x.py"))
