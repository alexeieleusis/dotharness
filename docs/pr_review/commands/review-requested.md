# review-requested

This command reviews open pull requests where a review has been explicitly
requested from the current `gh` user. These PRs appear under "Review requests"
for that account. For each PR, it posts review comments via the configured AI
backend in four places: per-file findings, a summary, a PR-level
design/architecture review, and a PR-level requirement-traceability review. An
optional fifth PR-level pass — the regret review — runs on top of these when
`[regret_review].enabled` is `true` (off by default). It re-checks old, ignored
review comments on the PRs this command covers (see [State and idempotency](#state-and-idempotency)).
A PR-level convention/reuse pass also runs by default (see below). Set
`[convention_docs].enabled = false` to disable it.
Run it whenever you want the bot/user account to handle pending review
requests instead of scanning every open PR. Scanning every open PR is what
`review-prs` is for.

## Usage
```
pr_review run [--config PATH] [--verbose] review-requested [--pr PR_URL]
```

The CLI name is `pr_review`. The config file names (`.harness*.toml`) keep the old prefix on purpose.


- `--config PATH` — Path to the `.harness.toml` config file. Defaults to
  `./.harness.toml` (resolved relative to the current directory).
- `--verbose` — Enables DEBUG-level logging. It also mirrors log output to
  stdout, even when stdout is not a TTY. Logs always go to
  `~/.local/share/dotharness/logs/review-requested/<date>.log`.
- `--pr PR_URL` — Optional. When given, the runner reviews only that one PR
  instead of all PRs with a pending review request. It parses the PR number as
  the last path segment of the URL. It still applies the same per-PR skip
  checks (already approved or already reviewed). It runs the same review
  pipeline as the batch case.

## What it does
1. The runner acquires an exclusive file lock. The lock key is the resolved
   `repo.working_dir` path, not `repo.name` or `repo_slug`. The other four
   commands share this lock (see [Shared behavior](index.md#shared-behavior)).
   If another instance holds it — this runner or any of the other four — the
   runner exits immediately with an error instead of blocking.
2. The runner fetches the host token (via `harness.host_token_cmd`. When it
   is absent, the reference host runs its default token command). It builds a subprocess environment (`PATH`
   prepends + `harness.env` + `GITHUB_TOKEN`). It then finds the current host
   user's login through the code host's session.
3. The runner builds the list of PRs to process:
    - If `--pr` is given, it resolves just that PR through the code host's
      change-request read (number, url, head branch, creation time, linked work items).
    - Otherwise, it lists the open PRs whose requested reviewer is the
      current user's login (not `@me`), at most 1000, sorted by number. An empty
      login makes no host call. The runner logs a failed listing as a warning, and
      the run has no PRs.
    `createdAt` and `closingIssuesReferences` feed the traceability pass's
    ticket resolution (see below). There is no extra host cost: both fields
    come from the same read. `closingIssuesReferences` are GitHub's own issue
    links, derived from closing keywords, for example from a `Fixes #N` in the
    PR body.
4. The runner loads the review prompts from
   `harness.knowledge_dir/pr-review/review-file.md`, `.../review-summary.md`,
   `.../review-design.md`, and `.../review-traceability.md`. The runner
   reads the `.../review-regret.md` template separately, only when
   `[regret_review].enabled` is `true` and the regret pass actually runs for a
   PR (see below). It likewise reads `.../review-conventions.md` only when
   `[convention_docs].enabled` is `true` and a convention doc is found for the
   PR. If it is configured, the runner also loads the optional
   `harness.review_knowledge_file`. It constructs a `Backend` for
   `harness.backend` (`opencode`, `claude` or `pi`).
5. The runner records the repo's current commit (`git checkout --detach HEAD`)
   so the runner can restore it after each PR.
6. For each candidate PR, in order:
    - The runner determines whether the file+summary part still has work to do
      (the "already approved / already reviewed" check below). It separately
      checks whether the design pass, the traceability pass, the regret
      pass and the convention pass have each already posted their own marked
      comment. It includes the regret pass in this check only when
      `[regret_review].enabled` is `true`, and the convention pass only when
      `[convention_docs].enabled` is `true`. For the convention pass, a PR whose
      base branch has no convention doc also counts as done (see below). If all the outstanding parts are
      already done,
      the runner skips the PR entirely, without a checkout. If only some are
      outstanding, the runner still processes the PR, but runs only the
      outstanding parts.
    - The runner skips the file+summary part if the current user already left
      an `APPROVED` review on the PR. It also skips it if the current user
      already posted a comment containing `review summary` or
      `dotharness-review` (case-insensitive substring match, anywhere in the
      body). The design/traceability/regret/inline marker comments are
      excluded. These checks prevent re-reviewing the same PR
      revision.
    - Otherwise, the runner fetches and checks out the PR's head branch
      (using the shared rebase/reset behavior — see
      [Shared behavior](index.md#shared-behavior)). It collects any cached
      vibe-heal/SonarQube review context for the branch. It fetches the PR
      description, the base branch, and the head SHA. It diffs
      `origin/<base>...HEAD` to get the changed files.
    - For each changed file, the runner builds a prompt. It includes the
      review-file instructions, any optional extra knowledge, the file's diff,
      PR/repo/commit metadata, the PR description, and any vibe-heal context.
      If the file is new or the diff covers ≥75% of it, the prompt uses the
      whole file reference instead of the diff.
      It then invokes `backend.run(prompt, cwd=<repo working dir>)`. The
      backend process (the CLI configured via `harness.backend` — see
      [Configuration](../configuration.md)) posts the inline review comments
      to GitHub. It posts them via `gh api repos/{repo}/pulls/{pr}/comments`,
      per the instructions in `review-file.md`, for any P0/P1 findings it
      identifies. The runner catches and logs a per-file backend timeout. The loop
      then continues to the next file.
    - After all files, the runner builds one summary prompt. It includes the
      summary instructions, any extra knowledge, PR/repo metadata, the list of
      reviewed files, the PR description, and any vibe-heal context. It
      invokes the backend once more. Per `review-summary.md` this posts a
      single `gh pr comment` starting with `# Review Summary`. The runner likewise catches and logs a timeout here.
    - **Design pass:** Before invoking the backend, the runner checks GitHub
      directly for an existing `<!-- dotharness-review-design -->`-marked comment on
      the PR. This marker is the *only* idempotency signal for this pass,
      since this runner has no persisted state. If the runner finds one, the
      pass is a noop: no backend call, and it counts as already succeeded. Otherwise, the
      runner builds a PR-wide prompt from `review-design.md` (every changed
      file's diff, concatenated — not just the files touched this run) and
      invokes the backend once. Per `review-design.md` this posts inline
      comments for file-specific P0/P1 design findings plus exactly one
      PR-level `# Design Review` comment. The runner likewise catches and logs a timeout here.
      **Test layers:** Just before the design backend call, the runner runs
      a separate test-layer pass as its own backend call (prompt
      `review-test-layers.md`). It flags an integration-layer test that
      re-asserts a case a logic-layer test already covers. It never suggests
      deleting a wiring check. It reports P1 findings only, each naming the
      covering logic-layer test by file path and test name. Its inline comments
      carry the design marker. Its summary is handed to the design prompt, so
      the single `# Design Review` comment gets a `## Test Layers` subsection
      (omitted when there is nothing to report). The pass has no marker,
      comment or state of its own. It makes no backend call when
      `[test_layer_review].enabled` is `false`, or when the changed files lack
      a test file or a non-test file. A path is a test file when a directory
      segment is `test` or `tests`, or the file name starts with `test_` or
      ends with `_test.py`, `.test.ts`, `.test.tsx`, `.test.js`, `.spec.ts` or
      `.spec.js`. A failure is logged and the design pass still runs. It
      only runs when the design pass runs, so the design marker also governs it.
    - **Traceability pass:** Before invoking the backend, the runner checks
      GitHub directly for an existing
      `<!-- dotharness-review-traceability -->`-marked comment on the PR. This
      marker is this runner's only idempotency signal for this pass too. If
      the runner finds one, the pass is a noop. Otherwise, the runner resolves the PR's
      linked ticket(s). It primarily uses `closingIssuesReferences`
      (GitHub's own closing-keyword linking) and reads each entry through the code host's
      work-item read. If that finds nothing,
      it uses a second mechanism. It scans issue-timeline comments posted
      within 5 minutes of the PR's `createdAt` (any author, including bots)
      for an issue reference. If both find nothing, it scans the PR body last
      for issue references. This scan keeps only references to the PR's own
      repository and reads at most 5 distinct references. If no mechanism resolves a ticket, the
      runner posts `# Requirement Traceability\nNo linked ticket
      found...` directly as a PR comment through the code host, with **no backend call**. This
      outcome is terminal: the runner never retries it for this PR, even if a ticket
      link is added later. Otherwise, the runner builds a PR-wide prompt
      from `review-traceability.md` and invokes the backend once. The
      prompt includes the same concatenated diff as the design pass, the
      resolved ticket(s)' title and body, and any early-comment context.
      Per `review-traceability.md`, this posts inline comments for
      file-anchored P0/P1 **scope-creep** findings only. It also posts
      exactly one PR-level `# Requirement Traceability` comment. Gap
      findings are PR-level-only, because they have no line to anchor to.
      The runner likewise catches and logs a timeout here.
    - **Regret pass (optional):** When `[regret_review].enabled` is `true`
      (off by default), the runner can also run the regret-review pass on
      small, bugfix-shaped PRs. It traces this PR's changed lines back to the
      commit/PR that introduced them. When that introducing PR carried a
      review comment on the same change, the backend judges whether that
      comment would have prevented this bug. If it would have, the runner
      posts one PR-level `# Previously flagged review comments` comment
      linking back to those comments. It makes one backend invocation per
      PR, only when candidates exist. See
      [`../configuration.md`](../configuration.md#regret_review). Before
      invoking the backend, the runner checks GitHub directly for an existing
      `<!-- dotharness-review-regret -->`-marked comment. This marker is
      this pass's *only* idempotency signal in this stateless runner. Unlike the backend-posted
      design and traceability comments, the runner posts this one
      itself: the backend replies only with verdict lines, which the runner
      parses. When the candidate search finds nothing to judge, or the backend
      judges every candidate `NO`, the runner posts nothing. The marker
      check stays false, and the pass re-runs with a fresh candidate search
      whenever this PR is next processed.
    - **Convention pass:** When `[convention_docs].enabled` is `true` (the
      default), the runner runs a PR-level convention/reuse pass after the
      others. Before invoking the backend, it checks GitHub directly for an
      existing `<!-- dotharness-review-conventions -->`-marked comment. This marker
      is the pass's *only* idempotency signal: nothing is persisted. If the
      runner finds one, the pass is a noop. Otherwise the runner reads the repository's convention
      docs from the PR's **base branch** (never the PR head or the working tree) and
      fits them to `[convention_docs].max_chars`. It then invokes the backend once
      with the `review-conventions.md` prompt (every changed file's diff plus the docs).
      Per that prompt the backend posts inline findings and one PR-level comment
      carrying the marker, and the runner re-verifies the marker afterwards. When
      **no convention doc is found**, the pass makes no backend call and posts no
      marker comment, and it counts as complete, so the PR is not reprocessed
      every cycle because of it. A failure in this pass never stops the other passes,
      and a failure in another pass does not stop this one. `review-prs` and
      `focused-review` do not run it.
    - The runner never removes the current user as a requested reviewer, even
      once every pass — file+summary, design, traceability, and regret and
      conventions when enabled — has succeeded. This runner only posts automated findings.
      The separate, opt-in [`auto-approve`](auto-approve.md) command concludes
      the review. The
      human still reviews and approves the PR themselves, which is what
      actually clears the review request on GitHub. If any pass submits a
      formal review as a side effect, or races a concurrent runner that does
      (for example `review-prs`'s vibe_heal post), the PR would otherwise
      leave `user-review-requested:@me` before the user intentionally
      submitted a review. So the whole per-PR block re-adds the reviewer
      afterward if they already held that status. This is the same
      `preserve_reviewer_request` guard `review-prs`, `focused-review`, and
      `address-comments` use (see [Shared behavior](index.md#shared-behavior)).
    - Any other exception while processing a PR is caught and logged. The
      runner proceeds to the next PR rather than aborting the whole run.
    - If a git failure (timeout or non-zero exit) happens while checking out or
      reading a PR, the runner cleans up the working directory (`git checkout -f` of
      the recorded commit, then `git clean -fd`. Ignored files are kept). If the
      cleanup succeeded
      and `git status --porcelain` is then clean, the failure is "identified": the
      runner logs `PR #N skipped: git failure: <first line of git's stderr>` at ERROR,
      skips that PR, and continues with the next one. Otherwise (cleanup failed, tree
      still dirty, or the probe failed) it logs the same line and stops the cycle. A
      failed `git checkout --detach HEAD` before processing a PR also stops the cycle.
    - A cycle that skipped at least one PR for a git failure exits with code 1 after
      the lock is released, listing the PR numbers.
    - Regardless of outcome, the runner restores the repo to the commit
      recorded in step 5 before moving to the next PR (or exiting).

## Configuration
Only these `.harness.toml` fields affect this runner (full schema in
[`../configuration.md`](../configuration.md)):

| Field | Used for |
|---|---|
| `harness.backend` | Which AI backend (`opencode`/`claude`/`pi`) runs the reviews |
| `harness.backend_timeout_seconds` | Per-invocation timeout for each backend call (per file, for the summary, and for the design/traceability passes when they have not already succeeded) |
| `harness.host_token_cmd` | Command used to fetch the `GITHUB_TOKEN` passed to host calls and the backend. `gh_token_cmd` was removed. A config that still has it fails to load |
| `harness.knowledge_dir` | Where `pr-review/review-file.md`, `pr-review/review-summary.md`, `pr-review/review-design.md`, `pr-review/review-traceability.md`, and — only when `[test_layer_review].enabled` is `true` — `pr-review/review-test-layers.md`, and — only when `[regret_review].enabled` is `true` — `pr-review/review-regret.md`, and — only when `[convention_docs].enabled` is `true` and a convention doc is found — `pr-review/review-conventions.md` prompt templates live |
| `harness.path_prepend` | Extra `PATH` entries for subprocesses (git/gh/backend) |
| `harness.env` | Extra environment variables merged into the subprocess/backend env |
| `[test_layer_review].enabled` | Enables or disables the test-layer pass inside the design step (default `true`). Off means no test-layer backend call. See [configuration](../configuration.md#test_layer_review) |
| `[convention_docs].enabled` | Enables or disables the convention pass (default `true`). Off means no convention marker check, discovery, backend call or `review-conventions.md` read. See [configuration](../configuration.md#convention_docs) |
| `[convention_docs].max_chars` | Size cap the convention docs are reduced to before they go into the prompt (default `20000`) |
| `repo.extra_convention_docs` | Extra repo-relative convention doc paths read from the base branch alongside `AGENTS.md` and its links |
| `harness.review_knowledge_file` | Optional extra instructions appended to the file, summary, design, and traceability prompts, and — only when `[regret_review].enabled` is `true` — to the regret-judgment prompt |
| `repo.name` | GitHub repo slug used for all code-host calls |
| `repo.working_dir` | Local git checkout where the runner detaches, fetches, and checks out branches. Its resolved path is also the basis of the lock key (see [Shared behavior](index.md#shared-behavior)) |
| `repo.subdir[].path` | Used to locate each subdir's `sonar-project.properties` project key, to find cached vibe-heal review output for the PR branch |

This runner does not read `[vibe_heal]` fields directly. It only consumes
pre-existing vibe-heal review output on disk
(`~/.vibe-heal/reviews/<project_key>/<branch>/review.md`), if any exists for
the branch. It finds that output via `repo.subdirs`.

This runner reads the `[regret_review]` fields only when
`regret_review.enabled` is `true` (off by default). When the pass is off, the runner
consults no other field of that section, and the pass costs nothing. See
[`../configuration.md`](../configuration.md#regret_review) for the full
schema.

## State and idempotency
This runner does not use the `state.py` module. There is no persisted
"last processed PR" or "last SHA reviewed" record. Instead, it avoids
duplicate work using live signals read from GitHub on every run:
1. It skips the file+summary part if the current user already has an
   `APPROVED` review on the PR.
2. It skips the file+summary part if the current user already posted a
   comment whose body contains `review summary` or `dotharness-review`
   (case-insensitive substring match). The design/traceability/regret/inline
   marker comments are excluded so those passes stay independent of this
   check.
3. It skips the design pass, independently of (1) and (2), if the current
   user already posted a comment containing `<!-- dotharness-review-design -->`.
   This marker is the design pass's *only* idempotency signal. Its fate is
   deliberately decoupled from (1) and (2), so a retry of one does not force
   a retry of the other.
4. It skips the traceability pass, independently of (1)-(3), if the current
   user already posted a comment containing
   `<!-- dotharness-review-traceability -->`. This marker covers both a completed
   scope/gap comparison *and* the terminal "no linked ticket found" outcome,
   since both post that same marker. Like the design pass, this marker is the
   traceability pass's *only* idempotency signal in this runner, and its
   fate is decoupled from (1)-(3).
5. When `[regret_review].enabled` is `true` (off by default), it skips the
   regret pass, independently of (1)-(4), if the current user already posted
   a comment containing `<!-- dotharness-review-regret -->`. This marker is the
   regret pass's *only* idempotency signal in this stateless runner, and its
   fate is decoupled from (1)-(4). Unlike the design and traceability
   markers, the runner posts it only when the backend confirms at least one regret
   finding. When the candidate search finds nothing to judge, or the backend
   judges every candidate `NO`, the runner posts nothing. The marker then stays
   absent, and the pass simply re-runs, with a fresh candidate search,
   whenever this PR is next processed.
6. When `[convention_docs].enabled` is `true` (the default), it skips the
   convention pass, independently of (1)-(5), if the current user already
   posted a comment containing `<!-- dotharness-review-conventions -->`. This
   marker is the pass's *only* idempotency signal. Nothing is added to
   `state.py` for it. When the base branch has no convention doc, the runner posts
   no marker and treats the pass as complete, so it does not keep the PR queued.
7. It never removes itself as a requested reviewer, even once every part
   above (1)-(6) has succeeded. The human still reviews and approves the PR
   themselves, and that (or GitHub's own bookkeeping around a submitted
   review) is what actually clears the request. If a pass submits a formal
   review as a side effect, or races a concurrent runner that does (for
   example `review-prs`'s vibe_heal post), the whole per-PR block re-adds
   the reviewer afterward. It does this only if they already held that
   status. This is the same
   `preserve_reviewer_request` guard `review-prs`, `focused-review`, and
   `address-comments` use.

Because the PR only leaves the `user-review-requested:@me` search once
the human submits their own review, this runner keeps reprocessing a PR every
run until (1)-(6) are all satisfied. There is no SHA comparison. Pushing new commits, or manually
re-requesting review, resets nothing extra. GitHub re-requests review
automatically when new commits are pushed, depending on branch protection
settings. What keeps this idempotent either way is (1)-(6) reading live
GitHub state on every run.

## Notes
- This runner uses the shared locking and working-directory-mutation
  behavior described in
  [Commands → Shared behavior](index.md#shared-behavior). It additionally
  runs its git commands with `--recurse-submodules`, so submodule state moves
  with the branch.
- Failure isolation: the runner logs and skips a PR that raises an exception
(for example, a failed `gh` or git call). It does not stop the rest of the
  batch. The runner does not mark it "done" in any way, so it retries the PR
  on the next run.
- Backend timeouts are non-fatal at the per-file, summary, design,
  traceability, and regret steps. The runner logs them, and the run proceeds to
  the next step. A slow or hung backend on one file does not block review of
  the rest. A marker/approval check (not an in-memory success flag) is
  each part's only idempotency signal. A timeout at any of them simply
  leaves that part's marker unposted, so the runner retries it next run.
  The runner does not special-case the design or traceability pass relative
  to the other two. See [State and idempotency](#state-and-idempotency).
- Building the batch list makes one change-request listing call. No extra
  per-PR call is needed to list the batch. Each PR is then read once more
  for the prompt builders.
- The traceability pass's extra host cost: one work-item read per
  resolved ticket (typically one). It also makes one paginated fetch of the
  PR's issue-timeline comments for the early-comment-window fallback scan,
  but only when the closing-keyword mechanism finds nothing. The PR-body scan adds at most
  5 work-item reads, and only when both other mechanisms find nothing. All are cheap,
  non-LLM host calls in the same class as the other passes' marker checks.
- The regret pass's cost is likewise independent, and gated. It runs only
  when `[regret_review].enabled` is `true` (off by default), and at most one
  backend invocation per PR. It makes zero invocations when the candidate
  search (blame → introducing-PR lookup → comment match) finds nothing to
  judge, so the runner posts nothing. Unlike `self-review`, this runner
  persists no state for this pass. A run that posts nothing (no candidates,
  or every candidate judged `NO`) simply re-runs the bounded candidate
  search the next time the PR is processed. Its `git blame`/`gh api`/comment-
  fetch cost is bounded by `[regret_review].max_diff_lines` before any blame
  work. The whole per-PR sequence of `git`/`gh` calls is additionally capped
  by `[regret_review].regret_review_timeout`.
- The convention pass's cost: at most one extra backend invocation per PR, and
  none when no convention doc exists on the base branch (the discovery is a
  file-only read of the base branch's git tree, with no backend call and no host
  call beyond the base-branch lookup). It persists no state. If the backend exits 0
  without posting the marker, the pass is retried the next time the PR is processed.
