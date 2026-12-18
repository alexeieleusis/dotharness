# local-review

`local-review` reviews the branch you have checked out in `repo.working_dir`, before you push or open a pull request. It does not use GitHub. The configured AI backend reviews each changed file, then writes one summary, one design review and, when convention docs exist, one convention review. All results go to Markdown files on disk. Nothing is posted anywhere.

The command has two phases. The review phase writes findings. The optional address phase (`--address`) then asks the backend to fix each open finding and to commit the fix on your branch. See [Address phase and finding curation](#address-phase-and-finding-curation).

## Usage
```
pr_review run [--config PATH] [--verbose] local-review [--base REF] [--output-dir DIR] [--force] [--address [--skip-review [--review-dir DIR]]]
```

The CLI name is `pr_review`. The config file names (`.harness*.toml`) keep the old prefix on purpose.


- `--config PATH` — path to the `.harness.toml` config file. Defaults to `./.harness.toml`. This option belongs to the `run` group, so it must come before `local-review` on the command line.
- `--verbose` — enables DEBUG-level logging. It also streams logs to stdout. The command writes logs to `~/.local/share/dotharness/logs/local-review/<date>.log` regardless of this flag.
- `--base REF` — the base ref to compare against. See [Base ref and diff](#base-ref-and-diff).
- `--output-dir DIR` — the output root. See [Output layout](#output-layout).
- `--force` — ignore earlier results for this head commit and run every pass again. See [Re-runs](#re-runs).
- `--address` — after the review phase, address every open finding. See [Address phase and finding curation](#address-phase-and-finding-curation).
- `--skip-review` — only valid with `--address`. Do not run the review phase. Address the findings of an earlier review instead.
- `--review-dir DIR` — only valid with `--address --skip-review`. Address this review directory instead of choosing one.

`--skip-review` without `--address`, `--review-dir` without `--address`, and `--review-dir` without `--skip-review` are usage errors. They exit with code 2 before anything runs.

`repo.name` is optional for this command, because it does not need a GitHub repository. See [Configuration](../configuration.md).

## What it does

1. Acquires the same exclusive file lock as the other commands, keyed on the resolved `repo.working_dir` path (see [Shared behavior](index.md#shared-behavior)). A second run against the same working directory exits with an error.
2. Resolves the output root and refuses to continue if it is inside `repo.working_dir` (see [Security](#security)).
3. Checks the git preconditions. Each failure exits non-zero with a message on stderr:
    - `repo.working_dir` is the top level of a git repository.
    - `HEAD` is on a branch, not detached.
    - There are no uncommitted changes to tracked files. Untracked files are ignored. Uncommitted changes are not reviewed, so commit or stash them first.
    - The base ref resolves (see [Base ref and diff](#base-ref-and-diff)).
4. If the branch has no commits beyond the base, it prints `Nothing to review: <branch> has no commits beyond <base ref>` and exits 0.
5. Loads the prompt templates `local-review-file.md`, `local-review-summary.md`, `local-review-design.md`, `local-review-test-layers.md` and `local-review-conventions.md` from `harness.knowledge_dir/pr-review/`. It also loads the optional `harness.review_knowledge_file`, which the tool adds to every prompt as an "Additional Review Guide" section.
6. For each changed file that is not yet `done`, builds a prompt from the file diff. If the file is new or the diff touches 75% or more of it, uses the whole file instead. The prompt also holds a description of the change (the branch commits) and any matching vibe-heal static-analysis context. It runs the backend once. The backend writes its findings to `files/<changed file path>.md`.
7. Runs one summary pass, then one design pass, unless each is already `done`. The design pass gets the diffs of all changed files in one prompt. Just before the design pass, a test-layer pass runs as its own backend call (see [Test Layers](#test-layers-within-the-design-review)). The summary pass runs even if some file passes failed. If any file pass failed, the tool records the summary as `failed`, so it runs again next time together with the failed files.
8. Runs one convention pass after the design pass (see [Convention pass](#convention-pass)).
9. After each pass, it rewrites `manifest.json`. After the last pass, it writes `index.md`.
10. Checks after every backend call that the backend did not change the repository (see [Security](#security)).
11. With `--address`, runs the address phase after the review phase (or instead of it, with `--skip-review`). See [Address phase and finding curation](#address-phase-and-finding-curation).

The command prints the base ref and merge base, the head commit, the review directory, and the status of each pass (`per-file: N/M done`, `summary`, `design`, and `conventions` once it has run). With `--address` it also prints the review directory it addresses, how many findings are open, and a one-line summary of the outcomes.

With `--skip-review`, the command skips the checks on the review prompt templates and the "nothing to review" check. Only the git checks, the output directory check, and the address template check apply.

## Base ref and diff

The base ref is the first of these that exists:

1. `--base`
2. `[local_review].base`
3. `[repo].base_branch`, a short name tried as `origin/<name>` first, then `<name>`
4. `refs/remotes/origin/HEAD`, if it is present locally
5. `main` (the final fallback)

If `--base`, `[local_review].base` or `[repo].base_branch` is set and does not resolve, the command fails. It does not fall back to the next item.

The merge base is `git merge-base <base ref> HEAD`. The review diff is `git diff <merge base> HEAD`. The command does not fetch from the network.

## Output layout

The output root is the first of these:

1. `--output-dir`
2. `[local_review].output_dir`
3. `~/.local/share/dotharness/reviews`

The review directory is:

```
<output_root>/<repo_slug>/<branch>/<head_sha>/
```

A `/` in the branch name stays a directory separator. `repo_slug` comes from `repo.name`. When `repo.name` is absent, `repo_slug` is the working directory name plus a short hash of its path (see [Configuration](../configuration.md)).

The review directory contains:

| Path | Content |
|---|---|
| `files/<changed file path>.md` | Findings for one changed file. The file reads `No P0/P1 findings.` when there are none. |
| `summary.md` | Overall summary of the change. |
| `design.md` | Design and architecture review of the whole change. |
| `conventions.md` | Findings of the convention pass. Only written when the pass runs. |
| `test-layers.md` | Transient. Written by the test-layer pass and deleted after its findings are merged into `design.md`. |
| `manifest.json` | Base ref, merge base, head commit, and the status of each pass (`done` or `failed`). The `conventions` key exists only when the pass has run. |
| `index.md` | Human-readable overview with links to the other files. |

## Test Layers within the design review

Local review also checks whether a test at a higher layer (component or integration) re-asserts a case that a logic-layer test already covers. The check is one extra backend call that runs immediately before the design pass. It uses `local-review-test-layers.md` and reports P1 findings only. The per-file prompt (`local-review-file.md`) also has one line that catches obvious cases in a single file.

- The pass appends the findings to `design.md` under a `## Test Layers` subsection, in the same finding-block format as the design findings, and gives them `design-` IDs. They appear in the address phase with the design findings. When there is nothing to report, the tool omits the subsection.
- The pass runs only when `[test_layer_review].enabled` is true (the default) and the changed files include both a test file and a non-test file. Otherwise there is no backend call.
- It is best effort. The tool logs a failed or timed-out test-layer call, and the design pass runs anyway. The pass has no entry of its own in `manifest.json`, so older manifests keep working. It runs again only when the design pass runs again.

## Convention pass

After the design pass, one more backend call checks the change against the repository's own convention documents and looks for existing code the change should have reused. It uses `local-review-conventions.md`.

- It is its own pass. It has its own manifest key (`conventions`), its own output file (`conventions.md`) and its own `done` or `failed` status. It is never merged into `design.md`. Its findings get `conventions-` IDs.
- The tool reads the convention docs from the merge base commit, never from your working tree, so a change in the branch cannot edit its own rules. The docs are `AGENTS.md` and the markdown files it links to (one level), or one fallback file when there is no `AGENTS.md`, plus the paths in `[repo].extra_convention_docs`. The tool cuts them to fit `[convention_docs].max_chars`.
- It runs only when `[convention_docs].enabled` is true (the default) and at least one convention doc is found. Otherwise there is no backend call, and nothing is recorded in the manifest. A doc added later is included on the next run.
- A reuse finding must cite an existing path. A convention finding must quote the doc path and the matched rule text. A finding without its evidence is not written.
- It is the only pass that may report P2 findings (a smaller deviation worth fixing). The file, design and test-layer passes still allow only P0 and P1 (the test-layer pass only P1). The address phase stamps and addresses a P2 finding exactly like a P0 or P1 finding.
- A failed convention pass is recorded as `failed`, makes the run exit 1 (like the design pass), and runs again on the next run.

## Finding format

Each finding is a block in a `files/*.md` file, in `design.md` or in `conventions.md`. A block starts with a heading at column 0 and ends at the next column-0 `##` heading or at the end of the file:

```markdown
## Finding: <short title>
- severity: P0 | P1 | P2 (P2 only in conventions.md)
- file: <path relative to the repo root>
- line: <number; 1 if unknown>
- status: open

Free text that explains the problem and the fix.
```

After the backend finishes, the tool adds one more line to each block:

```markdown
- id: <pass>-<8 hex>
```

`<pass>` is `file`, `design` or `conventions`. The eight hex characters come from a hash of the block text, so the ID stays the same on later runs. The tool never changes an existing `id`. Summary files get no IDs.

Status values:

| Status | Meaning |
|---|---|
| `open` | A new finding. This is the only status the backend writes. |
| `wontfix` | Set by you, to exclude the finding. |
| `fixed` | Set by the address phase when the finding is fixed. |
| `declined` | Set by the address phase when the finding is not fixed. |

You curate findings by editing the `status` line or by deleting the whole block. A deleted block no longer exists, and nothing brings it back unless you re-run the pass with `--force`.

## Re-runs

A pass is `done` only when both of these are true:

- The backend exited 0 without timing out.
- For the summary, design and convention passes, the output file exists and is not empty.

A file pass that exits 0 without writing a file is `done`, and the tool writes `No P0/P1 findings.` for it.

If you run the command again for the same head commit, `done` passes are skipped, and only `failed` or missing passes run. `--force` ignores the manifest and runs every pass again. It overwrites the output files, including any status you edited by hand.

A new commit gives a new head commit, so the command gets a new review directory. The tool never deletes old review directories.

To delete all reviews of this repo, run:
```
pr_review state reset local-review [--config PATH] [--yes]
```
This deletes `<output_root>/<repo_slug>/` after you confirm. `--yes` skips the confirmation. If the directory does not exist, the command says so and exits 0.

## Configuration

Only these `.harness.toml` fields affect this command. See [Configuration](../configuration.md) for the full schema.

| Field | Used for |
|---|---|
| `[local_review].base` | Default base ref |
| `[repo].base_branch` | Base branch, used after `--base` and `[local_review].base` |
| `[local_review].output_dir` | Default output root |
| `harness.backend` | Which AI backend (`opencode`, `claude` or `pi`) runs the passes |
| `harness.backend_timeout_seconds` | Timeout for each backend invocation |
| `harness.knowledge_dir` | Must contain `pr-review/local-review-file.md`, `pr-review/local-review-summary.md`, `pr-review/local-review-design.md`, `pr-review/local-review-test-layers.md` and `pr-review/local-review-conventions.md`. With `--address` it must also contain `pr-review/local-address-finding.md`. With `--skip-review` the review templates are not needed |
| `[convention_docs].enabled` / `max_chars` | Turns the convention pass on or off (default on) and caps the size of the convention text |
| `[repo].extra_convention_docs` | Extra convention doc paths for the convention pass |
| `[test_layer_review].enabled` | Turns the test-layer pass on or off (default on). Off means no extra backend call |
| `harness.review_knowledge_file` | Optional extra guidance added to every prompt, if the path exists |
| `harness.path_prepend` / `harness.env` | Extra `PATH` entries and env vars for git and the backend |
| `repo.working_dir` | The git checkout to review. Its resolved path is also the basis of the lock key |
| `repo.name` | Optional. Used only for the `repo_slug` and context text |
| `repo.subdir[].path` | Used to find a matching vibe-heal `review.md` as static-analysis context |

`harness.gh_token_cmd` is not used.

## Cost

Backend invocations per run:

- One per changed file that is not yet `done`.
- One for the summary, if it is not `done`.
- One for the test-layer pass, if the design review is not `done`, `[test_layer_review].enabled` is true, and the changes include both a test file and a non-test file.
- One for the design review, if it is not `done`.
- One for the convention pass, if it is not `done`, `[convention_docs].enabled` is true and a convention doc is found.

With `--address`, add one backend call for each `open` finding. There are no other backend calls. A re-run for the same head commit only repeats failed passes. A file that keeps failing makes every re-run send that file again, plus the summary, which always re-runs after a file failure. With an expensive backend, a large change, and a file that keeps failing, this can approach twice the normal cost. Set `harness.backend_timeout_seconds` conservatively. Check `~/.local/share/dotharness/logs/local-review/` for timeout patterns.

The address phase retries nothing by itself. A finding that ends `failed` keeps `status: open`, so the next `--address` run sends it again and pays for it again. If a finding keeps failing, set its status to `wontfix` yourself (see [Address phase and finding curation](#address-phase-and-finding-curation)). `harness.backend_timeout_seconds` applies to each address call too.

## Security

The backend runs with unrestricted shell access in `repo.working_dir`. For `claude`, the tool passes `--dangerously-skip-permissions`. The backend can run any command and read or write any file in the checkout, including `.git/`. See [Security in `self-review`](self-review.md#security) for the backend mitigations that also apply here.

- **Mutation guard.** After every backend call, the tool checks that `HEAD` did not move and that no tracked file changed. Untracked files are ignored. If the check fails, the tool marks that pass `failed`, no further passes run, and the command exits non-zero. The message names what changed. The guard detects changes. It does not undo them. Inspect the repository and restore it yourself.
- **The address phase edits your branch.** With `--address`, the backend can create commits on your checked-out branch. The tool never pushes, but the commits are real and stay in your history until you remove them. Review them (`git log`, `git show`) before you push.
- **Address checks detect changes. They do not undo them.** After every backend call in the address phase, the tool checks that the old `HEAD` is still an ancestor of the new `HEAD` (so history was not rewritten). It also checks that the branch did not change and that no tracked file has uncommitted changes. If a check fails, the tool marks the finding `failed`, the phase stops, and the command exits non-zero. The tool resets and repairs nothing. Inspect the repository and restore it yourself.
- **No `GITHUB_TOKEN`.** The tool does not export `GITHUB_TOKEN` to the backend. This is a smaller exposure than `self-review`. The backend can still reach the network if the host allows it.
- **Output outside the repo.** The command refuses an output directory inside `repo.working_dir` (including the directory itself). This keeps review files out of your working tree and out of the guard check.

## Exit codes

| Code | Meaning |
|---|---|
| `0` | All passes are `done`, or there is nothing to review. With `--address`, no finding failed, was unparseable, or stopped the phase |
| `1` | A precondition failed, a pass ended `failed`, the mutation guard tripped, no review directory could be chosen for `--address`, or the address phase had a failed or unparseable finding or stopped early |
| `2` | A usage error, such as `--skip-review` without `--address` |

## Scheduling

`local-review` is not part of `pr_review run all`. To run it on a schedule, use:

```
pr_review schedule install local-review --every <duration> [--config PATH] [--scheduler cron|launchd]
```

`pr_review schedule install` and `uninstall` still load the config with `repo.name` required. To schedule `local-review`, set `repo.name` in the config (any identifier works). The scheduled run does not use it for GitHub.

## Address phase and finding curation

`--address` asks the backend to address each `open` finding, one finding at a time. The tool does not trust what the backend says. It checks the result with git before it records anything.

Examples:

```
# Review, then address the findings of this review
pr_review run local-review --address

# Edit the findings first, then address the latest earlier review without reviewing again
pr_review run local-review --address --skip-review

# Address one specific earlier review
pr_review run local-review --address --skip-review --review-dir ~/.local/share/dotharness/reviews/<repo_slug>/<branch>/<head_sha>
```

### Which review is addressed

- With `--address` alone, the review phase runs first (or is skipped for `done` passes, as usual). The address phase then uses the review directory for the current head commit.
- With `--address --skip-review`, the review phase does not run. The tool picks the review directory of the same branch whose head commit is `HEAD` or an ancestor of `HEAD`. It chooses the one with the newest committer date. If two directories have the same date, the one with the newer `manifest.json` modification time wins. If there is none, the command exits with an error that tells you to run `local-review` first.
- With `--review-dir DIR`, the tool uses that directory. It must contain a `manifest.json` for the same branch, and its head commit must be `HEAD` or an ancestor of `HEAD`. Otherwise the command exits with an error.

The tool reads only the passes marked `done` in the manifest. If some review passes failed, the address phase still runs on the passes that are `done`, and the command exits non-zero at the end.

### Curating findings

The address phase acts only on findings with `status: open`. Before you run it, you can open the review files and edit them:

| Status | What the address phase does |
|---|---|
| `open` | Sends the finding to the backend. |
| `wontfix` | Skips it. Use this for findings you reject. |
| `fixed` | Skips it. The address phase sets this and adds a `- commit: <sha>` line. |
| `declined` | Skips it. The address phase sets this when the backend decided that the finding does not need a change. |

To drop a finding, set `status: wontfix` or delete the whole block. Do not change the `id` line. A block with a missing or invalid field, or with no `id`, cannot be used. The tool counts it as unparseable, ignores it, and exits non-zero at the end.

The tool addresses findings in this order: the per-file findings, by file path and then by line, then the design findings in file order, then the convention findings.

### What happens for each finding

1. The tool checks that you are still on the branch that was reviewed and that no tracked file has uncommitted changes. Untracked files are ignored. If the check fails, the tool marks the finding `failed` and the phase stops.
2. It records the current `HEAD` and runs the backend once. The prompt contains:
    - the instructions from `local-address-finding.md`
    - the finding, its file, and its line
    - the diff of that file against the merge base
    - any matching vibe-heal context
    - the path where the backend must write its resolution
3. The backend writes a resolution file, `<review dir>/resolutions/<finding id>.md`. Its first line must be `decision: fixed` or `decision: declined`. The tool deletes any old resolution file for the finding before the call.
4. The tool compares the decision with git:

| Decision | What git must show | Result |
|---|---|---|
| `fixed` | Exactly one new commit on top of the recorded `HEAD` (not a merge commit) and no uncommitted changes to tracked files | The finding gets `status: fixed` and a `- commit: <sha>` line |
| `declined` | `HEAD` did not move and no uncommitted changes to tracked files | The finding gets `status: declined` |
| Anything else | A missing, empty or malformed resolution file, a backend error or timeout, no commit or two commits for `fixed`, or a commit for `declined` | The finding is `failed` and keeps `status: open` |

A `failed` finding is not a status in the file. It appears only in the summary line.

### Stopping the phase

After every backend call, the tool also checks that the recorded `HEAD` is still an ancestor of the new `HEAD`, that you are still on the same branch, and that no tracked file has uncommitted changes. If any check fails, the tool marks the finding `failed`, makes no further backend call, and the command exits non-zero. The tool does not try the remaining findings. They count as "skipped (not open)" in the summary line. The tool does not reset or repair anything. See [Security](#security).

### Commit messages

The backend writes the commit. The runner does not rewrite or check the message. The instructions in `local-address-finding.md` tell the backend to use this format:

```
fix: address review finding <id> [on <path/to/file.ext>]

- <brief description of what was changed>

Ref: local-review finding <id> (reviewed at <head sha of the review, 12 chars>)
```

The instructions tell the backend to create a new commit on top of `HEAD`, to stage only the files it changed, and never to amend, rebase, reset, push or use `--no-verify`. If pre-commit hooks in your repository fail, the commit does not happen and the finding is `failed`.

### Output and exit code

The last line of the phase is:

```
findings: 3 fixed, 1 declined, 1 failed, 2 skipped (not open), 0 unparseable
```

`skipped (not open)` counts findings with a status other than `open`, plus any open findings that were not tried because the phase stopped early. The exit code is `0` only if nothing failed, no block was unparseable and the phase did not stop early.

### Re-runs

Only `open` findings are addressed again. A `fixed` or `declined` finding stays as it is. A `failed` finding keeps `status: open`, so `--address` tries it again on the next run. Each retry costs one backend call (see [Cost](#cost)).

`--force` re-runs the review passes and overwrites the review files. This replaces the statuses set by the address phase, and the tool logs a warning with the number of `fixed` and `declined` findings that are lost. The commits made by earlier address runs stay in your git history.

`pr_review state reset local-review` deletes the whole review output, including the resolution files. It does not touch your commits.
