# Modules

::: dotharness.pr_review

## Command modules

Every command module reads and writes the code host through `dotharness.code_host` (`open_host` and the `CodeHost` interfaces). The package `runners/common/` holds the shared readers on top of them. No runner builds a host CLI command itself. The remaining direct `git` calls use `common.process.run_cmd`.

The `local-review` command lives in the package `dotharness.pr_review.runners.local_review`. See [`local-review`](commands/local-review.md) for how to use it. The package re-exports its public names, so imports like `from dotharness.pr_review.runners.local_review import run` keep working. Each name is defined in one submodule:

- `types`: `LocalReviewError`, `NothingToReviewError`, `RepoMutatedError` and `LocalReviewTarget`.
- `git`: `check_preconditions` and the single git helper, built on `common.run_cmd`.
- `prompts`: `build_change_context`, `build_change_description`, `build_file_prompt`, `build_summary_prompt`, `build_design_prompt`, `build_test_layers_prompt` and `build_address_prompt`.
- `findings`: `parse_findings`, `stamp_findings`, `stamp_findings_file`, `finding_id`, `FindingBlock`, `StampResult` and `AddressFinding`. Standard library only.
- `store`: the manifest, index and layout helpers: `read_manifest`, `write_manifest`, `review_dir_for`, `resolve_output_root`, `review_root_for_reset`, `reset`, `read_finding_status` and `write_finding_status`. Imports no backend, lock or orchestrator.
- `review`: the review phase: `run`, `run_local_review` and `ReviewResult`.
- `address`: the address phase (`--address`): `select_review_dir`, `collect_findings`, `address_findings` and `run_address_phase`.

The shared runner helpers live in the package `dotharness.pr_review.runners.common`. The package facade (`__init__.py`) re-exports the moved names, so imports like `from dotharness.pr_review.runners.common import run_cmd` keep working. Each name is defined in one submodule, and the list includes the private names that tests patch. "Depends on" lists imports from sibling submodules in the package only:

