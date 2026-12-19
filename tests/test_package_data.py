"""Knowledge and skills ship as package data and stay reachable from the repo root."""

import hashlib
from importlib import resources
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
PACKAGE_DIR = REPO_ROOT / "src" / "dotharness"

# SHA-256 of each tracked file under the old root knowledge/ at commit cb0efc1 (pre-move), except files edited since:
# the I-5 prompt rewording (spec_prism_flow naming), the lifecycle cheat sheet added for sisyphus, and the
# generic/fastapi pattern sets added after the port (4817481) and later reworded by the plain-English editing
# pass (b829cdc), and pr-review/address-comment.md (once-per-PR end push wording, issue #226), and the review-file/design/traceability and review-summary/focused-review/address-comment
# disclaimer instruction (#312), and the plain-English compliance pass that reworded the prompt templates
# and pattern sets per src/dotharness/skills/asd-ste100/SKILL.md.
KNOWLEDGE_SHA256 = {
    "patterns/fastapi/FASTAPI_ORGANIZATION_CONVENTION.md": "ed7a79f08bc512ebb467d95f3672560c908bad465a19deeb442c9c36bede3178",
    "patterns/fastapi/QUICK_REF_PATTERNS.md": "ef6c10a068f4bc177900a88990c23d4355e73a8e3284a9257d7a38e1785ab2ea",
    "patterns/fastapi/QUICK_START_MIGRATION.md": "167678154bc28e0e88e2e79dc0d907fdc5c2700aed2ab601d6367f9023ae4577",
    "patterns/fastapi/QUICK_START_NEW_ENDPOINT.md": "c31290129c99ed1e1230826aa1c7733bc37713eddd6c92c0ab4f53fafa2b5e8a",
    "patterns/fastapi/README.md": "26d210451b47e591399d90e7196a41140c2cab0c39c2415a5ef907ddeeefd755",
    "patterns/generic/ADAPTING_TO_A_CODEBASE.md": "c9f5bdae847a6181c84f4ee2723429ef7ee36451b83eec06bc29b15b53a60057",
    "patterns/generic/CODE_ORGANIZATION_CONVENTION.md": "d7d37af35d9774599966a9d804e6afcf4f18123eb55fdca90374345a50be3e8c",
    "patterns/generic/QUICK_REF_PATTERNS.md": "f1be9c615a1bb2ebdc58e8e40d4c3aa39f29b289ae8b9ae740353e1aef5105cd",
    "patterns/generic/QUICK_START_MIGRATION.md": "7d515f314684356b82fc4c858bb225d003234e10d982e64b0295e46a6e9cda6d",
    "patterns/generic/QUICK_START_NEW_FEATURE.md": "51b8b084ff527e11fd0393bfd0264590c4ffb96555962432bb7ed29ee1f39dbb",
    "patterns/generic/README.md": "facd7bbfb37ef8adb1eb5f2d2be53a6cab1b36e31903e77db26bff410350b2de",
    "patterns/react/COMPONENT_ORGANIZATION_CONVENTION.md": "6c90ef86218d941116272e0dc4bba742a7da4c65d8434760464d0d30c619700d",
    "patterns/react/QUICK_REF_PATTERNS.md": "cb14b44bcef7f85b7382ee873ee8e1848e07eca835d2028964048e65a26008c6",
    "patterns/react/QUICK_START_MIGRATION.md": "709ab642f9f26e58680209c35a1ea5b5fa0422ac2e56c375daeaf6b6e870e36a",
    "patterns/react/QUICK_START_NEW_COMPONENT.md": "ad5f1ec89dd02fc5cdf3413d339b7143bf47d065ed08992d139a29786ca7ab91",
    "patterns/react/README.md": "a88220c74bf3c041b6afab49f439713976ee9e174bccd1b35845848aaf035c85",
    "pr-review/address-comment.md": "b18f840118c5f6958243b96e2300f329b8682035c309750a1c0c845daf7daf09",
    "pr-review/address-comments.md": "b3a1070f3afa169190a380e5fbcf3f01b43ff4f05e55086717291b8789e4e206",
    "pr-review/ci-fix-prompt.md": "5d84a62ead8b515db5542465dff5b85a9ddc295d75d1b48790b6d027bee49b75",
    "pr-review/focused-review.md": "74cc4462ed9fc99ab97c9f31b8fbb6b156ba28503d446bd03ebc249a54e86a38",
    "pr-review/local-address-finding.md": "7086718f3a265998a887fcf823003dca996fe8582b8d41d57545ce7a312cebe2",
    "pr-review/local-review-design.md": "96f91c8b3d919cc709e359a75e76a4769819dba47a10a073f461b74208e7eb46",
    "pr-review/local-review-file.md": "7f8ae378faa79fc5b9326bb4ac1eecbe8249d60c3c243a7be7510daa5570b3df",
    "pr-review/local-review-summary.md": "9f9537c94f08da94c618f41fa053bbb73b0912ae58b21cd82ddafbb7b31deba2",
    "pr-review/review-design.md": "fd77fd02237e9d09da9c75dcb4197cc4692ec840b9f881add0960ece49808fc0",
    "pr-review/review-file.md": "d821959966030d0c956b0dc4de7b13c2900668fd19cfba9194eed8d030b47fa1",
    "pr-review/review-prs.md": "21d52503feba7c3eadb0b158ab2291d33db791b5fc22cf7128182879552700ab",
    "pr-review/review-regret.md": "1dc074eb67feea4268ad4e40f9721b60a3acb4c2186d130eb643d77a86d0f5f1",
    "pr-review/review-summary.md": "a669eac0654de80ecd78fcc0815af0b39b0104a17bf0f9e77221f925f5205a46",
    "pr-review/review-traceability.md": "a63effd8d7249dff31b54edb4aabc25b96c5373ea09d43d44ab2b8ef5254fe76",
    "sisyphus/intake-prompt.md": "e9a0915dc6c03507b96faf47aa1eb0ce91f78a95363dc7387ca351fbc40b961c",
    "sisyphus/linear-feed-prompt.md": "ebbc00e88beabb3dbebf33cbf0ff20283d4109f785a306adb32ba799a1c8e0f0",
    "sisyphus/orchestration-prompt.md": "3640968e93515b1ee7bd064dfd57ee40b63db96873bcd14c278af2c210690201",
    "sisyphus/sizing-rules.md": "4356f33a6d2275bf20de29e1189e825b42910c72ef7de4081874dabbecc44750",
    "spec-prism-flow/build-execution-prompt.md": "7bc3dc02ea1e83e3b46c83ec992845dee2ce081cfbdb6a4911d7f34c21ce52c1",
    "spec-prism-flow/lifecycle-cheat-sheet.md": "d1f4d372212c240c458028c2fcb6b3059495b15d990e3e25af29448e9ee0c4ad",
    "spec-prism-flow/plan-generation-prompt.md": "3600b0f7008b9bae2955c75135b63dad28f088559f68b8336da240f89a8ba6f5",
    "spec-prism-flow/requirements-doc-drafting-prompt.md": "8a9e91550c4cc409bfb9712a85cd738458725a77987c1d516e60271c3b8c8a0e",
}


