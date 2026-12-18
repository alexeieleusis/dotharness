# review-prs

Runs an automated static-analysis review against open pull requests in a repo, using the external
`vibe_heal` tool. It skips drafts unless the acting user authored them. It posts the results as PR comments.

It is a batch command meant to run on a schedule, for example via `pr_review schedule install review-prs`.
That way, every open PR gets vibe_heal/SonarQube-style feedback without anyone triggering it by hand.

Unlike `review-requested` or `self-review`, this command does not invoke pr_review's own AI backend
(opencode/claude/pi) directly. Instead, it runs `vibe_heal`, which does its own analysis and posts its
own comments.

## Usage
```
pr_review run [--config PATH] [--verbose] review-prs [--pr PR_URL]
```

The CLI name is `pr_review`. The config file names (`.harness*.toml`) keep the old prefix on purpose.

- `--config PATH` — path to the `.harness.toml` config file. If you omit it, the default is `./.harness.toml`, resolved relative to the current directory.
- `--verbose` — enables DEBUG-level logging and mirrors log output to stdout (normally only written to the
  per-day log file under `~/.local/share/dotharness/logs/review-prs/`).
- `--pr PR_URL` — optional. When given, runs the vibe_heal pipeline against only that one PR instead of
  discovering open PRs automatically. The PR number is parsed as the last path segment of the URL.
  - This mode does not read the per-PR reviewed-SHA record to decide eligibility, and does not update it
    afterward. The same PR can be re-run any number of times (e.g. to apply a config change or re-run after
    a transient failure) without affecting which PRs future automatic runs select.
  - It still performs the prune-stale-projects step (step 3a below, if `vibe_heal.prune_projects_enabled` is
    `true`) and the baseline analysis step (step 3b below). The baseline step reads and may write
    `last_main_sha` in the state file.
  - It skips the draft and `vibe_heal.authors` filtering that the batch case applies. A single PR given this
    way is processed regardless of draft status or author.

## What it does