- `policy`: unsupported-capability policy: `Site`, `UnsupportedPolicy`, `UNSUPPORTED_CAPABILITY_POLICY`, `_CR_GET`, `_T`, `unsupported_policy`, `call_with_policy` and `call_or`. Depends on: none.
- `markers`: review markers and predicates: `FOCUSED_REVIEW_MARKER`, `INLINE_REVIEW_MARKER`, `DESIGN_REVIEW_MARKER`, `TRACEABILITY_REVIEW_MARKER`, `REGRET_REVIEW_MARKER`, `CONVENTIONS_REVIEW_MARKER`, `QUINT_REVIEW_MARKER`, `_PR_LEVEL_PASS_MARKERS` and the `is_*_comment` predicates. Depends on: none.
- `env_file`: env-file resolution: `resolve_env_file`, `env_file_args` and `env_file_error`. Depends on: none.
- `vibe_heal`: vibe_heal context: `get_vibe_heal_context`, `_read_vibe_heal_review` and `_read_sonar_project_key`. Depends on: none.
- `process`: subprocess shim: `run_cmd`, `_argv`, `log_called_process_output` and `TIMEOUT_GIT`. Depends on: none.
- `traceability`: linked-ticket resolution: `resolve_linked_tickets`, `build_early_comment_context`, `post_no_linked_ticket_comment`, `TRACEABILITY_COMMENT_WINDOW_SECONDS` and the private helpers `_window_end`, `_fetch_early_window_comments`, `_ticket_from_work_item`, `_resolve_*`, `_get_work_item_or_none`, `_refs_budget_spent` and `_MAX_BODY_ISSUE_REFS`. Depends on: `markers`.
- `comment_cache`: comment cache and thread merge: `fetch_pr_comments`, `merge_thread_state`, `find_reply_with_marker`, `find_last_reply_if_marked`, `PR_COMMENTS_SCRIPT_PATH` and `TIMEOUT_FETCH_COMMENTS`. Depends on: `markers`, `process`.
- `git_errors`: git failure model: `FatalGitError`, `IdentifiedGitFailure`, `failure_summary`, `record_git_failure` and `skipped_prs_message`. Depends on: none.
- `git_diff`: read-only git queries: `get_head_sha`, `is_ancestor`, `get_changed_files` and `get_file_diff`. Depends on: `process`.
- `git_ops`: working-tree mutation: `git_detach_and_record`, `git_fetch_and_checkout`, `git_restore`, `git_abort_rebase`, `git_clean_working_dir`, `git_is_dirty`, `git_clean_if_dirty`, `reraise_git_failure_if_clean` and the private helpers `_git_restore_impl`, `_rebase_in_progress`, `_git_clean_working_dir_impl`, `_preserve_unpushed_commits` and `_first_line`. Depends on: `git_errors`, `process`.
- `host_scaffold`: host scaffold and identity: `HostScaffold`, `host_selection`, `build_agent_base_env`, `agent_env`, `backend_env`, `open_host`, `repo_identity_check`, `local_identity_check`, `host_prompt_variables`, `host_token`, `host_current_user` and `is_change_request_open`. Depends on: none.
- `change_requests`: change-request reads: `get_change_request`, `pr_from_url`, `get_pr_base_branch`, `get_pr_head_sha`, `get_pr_description`, `author_matches` and `list_open_change_requests_matching_authors`. Depends on: `policy`.
- `reviewers`: reviewer-request preservation: `get_requested_reviewers`, `was_review_requested`, `add_reviewer` and `preserve_reviewer_request`. Depends on: `policy`.
- `pass_state`: pass-completion state. `PassSpec` is a frozen dataclass with the fields `name` and `marker`, and there are four instances: `DESIGN_PASS`, `TRACEABILITY_PASS`, `REGRET_PASS` and `CONVENTIONS_PASS`. The spec-taking generics `has_pass_comment`, `check_pass_comment_status` and `get_pass_flagged_locations` each take `(host, repo, spec, pr_number, current_user)`; `check_pass_comment_status` is tri-state: `True`, `False`, or `None` when the host read fails. The marker-taking generics `has_pr_level_pass_comment`, `check_pr_level_pass_comment_status` and `get_pr_level_flagged_locations` stay public. The 11 legacy per-pass names (the `has_*_review_comment`, `check_*_review_comment_status` and `get_*_review_flagged_locations` wrappers) are deprecated one-line aliases over the spec-taking functions; they are still importable from `common` and `common.pass_state` and are scheduled for later removal. The spec instances and spec-taking functions are exported from `common.pass_state` only, not from `common/__init__.py`. The module also holds `has_review_summary_comment`, `check_review_summary_comment_status`, `has_inline_review_comments`, `fetch_review_threads` and the private helpers `_is_author`, `_read_or_none`, `_matching_comments`, `_matching_inline_comments` and `_T`. Depends on: `markers`.
- `pr_level_pass`: PR-level pass skeleton: `run_pr_level_pass`. Depends on: none.

The `ci-fix` command lives in `dotharness.pr_review.runners.ci_fix`. See [`ci-fix`](commands/ci-fix.md) for how to use it. Public names: `run`, `CiFixError`, `DIGEST_PREFIX`, `get_attempts` and `find_step_command`.

The `merge` command lives in `dotharness.pr_review.runners.merge`. See [`merge`](commands/merge.md) for how to use it. Public names: `run`, `MergeError`, `gate_record_path` and `read_gate_record`. `write_gate_record` in `dotharness.sisyphus.gaterecord` writes the record that the merge command reads. The path functions (`build_gate_record_path`, `validate_repo_slug`, `fallback_repo_slug`) live in `dotharness.paths`. The reader and the writer share them. See [Gate record](commands/merge.md#gate-record).

The optional quint review lives in `dotharness.pr_review.runners.quint_review`. See [`[quint]`](configuration.md#quint) for the config. Its entry point is the async `run_quint_pass`. It takes the `QuintConfig`, a `backend_for(step)` callable, and the PR data and host callbacks (PR number, changed files, comment posting and lookup). It returns a `QuintPassResult` whose `marked` flag says whether the PR is done. The module never reads the harness backend itself: every step gets its backend from `backend_for(step)`, and each runner passes its own `backend_for`. Each runner adds only a call site, and `self_review` adds the `quint_reviewed_prs` state key. The shared marker is `QUINT_REVIEW_MARKER` in `dotharness.pr_review.runners.common`.