# Files added after the byte-identical port; covered by their own tests, so no digest is pinned.
NEW_KNOWLEDGE_FILES = {
    "sisyphus/refactor-prompt.md",
    "pr-review/review-test-layers.md",
    "pr-review/review-conventions.md",
    "pr-review/local-review-conventions.md",
    "pr-review/local-review-test-layers.md",
    "pr-review/ci-fix-rebase-prompt.md",
    "pr-review/review-quint-triage.md",
    "pr-review/review-quint-spec.md",
    "pr-review/review-quint-integrate.md",
    "pr-review/review-quint-report.md",
}


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_manifest_has_38_files() -> None:
    assert len(KNOWLEDGE_SHA256) == 38


@pytest.mark.parametrize(("rel", "digest"), sorted(KNOWLEDGE_SHA256.items()))
def test_knowledge_file_is_byte_identical(rel: str, digest: str) -> None:
    assert _sha256(PACKAGE_DIR / "knowledge" / rel) == digest


def test_knowledge_has_no_extra_files() -> None:
    root = PACKAGE_DIR / "knowledge"
    found = {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}
    assert found == set(KNOWLEDGE_SHA256) | NEW_KNOWLEDGE_FILES


def test_root_skills_symlink_resolves_to_skill() -> None:
    link = REPO_ROOT / "skills" / "asd-ste100"
    assert link.is_symlink()
    assert (link / "SKILL.md").resolve() == (PACKAGE_DIR / "skills" / "asd-ste100" / "SKILL.md").resolve()
    assert (link / "SKILL.md").is_file()