1. Acquires an exclusive file lock keyed on the resolved `repo.working_dir` path, not
   `repo.name`/`repo_slug` (see [Shared behavior](index.md#shared-behavior)). This lock is shared with
   the other four commands. If another run — `review-prs` or any of the other four — already holds the lock
   for the same working directory, the new invocation exits immediately with an error instead of waiting.
2. If `vibe_heal.enabled` is `false` in config, logs and exits — the whole command is a no-op.
3. Builds a subprocess environment: resolves the host token via `harness.host_token_cmd` (the reference host defaults to `gh auth token` when it is absent), then applies the
   `harness.path_prepend` and `harness.env` values.
3a. **Prune stale projects** (`prune_projects.run`): if `vibe_heal.prune_projects_enabled` is `true`, runs
   `vibe_heal prune-projects --yes --older-than <vibe_heal.prune_older_than_minutes>` once in each
   `repo.subdir`. Each subdir's SonarQube project key comes from its `env_file` when configured (passed to
   vibe-heal as `--env-file`). Otherwise it comes from vibe-heal's default `.env.vibeheal` / `.env`
    lookup in the subdir.
   So there is no single repo-wide project key to prune against. If a subdir's configured `env_file` is not an
   existing regular file, the command logs a warning, skips that subdir, and continues pruning. `--yes` skips vibe_heal's own confirmation
   prompt. The command deletes stale projects immediately: temp projects that an interrupted `vibe_heal`
   run created, with zero finished analyses, older than the threshold. The command logs a failure or timeout in one subdir
   (bounded by `vibe_heal.prune_projects_timeout`) and continues pruning in the remaining
   subdirs. It never blocks the baseline analysis or the PR review below. This step is best-effort cleanup,
   not a prerequisite. It is a no-op (not even attempted) if `prune_projects_enabled` is `false` (the
   default). It is also a no-op, regardless of `prune_projects_enabled`, if `vibe_heal.enabled` is `false`
   (see step 2 above) or `repo.subdirs` is empty. In either case, `_run_locked` returns before reaching
   this step.
3b. **Baseline analysis** (`_run_base_analysis`): resolves the base branch (see
   [Base branch resolution](#base-branch-resolution) below), fetches `origin/<B>`, resolves its SHA, and
   compares `<ref>@<sha>` with the stored `last_main_sha` in the `vibe_heal.json` state file. If the current value has
   changed since the last run, the step detaches HEAD, checks out `origin/<B>` (`--recurse-submodules`), and runs
   `vibe_heal review --baseline` in every `repo.subdir`. If a subdir's configured `env_file` is not an existing regular file, processing of that subdir fails fast, before its pre-commands, and the baseline step fails. On success, the step persists the new `last_main_sha`.
   The fetch, rev-parse, and checkout calls each have a 60-second timeout. If one of them times out or exits non-zero, the command logs a warning, skips PR review
   for the run and ends it with exit code 1 and no traceback. This applies to both `pr_review run all` and
   `pr_review run review-prs`, with or without `--pr`. A failing `vibe_heal --baseline` subdir or a fatal git
   error still returns `False`, still skips PR review and still exits 0. The warning texts are
   `Base analysis: git <cmd> timed out after <N>s` and `Base analysis: git <cmd> failed: <stderr>`. The step posts no PR comments when it fails. The step reuses the `vibe_heal.vibe_heal_timeout` config value as the
   timeout for each `--baseline` invocation. After the step completes (success or failure), the command restores the working directory
   to its original state.
4. Looks up the current host user's login.
5. Builds the list of PRs to process:
   - If `--pr` was given, resolves just that PR through the code host's change-request read (number, head and base branch,
     head revision).
   - Otherwise, lists open PRs through the code host (at most 1000). Keeps only PRs that are **not a draft**, or drafts authored by the acting user (the owner of the code-host token). Then keeps only PRs whose author matches `vibe_heal.authors` (`"*"` or an explicit login list). Then drops any PR that is ineligible per its `reviewed_shas` entry (see [State and
     idempotency](#state-and-idempotency)). A PR is ineligible if its current head commit
     (`headRefOid`) matches the SHA already recorded for it (unchanged since the last successful review). It is also ineligible if the head
     changed but less than `vibe_heal.min_reanalysis_interval_hours` has passed since that last
     successful review. Then sorts what's left by number, ascending.
   - Before any checkout, this step uses the full set of open, author-matching PR numbers to remove the
     `reviewed_shas` entries for PRs that are no longer open (closed/merged). This runs even if no PRs are left to process.
6. If there are no PRs left to process, the command exits.
7. Detaches HEAD and records the current SHA, then processes each remaining PR in order:
   - Fetches and checks out the PR's head branch (see rebase/reset behavior in
     [Commands → Shared behavior](index.md#shared-behavior)).
   - Posts a one-time general marker comment on the PR (the `[vibe-heal-bot]` marker), unless the PR already has one. The comment explains that automated analysis comments follow.
   - Determines whether the acting user is a requested reviewer on the PR.
   - Computes the PR's changed files. If every configured `repo.subdir` is the repo root (`.`/`""`), the command skips this step and treats every subdir as changed.
   - For each `repo.subdir`: skips it if it is not the root and none of the changed files fall under its
     path. Otherwise, if the subdir has a configured `env_file` that is not an existing regular file, fails
     that subdir before running pre-commands (see the `repo.subdir[].env_file` row below). Then runs its `pre_commands`. Then runs `vibe_heal review --pr <N>`, with `--coverage` if the
     subdir has `coverage = true` and with `--env-file <path>` on each `vibe_heal` call when `env_file` is set. Then runs `vibe_heal review --post --pr <N>`. The `--post` invocation is
     what actually posts the analysis findings as PR comments. Logs and skips a failing (non-critical) pre-command. A failing `critical` pre-command, or a failing `vibe_heal` invocation, stops
     processing for that subdir only. The failure does not raise, so it does not affect the rest of the PR's
     processing below.
   - If any subdir posted a review and the acting user was a requested reviewer before checkout, re-requests the acting user as a reviewer. Submitting a review via the GitHub API clears the submitter from the PR's
     requested-reviewer list. That would hide the PR from `review-requested`'s search for the rest of a
     `run all` cycle.
   - Unless the command runs with `--pr`, this step records this PR's current head SHA and the current time in `reviewed_shas` **only if every subdir it was processed in succeeded**. This write happens immediately, right after
     this PR finishes, and does not depend on what happens to any other PR in this batch. The next run retries a PR that fails (or partially fails across subdirs) against the same head SHA.
   - A git failure while processing a PR (a `FatalGitError`, for example a checkout timeout) skips that PR.
     The failure is logged at ERROR as `PR #N skipped: git failure: <first line of git's stderr>`.
     The command writes no `reviewed_shas` entry for the skipped PR, so the next run retries it. It then cleans the working
     directory and probes it with `git status --porcelain`. If the cleanup succeeded and the tree is clean, the command identifies the failure and continues with the next PR. Otherwise the cycle stops. Either way, a cycle
     that skipped at least one PR for a git failure ends with exit code 1, even if later PRs succeeded.
     The command logs any other exception and continues to the next PR.
   - After each PR (success, failure, or exception), the command restores the working directory to the SHA recorded
     in step 7.

## Configuration

Only the fields below affect this command. See [`../configuration.md`](../configuration.md) for the full schema.

| Field | Effect |
|---|---|
| `harness.host_token_cmd` | Command used to obtain the host token passed to host and git subprocesses. The former `harness.gh_token_cmd` key was removed and fails config load. See the removed-key note in [configuration.md](../configuration.md). |
| `harness.path_prepend` | Directories prepended to `PATH` for all subprocesses this runner spawns. |
| `harness.env` | Extra environment variables merged into the subprocess environment. |
| `repo.name` | GitHub repo (`org/repo`) queried through the code host and used for posting comments. |
| `repo.working_dir` | Local git working copy that the command checks out and fetches for each PR. |
| `repo.subdir[].path` | Directory (relative to `working_dir`) each `vibe_heal` invocation runs in. Also used to filter which subdirs run for a given PR's changed files. |
| `repo.subdir[].pre_commands` | Commands run before `vibe_heal` in that subdir. A failing `critical` command aborts that subdir. |
| `repo.subdir[].coverage` | Adds `--coverage` to the per-PR `vibe_heal review` invocation. |
| `repo.subdir[].timeout` | Timeout (seconds) for each pre-command in that subdir. |
| `repo.subdir[].env_file` | Optional vibe-heal env file for that subdir, passed as `--env-file`. Relative paths resolve against `repo.working_dir`. `~` is expanded. The file may be outside the repo. Default: unset (vibe-heal's default lookup of `.env.vibeheal` or `.env` in the subdir cwd). Precedence: with `--env-file`, vibe-heal's file beats process env vars, so `[harness.env]` `SONARQUBE_*` values no longer override it. Limitation: vibe_heal's project key then comes from this file, while `get_vibe_heal_context` (used by `self-review` and `review-requested`) reads the key from the subdir's `sonar-project.properties`. If they differ, the Static Analysis context in those commands is silently empty. A missing or non-regular `env_file` fails the subdir before pre-commands (prune logs a warning and continues). `pr_review validate` does not check it. |
| `vibe_heal.enabled` | Master switch — command is a no-op unless `true`. |
| `vibe_heal.python` | Python interpreter used to invoke `vibe_heal` (`<python> -m dotharness.vibe_heal ...`). It must have dotharness installed. An interpreter from a separate, older vibe_heal virtualenv fails with `No module named dotharness.vibe_heal`. See [`../configuration.md`](../configuration.md). |
| `vibe_heal.authors` | `"*"` (any author) or a list of GitHub logins. PRs from non-matching authors are filtered out of eligibility in the batch (non-`--pr`) case. |
| `vibe_heal.vibe_heal_timeout` | Timeout for the `vibe_heal review --pr` and `vibe_heal review --baseline` invocations. |
| `vibe_heal.vibe_heal_post_timeout` | Timeout for the `vibe_heal review --post --pr` invocation. |
| `vibe_heal.min_reanalysis_interval_hours` | Minimum time since a PR's last successful review before it becomes eligible again in batch mode, even if its head SHA has changed. Ignored with `--pr`. |
| `vibe_heal.prune_projects_enabled` | Master switch for the prune-stale-projects step (step 3a) — a no-op unless `true`. |
| `vibe_heal.prune_older_than_minutes` | Age threshold (minutes) passed as `vibe_heal prune-projects --older-than`. Ignored if `prune_projects_enabled` is `false`. |
| `vibe_heal.prune_projects_timeout` | Timeout for each subdir's `vibe_heal prune-projects` invocation. Ignored if `prune_projects_enabled` is `false`. |

Fields this runner does **not** read: `harness.backend`, `harness.backend_timeout_seconds`,
`harness.knowledge_dir`, `harness.review_knowledge_file`, `repo.opencode_dir` — those only matter to runners
that invoke pr_review's own AI backend directly.

## Base branch resolution

Step 3b analyses the configured base branch `<B>`, as defined in [Configuration](../configuration.md#repo)
(`[repo].base_branch` in `.harness.toml`, a short name such as `develop`). Git calls use `origin/<B>`. A value
starting with `origin/` or `refs/` is a config error, and an empty value is treated as unset. "main" in
`last_main_sha` means this branch.

The resolution chain, in order. The first link that yields a branch wins, and its label is the **source**:

1. `[repo].base_branch` (source `config`).
2. The code host's default branch, read via `Repository.default_branch` when the host supports it. A failure
   degrades silently to the next link (source `host default`).
3. A local-repo check in the clone: the branch `main`, or the branch that `origin/HEAD` references, if it exists as
   `origin/<name>`. No other guessing (source `local branch`).
4. `main`, the documented final fallback (source `final fallback`).

Every base-analysis run logs at INFO:

```
Base analysis: base branch origin/<B> (source: <source>)
```

where `<source>` is one of `config`, `host default`, `local branch`, `final fallback`.

**Failure mode.** If `origin/<B>` does not exist, the cycle fails: exit code 1 with
`Runner review_prs failed: ...` naming `origin/<B>` and its source. The command posts no PR comments and restores the clone. An explicitly configured ref is never retried against another source.

**Stale-`main` hazard.** On a repo whose host default branch is a legacy `main` far behind the real
integration branch, the fetch of `main` succeeds and the baseline scan runs silently on dead code. For such
repos (for example a `front-*` style repo with a legacy `main` while work happens on `develop`), set an explicit
`[repo].base_branch`.

**Backward compatibility.** A repo whose base branch is `main` and that has no `[repo].base_branch` behaves as
before, apart from one re-baseline on the first run after upgrade, because `last_main_sha` now uses the
`<ref>@<sha>` format.

<a id="base-branch-per-tool-knobs"></a>
**Per-tool knobs.** These knobs are separate. `[repo].base_branch` (`.harness.toml`, pr_review) is not
shared with sisyphus or vibe_heal. For a repo using several tools, set the same short name in each. A mismatch
is not detected.

## State and idempotency

State is stored at `~/.local/share/dotharness/state/<repo_slug>/vibe_heal.json` (`repo_slug` is `repo.name`
with `/` replaced by `-`). It tracks two fields:
- `reviewed_shas` — a map of PR number (as a string) to `{"sha": ..., "reviewed_at": ...}`: the head commit
  SHA and epoch-seconds timestamp of the PR's last *successful* review. A batch run skips a PR if
  its current `headRefOid` matches the recorded `sha` (nothing changed since the last review). It also skips a PR if the head
  changed but fewer than `vibe_heal.min_reanalysis_interval_hours` have passed since `reviewed_at` (too soon
  to re-run, even though new commits landed). Each entry is written the moment that PR finishes
  successfully, independent of every other PR in the same run. It is removed once that PR is no longer
  open. This keeps each success recorded even when some other PR in the same batch keeps failing (e.g. hangs and
  times out): a perpetually-broken PR only ever blocks itself, never the PRs discovered alongside it.
  State files written before this option existed store `reviewed_shas` values as plain SHA strings. On
  read, the command upgrades these values to `{"sha": <value>, "reviewed_at": 0}`, which makes them
  immediately eligible for re-review regardless of `min_reanalysis_interval_hours` (since their real
  last-reviewed time is unknown).
- `last_main_sha` — the `<ref>@<sha>` of the configured base branch last processed during baseline analysis
  (step 3b). A change in either ref or SHA triggers a new baseline analysis, which runs
  `vibe_heal review --baseline` in each subdir and then persists the new value. Legacy bare-SHA values are
  stale and cause one re-baseline on the first run after upgrade. The key name is unchanged. Both batch and
  `--pr` runs read and may write this field.

Run `pr_review state reset review-prs` to delete this file (add `--yes` to skip the confirmation prompt). This
clears `reviewed_shas` and `last_main_sha`. The next run considers every open PR again from scratch and
re-runs baseline analysis unconditionally, against the resolved base branch.

`--pr` runs do not read or write `reviewed_shas`, but they do read and may write `last_main_sha` during the
baseline analysis step. See the `--pr` description under [Usage](#usage) and step 3b above.

## Notes

- **Draft PRs are skipped** in the batch case unless the acting user authored them (they must still match
  `vibe_heal.authors`). If the acting user cannot be resolved, no drafts are reviewed. There is no config flag to
  include them. A PR passed explicitly via `--pr` is processed even if it is a draft.
- `reviewed_shas` is a per-PR "already reviewed, at this exact commit, at this time" record, not a
  monotonic watermark. A PR whose head SHA has changed becomes eligible again once
  `min_reanalysis_interval_hours` has passed since its last successful review, regardless of PR number.
  Only genuinely successful PRs get an entry. A failure leaves that PR eligible for retry on the next run.
  The interval only gates *successful* re-review of a PR that already has a recorded entry. A never-reviewed
  or previously-failed PR is always eligible.
- Checking out a PR's branch uses the shared rebase/reset behavior described in
  [Commands → Shared behavior](index.md#shared-behavior).
- The `[vibe-heal-bot]` general notice comment is idempotent: the command checks existing PR comments for the
  marker text before posting, so re-running never duplicates it.
- The actual review content is produced and posted by the external `vibe_heal` CLI (`vibe_heal review --pr`
  then `vibe_heal review --post --pr`), not by pr_review itself. This command only orchestrates the
  checkouts, invocation, and bookkeeping around it.
- The open-PR listing is capped at 1000 PRs per run (it was 500 before the code-host migration).
- Errors while restoring the working directory to its pre-PR SHA are logged but not raised, so a failed
  restore will not crash the run.
