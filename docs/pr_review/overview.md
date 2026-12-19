# pr_review

Generic PR automation with configurable AI backends.

The CLI name (`pr_review`) and the config file names (`.harness*.toml`) differ on purpose. The config files keep the old prefix so existing setups keep working.

- [Configuration](configuration.md) — the `.harness.toml` file every command reads.
- [Commands](commands/index.md) — `review-prs`, `focused-review`, `review-requested`, `self-review`, `address-comments`, and `local-review` (offline, with an optional `--address` phase).
- [Modules](modules.md) — generated API reference.

The commands reach the code host (pull requests, comments, reviews, work items, checks) only through the `dotharness.code_host` interfaces. The host token comes from `harness.host_token_cmd`. If that key is absent, the token comes from the reference host's default (`gh auth token`). The removed `harness.gh_token_cmd` key is rejected with a config error. Git operations still run as local `git` commands. See [Code host design](../design/code-host.md).

An optional quint review adds one extra review pass to `self-review` and `review-requested`. It is off by default. It runs at most twice per PR. A run that does not complete (outcome `incomplete`) posts a non-final comment. The harness retries that run once. The second run always ends with the final comment. See [`[quint]`](configuration.md#quint). `local-review` is unaffected.

The quint pass posts two kinds of comment. The general comment is the PR-level comment that ends with `<!-- dotharness-review-quint -->`. It is always posted and lists every violation with its trace under `## Violations found`. An inline comment is anchored to a path and line on the new side of the diff. It is posted only for a violation whose model carries a valid `// @source` annotation.

The flow of the pass:

1. Triage picks the changed files to model. The spec step writes one `.qnt` module per file. The integrate step may add one model over them. The modules may carry `// @source: <path>:<ref>` comments that name the code each invariant guards.
2. The harness analyses the models with `quint`. It then reads the `@source` annotations. Before the report step, it validates each origin in Python. The report agent sees only validated origins.
3. The report agent posts one inline comment for each violation with a validated origin, then the general comment.

`// @source: <path>:<ref>` takes one of three forms for `<ref>`: a symbol (`[A-Za-z_][A-Za-z0-9_]*`), a line number (`path:123`) or a range (`path:start-end`, anchored at `start`). Any other form is ignored without an error. `@source` stays optional.

The harness resolves an origin as follows. `.py` files are parsed with `ast` (`def`, `async def`, `class` and methods, with the range up to `end_lineno`). Other languages use a definition regular expression. For a symbol, the anchor is the first commentable line inside its range. For `path:line` and for a range, that exact line must be commentable. The harness drops a symbol that does not exist or is ambiguous, without an error.

The harness validates an origin in Python before it posts anything. The path must exist (`path_exists`) and be in `changed_files`. The line must be commentable on the new side of the `origin/{base_branch}...HEAD` diff. The harness computes this in Python, not with the host API. A finding that fails any of these checks stays in the general comment, and the pass continues.

Rules for inline comments:

- Only violations get an inline comment. `Not reached`, `unknown` and `no violation found` appear only in the general comment.
- There is no limit on inline comments per run.
- Each inline comment ends with `<!-- dotharness-review-quint -->`. The harness excludes a location that already has such a comment on the PR. The harness reads the locations with `get_pr_level_flagged_locations` and `QUINT_REVIEW_MARKER`. If that call fails, the harness treats the list as empty, so the worst case is a duplicate.
- `{COMMIT}` is the HEAD SHA from `get_head_sha`. If it is an empty string, no inline comment is posted and everything goes in the general comment.
- If an inline comment fails to post, the general comment repeats the finding and does not mention the failure. A failed inline comment does not change the result of the pass if the general comment is posted. If the general comment is not posted, the pass fails with `report call failed or its comment was not confirmed`.
- An inline comment does not mark the PR done. `check_pr_level_pass_comment_status` reads only `discussion.comments`.
- Inline comments from earlier runs are not resolved or minimized. `host-resolve-thread-cmd` and `host-minimize-comment-cmd` exist and are not used here.
- The other passes and the time budget (`step_timeout_minutes`, `budget_minutes`, `POST_RESERVE_SECONDS`) do not change.
- The report holds no Quint code, dumps, checker output or temporary paths.

## Quick start

```sh
make install                       # set up the project (see README.md)
pr_review init                       # create ./.harness.toml
$EDITOR .harness.toml              # set repo.name, repo.working_dir, etc.
pr_review validate                   # check the config
pr_review run review-prs             # run a command
```