def test_importlib_resources_resolves_knowledge_and_skills() -> None:
    pkg = resources.files("dotharness")
    assert (pkg / "knowledge").is_dir()
    assert (pkg / "skills").is_dir()
    assert (pkg / "knowledge" / "sisyphus" / "orchestration-prompt.md").is_file()
    assert (pkg / "skills" / "asd-ste100" / "SKILL.md").is_file()


def test_pr_comments_script_is_package_data_and_matches_runner_path():
    from dotharness.pr_review.runners.common import PR_COMMENTS_SCRIPT_PATH

    packaged = PACKAGE_DIR / "code_host" / "scripts" / "pr-comments.py"
    assert packaged.is_file()
    assert PR_COMMENTS_SCRIPT_PATH.resolve() == packaged.resolve()


def test_pr_comments_script_path_is_provided_by_the_reference_host():
    from dotharness.code_host.reference import PR_COMMENTS_SCRIPT
    from dotharness.pr_review.runners.common import PR_COMMENTS_SCRIPT_PATH

    assert PR_COMMENTS_SCRIPT_PATH == PR_COMMENTS_SCRIPT
    assert not (PACKAGE_DIR.parent.parent / "docs" / "pr_review" / "scripts" / "pr-comments.py").exists()


async def test_reference_host_provides_the_comments_script():
    from dotharness.code_host import HostSelection, create_code_host
    from dotharness.code_host.reference import PR_COMMENTS_SCRIPT

    host = create_code_host(HostSelection(setting="host", name="reference", options={}, token_cmd="echo t"))  # noqa: S106
    assert await host.discussion.comments_script() == PR_COMMENTS_SCRIPT
    assert PR_COMMENTS_SCRIPT.parent == PACKAGE_DIR / "code_host" / "scripts"
    assert PR_COMMENTS_SCRIPT.is_file()


def _knowledge_text(rel: str) -> str:
    return (resources.files("dotharness") / "knowledge" / "pr-review" / rel).read_text(encoding="utf-8")


def test_quint_report_template_is_packaged_and_declares_both_post_variables() -> None:
    text = _knowledge_text("review-quint-report.md")
    assert text.startswith("<!-- host-variables: host-post-inline-comment-cmd, host-post-comment-cmd -->\n\n")


def test_quint_report_preamble_matches_the_body_variables() -> None:
    import re

    from dotharness.code_host.prompts import render_prompt
    from dotharness.code_host.reference import PROMPT_VARIABLES

    text = _knowledge_text("review-quint-report.md")
    body = text.split("\n\n", 1)[1]
    assert set(re.findall(r"<(host-[a-z-]+)>", body)) == {"host-post-inline-comment-cmd", "host-post-comment-cmd"}
    rendered = render_prompt(text, PROMPT_VARIABLES)  # raises PromptVariableError on a mismatch
    assert "<host-" not in rendered
    assert "<!-- host-variables" not in rendered


def test_quint_report_template_instructs_inline_comments_with_the_marker() -> None:
    text = _knowledge_text("review-quint-report.md")
    assert "Validated origin (path, line)" in text
    assert "<PATH>" in text
    assert "<N>" in text
    assert "QUINT_INLINE_EOF" in text
    assert "QUINT_REPORT_EOF" in text
    assert text.count("<!-- dotharness-review-quint -->") >= 3


def test_quint_spec_template_documents_source_forms_and_keeps_them_optional() -> None:
    text = _knowledge_text("review-quint-spec.md")
    section = text.split("## Source annotations", 1)[1].split("\n## ", 1)[0]
    assert "<path>:<symbol>" in section
    assert "<path>:<line>" in section
    assert "<path>:<start>-<end>" in section
    assert "This is optional. Do it as best you can." in section
    assert "NOT FROM CODE" in section
    assert "mandatory" not in section.lower()
    assert "required" not in section.lower()
