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
    "patterns/fastapi/FASTAPI_ORGANIZATION_CONVENTION.md": "a5f70c9fd4f5125a17e83ecc718b8cf1f632ba0561c3e2c049637e206e37b056",
    "patterns/fastapi/QUICK_REF_PATTERNS.md": "494a6c66698e9b62bcb532929e1467423fc252423ba9762f44b086b6094e1ba4",
    "patterns/fastapi/QUICK_START_MIGRATION.md": "cdde896b23d818aaaff5e478bbe5e0e8b3e768233c1716bfbb27ecf7c29720da",
    "patterns/fastapi/QUICK_START_NEW_ENDPOINT.md": "8aa6ad26bfd3dffc59404a45334f4fa203b9d7c5a8fe29e64aa719f5c2d0c3e1",
    "patterns/fastapi/README.md": "26d210451b47e591399d90e7196a41140c2cab0c39c2415a5ef907ddeeefd755",
    "patterns/generic/ADAPTING_TO_A_CODEBASE.md": "e1693c55463f3a2be2c0edf0fc8d33540622e16c5da6bb1a4899b843c7b458be",
    "patterns/generic/CODE_ORGANIZATION_CONVENTION.md": "0e5bf39553c5cede0973df1e6040fc3b0c167e53fe407d93795ac6ead5813c60",
    "patterns/generic/QUICK_REF_PATTERNS.md": "ab34a71f47d4a7be9b4acfa5a2ab59081443ac7b7207b3ef3e55d7adff662bc3",
    "patterns/generic/QUICK_START_MIGRATION.md": "86d5e70f22ab1422d5838c881f69e605d120f798d1fd903f4994f12e00b3bac9",
    "patterns/generic/QUICK_START_NEW_FEATURE.md": "c06e70569e1210cf5c3b75c9bb889e942ffaed57591ebc159547cfd2c40e8534",
    "patterns/generic/README.md": "6692d3e81d1cc0a25a97215d81e8a2d6dae21c7e602f53d4bd9a2dc2979d66a5",
    "patterns/react/COMPONENT_ORGANIZATION_CONVENTION.md": "fd5ac1bc5da09b7d202f280b56c4cb6d866b2b5aeeff638943512ff836617a9e",
    "patterns/react/QUICK_REF_PATTERNS.md": "a862de1be5bf6a93d75a9b08f8f077ad9d00a197185d361877ca1dc5f3376fb4",
    "patterns/react/QUICK_START_MIGRATION.md": "224268e0946dfae44cdfa8ad77fd7d2ede0b050b2a4871f770e7442632a7df57",
    "patterns/react/QUICK_START_NEW_COMPONENT.md": "f9c235561fd6e3b2ce009f108f71a429dd579427e05b84f816728a3f295e2911",
    "patterns/react/README.md": "b19283ab885bb7fe651e61ffcf61a7aeb5a91b2743a2768f0c083a437af917c6",
    "pr-review/address-comment.md": "a3ed6434a208e8a7d4c19acdd6cacde2af46fa63f967de970384b2ef8eaf8f91",
    "pr-review/address-comments.md": "b3a1070f3afa169190a380e5fbcf3f01b43ff4f05e55086717291b8789e4e206",
    "pr-review/ci-fix-prompt.md": "62f84678b671cf36f618c39f9af37c21caf797d626254c0da64004af74cd18a5",
    "pr-review/focused-review.md": "500535797e9c6702e718a4adbcc3c7137d1b3568ecfed5f7b553e33ec145da1a",
    "pr-review/local-address-finding.md": "d3b684c3bd18c68c6dec97d92e19dd986593cf017972209eb8da652947933cf1",
    "pr-review/local-review-design.md": "de06c87523e8f2d285d9e30e8a5afa0ece13e03345a47fc74d13c237cb583a72",
    "pr-review/local-review-file.md": "e0e14b3e09323a5d78d966c81d151f80ea7efc38bf3bbfbfa896ae7b08c858b6",
    "pr-review/local-review-summary.md": "b28b171196f751b5fb64cc80aae8e88a8580dbb721abba5abd77d802f5f12fba",
    "pr-review/review-design.md": "7931bfd51f3a87fd828c96ac04bf3428d0e113d238579c383650b0987604b3e6",
    "pr-review/review-file.md": "65e83f65a58e4d00d6cf6358684f390f1f4ea210a540fd202bce819c81ef411f",
    "pr-review/review-prs.md": "de960ab924b19649f0067ec137ecfd273476a9340ea0b3c79e2feebba691ed3f",
    "pr-review/review-regret.md": "b7fb9d011e8415dfabb487f5e2df3919ade5a2d9fb54460a6321b5c49898b5e4",
    "pr-review/review-summary.md": "cb08d7baee5e9c1b0145dad6e8a639fb50bcb7aff84ce51f9809c7a6e5349741",
    "pr-review/review-traceability.md": "1fadba55f3f644ed7987142d49e6b69f1cab96c68c8acf670015aa367276af23",
    "sisyphus/intake-prompt.md": "0c3a8afdc867348357ff4679443e7de5d1567f6204f6e303a1d12c3a828552fd",
    "sisyphus/linear-feed-prompt.md": "481d2a4613e52e213f304454d4754efdb3fdcf7e1c84433475f7d21350ae44cf",
    "sisyphus/orchestration-prompt.md": "ff94aad05caffda8e6fbcf88be96636e743c67246f11681f822a5560497950d4",
    "sisyphus/sizing-rules.md": "4356f33a6d2275bf20de29e1189e825b42910c72ef7de4081874dabbecc44750",
    "spec-prism-flow/build-execution-prompt.md": "31a690124c30f50d6e635ee7fbdf1f991b2937623b0995ed904cab03f81a7c82",
    "spec-prism-flow/lifecycle-cheat-sheet.md": "1a642310d59d713b6077324e321d05d00fe27f584f19f5f83a7dfbf43382b31d",
    "spec-prism-flow/plan-generation-prompt.md": "64ab8ce30935fe10100491b275952b3d353c52402a4d45e390b5920dae15150e",
    "spec-prism-flow/requirements-doc-drafting-prompt.md": "49fea23a44a5d86f301c7de8d50d251fea4474ab70e82f19ff4546f4777ae0bb",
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
    "pr-review/review-quint-consolidate.md",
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
