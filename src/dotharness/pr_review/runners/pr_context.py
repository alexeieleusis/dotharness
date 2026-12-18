from dataclasses import dataclass, field

from dotharness.code_host import ChangeRequest, CodeHost, RepositoryRef


@dataclass
class PrContext:
    """Per-PR context built once by `_gather_pr_context` and passed, uncopied, to every review pass.

    `diff_cache` is the only field mutated after creation; sharing the same instance across passes
    means a PR run by several passes in one cycle runs `git diff` once per file."""

    host: CodeHost
    repo: RepositoryRef
    change_request: ChangeRequest | None
    vibe_heal_context: str
    pr_description: str
    base_branch: str
    commit_sha: str
    files: list[str]
    diff_cache: dict[str, str] = field(default_factory=dict)
