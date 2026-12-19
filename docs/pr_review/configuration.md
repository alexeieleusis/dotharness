# Configuration: .harness.toml

Every `pr_review run <command>` subcommand loads a `.harness.toml` file from the
current directory by default. Override the path with `--config PATH` on the
`pr_review run` group, or pass a directory as the first argument to `pr_review init` / `pr_review validate`. See the [overview page](overview.md#quick-start) for
the quick-start commands to scaffold and check one.

The CLI name `pr_review` and the config file names (`.harness*.toml`, `.sisyphus*.toml`, `.env*`) differ on purpose.
The command was renamed when the tool moved into dotharness. Existing config files keep their names so they
continue to load unchanged. This page describes config files by name only.

This file holds per-repo settings and can contain sensitive values (a
`host_token_cmd`, arbitrary `env` entries, filesystem paths). It is **not
meant to be committed**. The template written by `pr_review init` starts with
the comment `# dotharness configuration — DO NOT COMMIT this file` and
recommends adding `.harness.toml` to your global gitignore rather than the
repo's.

- `pr_review init [DIRECTORY]` writes a template `.harness.toml` into `DIRECTORY`
  (default: current directory). It refuses to overwrite an existing file.
- `pr_review validate [DIRECTORY] [--config PATH]` loads `DIRECTORY/.harness.toml`
  (or the file at `--config PATH` if given), parses it, and runs a handful of
  environment checks (see [Validation](#validation) below). It exits `0` if
  all checks pass. Otherwise it exits `1` and prints each problem to stderr.

## Full schema

### Top-level keys

| Field | Type | Default | Description |
|---|---|---|---|
| `vibe_types_repo` | path | `<repo>/vendor/vibe-types` | Local checkout of `jpablo/vibe-types`. The shared knowledge-file resolver reads cited vibe-types files from it (`git show`, working tree) before any HTTP fetch, and `focused-review` uses it too. `~` is expanded. The key must appear before the first `[table]` header. When the default checkout cannot be located (installed package), the default is `~/.harness/vendor/vibe-types`. See [D-10](#d-10-vibe_types_repo-default-and-graceful-degradation). |
| `target_language` | string | `en` | Language of the prose the agent writes: `en` (English) or `es` (Spanish). Use the lowercase ISO 639-1 code. The value is trimmed and lowercased, so `" ES "` means `es`. Absent means `en`, and prompts are then unchanged. An invalid, empty or non-string value never fails the run: it logs one warning, `Invalid target_language '<value>': must be one of 'en' or 'es'; falling back to 'en'`, and uses `en`. The disclaimer stays in English. The key must appear before the first `[table]` header. |

### `[harness]`

| Field | Type | Default | Description |
|---|---|---|---|
| `backend` | string | `"opencode"` | Which coding-agent CLI to invoke. Must be one of the registered backends: `"opencode"`, `"claude"` or `"pi"`. Any other value raises `ConfigError: Invalid backend '<value>': must be 'claude', 'opencode' or 'pi'` at load time (the list is taken from the backend registry). `"opencode"` invokes `opencode run --standalone <instructions>`. `"claude"` invokes `claude --dangerously-skip-permissions --disable-slash-commands -p <instructions>`. `"pi"` invokes `pi --print --no-session -- <instructions>`. It keeps Pi's context-file loading on, so Pi reads the target repo's context files, and `repo.opencode_dir` does not apply to it. All run with `cwd` set to `repo.working_dir`. |
| `host_token_cmd` | string | absent | Command whose stdout is the host token. When absent, the reference host runs its default command `gh auth token` (`DEFAULT_TOKEN_CMD`). The reference host exports the token to the subprocesses it starts for the agent as `GITHUB_TOKEN` and `GH_TOKEN`. The key `gh_token_cmd` was removed: a config that still has it fails to load (see below). |
| `host` | string | absent | Name of the code host. Absent means `reference` (the built-in GitHub-compatible host). A name is resolved as the built-in `reference`, an installed entry point in the group `dotharness.code_hosts`, or a `module:attribute` path. |
| `[harness.host_options]` | table | `{}` (empty) | Options passed to the selected host. Their meaning is defined by the host. |
| `backend_timeout_seconds` | integer | `900` | Wall-clock timeout (seconds) for a single backend invocation before it is killed. |
| `knowledge_dir` | path | `"~/.harness/knowledge"` | Directory holding the review prompt templates and other knowledge files the runners read. `~` is expanded. When the key is not set and `~/.harness/knowledge` does not exist, the knowledge shipped inside the package is used (see [Path defaults when installed](#path-defaults-when-installed)). |
| `[harness.path_prepend]` | table (string → string) | `{}` (empty) | Keys map to directories. All of the *values* are joined with `:` and prepended to `PATH` for every subprocess harness spawns (backend CLI, `git`, `gh`, pre-commands, etc.). Keys are labels for readability (e.g. `java`, `node`). Only the values matter, and they are joined in the order they appear in the TOML table. |
| `[harness.env]` | table (string → string) | `{}` (empty) | Arbitrary `KEY = "value"` pairs merged into the environment of every subprocess harness spawns, overriding any inherited environment variable of the same name. |
| `review_knowledge_file` | path or unset | `None` | Optional path to a markdown file with extra review guidance. `~` is expanded. When unset, no extra file is loaded. |

### `[harness.phases.<phase>]`

Optional. Each table under `[harness.phases]` overrides the backend, and optionally the model, for one phase. Without
any phase table every runner uses `[harness] backend` and that backend's default model, as before.

The valid phase keys are:

- `review`
- `focused_review`
- `self_review`
- `address_comments`
- `ci_fix`
- `local_review`
- `quint_triage`, `quint_spec`, `quint_integrate` and `quint_report` (the four steps of the [quint review](#quint))

An unknown phase key is a `ConfigError` at load time that lists the valid keys. A phase entry takes these keys. Any
other key is a `ConfigError`.

| Key | Type | Default |
|---|---|---|
| `backend` | string, one of `"opencode"`, `"claude"` or `"pi"` | the `[harness] backend` value (default `"opencode"`) |
| `model` | non-empty string | none (the backend default) |

An unknown backend name, and an empty or non-string `model`, are `ConfigError`s. The valid backend names come from the
backend registry.

- Fallback order: the phase entry `backend`, then `[harness] backend`, then `"opencode"`.
- A phase whose backend binary is not found (on `harness.path_prepend` entries, then `PATH`) fails with an error that
  names the phase, the backend and the cause. It does not fall back to another backend.
- Each runner logs the resolved backend and model for its phase at INFO level. For `local-review` this check and log
  happen when each step's backend is built, not at runner start.
- A `model` set for a backend that has no model option is ignored with a warning.

```toml
[harness]
backend = "opencode"

[harness.phases.review]
backend = "claude"
model = "<model>"

[harness.phases.ci_fix]
backend = "pi"

[harness.phases.local_review]
model = "<model>"
```

#### Host selection and token command

The loader checks that `host` is a string, `host_options` is a table and `host_token_cmd` is a string. It does not run the token command and does not read the environment.

The effective token command is `host_token_cmd`, else the default of the selected host. The reference host's default is `gh auth token`.

**Removed key.** `harness.gh_token_cmd` no longer exists. The loader stops with `harness.gh_token_cmd was removed; use harness.host_token_cmd` and the command exits non-zero. Rename the key to `host_token_cmd` in each `.harness.toml`.

**Agent credentials.** The names of the credential variables come from the selected host. The reference host gives the agent both `GITHUB_TOKEN` and `GH_TOKEN`, and a non-empty value of either overrides an inherited variable of the same name.

**Startup failure.** An unknown host name, or a host that cannot load, stops `pr_review validate` with exit code 1. This is the same code as any other configuration error. The message names the key and its value, for example `code host setting host = "unknown-name": host is not found`. The message never holds the token or the token command.

**Deviation DEV-6.** The token command runs through `shlex.split` with a 30 s timeout and without a shell. A custom `host_token_cmd` that uses pipes, `$(...)` or variable expansion may stop working. Wrap such a command in a script and point the key at the script.

`pr_review validate` asks the host whether it is available (10 s, never raises) instead of looking for `gh` on `PATH`. For the reference host the error text is still `gh: binary not found on PATH`. The check for the backend binary stays.

### `[repo]`

| Field | Type | Default | Description |
|---|---|---|---|
| `name` | string | **required** (optional for `local-review`) | Repo identifier, typically `"org/repo"`. Loading fails with `ConfigError: repo.name is required` if missing or empty, except for `pr_review run local-review`, which does not need a GitHub repo and loads the config with `repo.name` optional (the loaded `repo.name` is then `""` and `repo.name_provided` is `false`). It is also used to derive `repo_slug` (`name` with `/` replaced by `-`) for state files and schedule labels. When `name` is absent (`local-review` only), `repo_slug` is the `working_dir` basename (characters outside `[a-zA-Z0-9._-]` replaced by `-`), then `-`, then the first 8 hex characters of the SHA-256 of the resolved `working_dir` path. |
| `working_dir` | path | **required** | Local filesystem checkout of the repo. Loading fails with `ConfigError: repo.working_dir is required` if missing or empty. `~` is expanded. |
| `opencode_dir` | path or unset | `None` | Optional directory passed to the `opencode` backend as `--dir` instead of the repo root. If set, it **must be inside `working_dir`**. The loader calls `opencode_dir.relative_to(working_dir)` and raises `ConfigError: repo.opencode_dir '<path>' must be inside repo.working_dir '<path>'` if `opencode_dir` is not a subpath. `~` is expanded before the check. |
| `base_branch` | string or unset | unset | A short branch name such as `base_branch = "develop"`, not `origin/develop` or `refs/heads/develop`. A value starting with `origin/` or `refs/` is a `ConfigError`. An empty value is the same as unset. When unset, the resolution chain applies. This is **the configured base branch**: the branch the harness treats as trunk for its own clone, baseline and intake work. See [Base branch resolution](commands/review-prs.md#base-branch-resolution) for the chain. Per-tool knobs are separate: this key is read by `pr_review` only (see [Per-tool knobs](#base-branch-per-tool)). |
| `extra_convention_docs` | list of strings | `[]` | Extra convention documents for the convention-doc pass, each a path relative to `working_dir`. Stored as given: not resolved, expanded or checked for existence at load time. A missing key and an empty list are the same and change nothing. A value that is not a list (including a bare string), or a list with a non-string element, raises `ConfigError` naming `repo.extra_convention_docs`. |

<a id="base-branch-per-tool"></a>
**`base_branch` is a per-tool knob.** `[repo].base_branch` is not shared with sisyphus or vibe_heal. See the [equivalence rule](commands/review-prs.md#base-branch-per-tool-knobs) in the `review-prs` page: for a repo used by several tools, set the same short name in each.

### `[[repo.subdir]]`

An array of tables describing sub-projects inside a monorepo. Each subdir can
be tied to its own `sonar-project.properties` file. That lets
`get_vibe_heal_context` look up a matching vibe_heal/SonarQube review
(`~/.vibe-heal/reviews/<sonar.projectKey>/<branch>/review.md`) and include it in
the review context for that part of the repo. Subdirs can also carry their own
pre-commands (e.g. `npm ci`, `mvn compile`), a coverage flag, and a timeout.
That is useful when different sub-projects need different setup before a
review or pre-commit step.

| Field | Type | Default | Description |
|---|---|---|---|
| `path` | string | **required** | Path of the sub-project, relative to `repo.working_dir` (e.g. `"."` for the repo root, or `"services/api"`). Loading fails with `ConfigError: repo.subdir[].path is required` if missing. |
| `pre_commands` | list | `[]` | Commands to run before processing this subdir. Each entry is either a plain string (shorthand for `{ cmd = "...", critical = false }`) or a table `{ cmd = "...", critical = true/false }`. See below for the two forms. |
| `coverage` | boolean | `false` | Whether this subdir participates in coverage collection. |
| `timeout` | integer | `300` | Timeout (seconds) for running this subdir's pre-commands. |
| `env_file` | string | unset | Optional vibe_heal env file for this subdir, passed to vibe_heal as `--env-file`. Relative paths resolve against `repo.working_dir`. `~` is expanded. The file may be outside the repo. Default: unset (vibe_heal's default lookup of `.env.vibeheal` or `.env` in the subdir cwd). With `--env-file`, vibe_heal's file beats process env vars, so `[harness.env]` `SONARQUBE_*` values no longer override a configured `env_file`. See "`env_file` notes" below for a project-key limitation. |

`pre_commands` entries may take either of two forms:

- **Plain string** — `"npm ci"` becomes `PreCommand(cmd="npm ci", critical=False)`.
- **Table** — `{ cmd = "npm ci", critical = true }` becomes `PreCommand(cmd="npm ci", critical=True)`. `critical` defaults to `false` if omitted from the table form too. A `critical` pre-command that fails is treated as fatal for that subdir. A non-critical pre-command that fails is not treated as fatal.

**`env_file` notes**

- **Precedence.** With `--env-file`, vibe_heal's file beats process env vars. Without it, env vars beat `.env.vibeheal`. So `[harness.env]` `SONARQUBE_*` values no longer override a configured `env_file`.
- **Project-key limitation.** With an `env_file`, vibe_heal's project key comes from that file. `get_vibe_heal_context` in `common.py` reads `~/.vibe-heal/reviews/<project_key>/<branch>/review.md`. `self-review` and `review-requested` use it. It takes the key from each subdir's `sonar-project.properties`. If the two differ, the Static Analysis context in those commands is silently empty. This is a known limitation. The harness does not reconcile the keys.
- **Validation.** A configured `env_file` that is not an existing regular file fails fast, before pre-commands: baseline and per-PR processing fail that subdir. Prune logs a warning and continues. `pr_review validate` does not check `env_file`. Its check list (`repo.working_dir`, `harness.knowledge_dir`) is unchanged.

### `[vibe_heal]`

| Field | Type | Default | Description |
|---|---|---|---|
| `enabled` | boolean | `false` | Turns on vibe_heal/SonarQube-style review integration. When enabled, `review-prs` invokes vibe_heal to produce per-PR reviews. Other runners can include matching review output (looked up via each subdir's `sonar-project.properties` → `sonar.projectKey`) in the review context. |
| `python` | string | `""` (unset) | Path to the Python interpreter used to invoke vibe_heal as `python -m dotharness.vibe_heal`. It must point at an interpreter that has dotharness installed. An interpreter from a separate, older vibe_heal virtualenv will not work. Only checked/required in practice when `enabled = true`. See [Path defaults when installed](#path-defaults-when-installed). |
| `authors` | string or list of strings | `"*"` | Which PR authors vibe_heal should apply to in `review-prs`'s batch mode. `"*"` means all authors. Otherwise it is a list of GitHub usernames. Ignored when `review-prs` is run with `--pr`. |
| `vibe_heal_timeout` | integer | `600` | Timeout (seconds) for the per-PR `vibe_heal review` run. |
| `vibe_heal_post_timeout` | integer | `120` | Timeout (seconds) for posting/finalizing vibe_heal output (e.g. writing results, comments) after the run itself completes. |
| `min_reanalysis_interval_hours` | number | `24.0` | Minimum time that must pass since a PR's last successful review before `review-prs`'s batch mode will re-analyze it. This applies even if the head SHA has changed (e.g. from rapid pushes). Ignored when `review-prs` is run with `--pr`. |
| `prune_projects_enabled` | boolean | `false` | Turns on a `vibe_heal prune-projects --yes` step, run in every `repo.subdir` at the start of every `review-prs` invocation, before baseline analysis. Deletes stale temp SonarQube projects (left behind by failed/interrupted vibe_heal runs) **without the CLI's confirmation prompt**. Off by default since it's a destructive, no-confirmation delete. Has no effect unless `vibe_heal.enabled` is also `true` and `repo.subdirs` is non-empty. `review-prs` checks both (with an early return) before this step runs. |
| `prune_older_than_minutes` | integer | `60` | Passed as `vibe_heal prune-projects --older-than`. Only temp projects with zero finished analyses that are older than this are eligible for deletion. Ignored if `prune_projects_enabled` is `false`. |
| `prune_projects_timeout` | integer | `120` | Timeout (seconds) for each subdir's `vibe_heal prune-projects` invocation. A timeout or failure is logged and does not block baseline analysis or PR review. |

### `[focused_review]`

| Field | Type | Default | Description |
|---|---|---|---|
| `enabled` | boolean | `false` | Turns on the `focused-review` command, including its resolve and minimize behavior for false-positive comments (see below). It is independent of `vibe_heal.enabled`. |
| `vibe_types_repo` | path | (see top-level key) | Deprecated here. Use the top-level `vibe_types_repo`. When the top-level key is absent, this value is still accepted and supplies it. When both are present, the top-level key wins. |

Enabling `focused_review.enabled` now also enables the resolve and minimize
behavior. When the backend judges a target comment a false positive, the harness first posts a reply.
The reply states that the finding is a false positive and ends with the `[focused-review-bot]` marker. It then resolves the review thread (`resolveReviewThread`). It then minimizes the root comment (`minimizeComment`, classifier `RESOLVED`). No new config field exists for this behavior,
so there is no separate opt-in or opt-out. The refactor-description reply path
is unchanged.

Risks of `focused_review.enabled`:

- R1: enabling `focused_review.enabled` also enables resolve and minimize. There is no separate opt-in or opt-out, and no config field for it.
- R2: the root comment is hidden even when humans have replied in the thread, so a human conversation may be hidden.
- R3: the comment body, the diff and the knowledge file are untrusted input. A crafted input could persuade the backend to judge a finding a false positive and hide a comment. This is accepted because the scope is limited to target comments (SonarQube inline comments citing a vibe-types knowledge file) and the action is reversible: unresolve the thread and unminimize the comment in the GitHub UI. Nothing is deleted.
- R4: if a hidden comment is recreated, the harness hides it again each time.
- V1: if the harness token lacks the permission to resolve or minimize, the feature has no effect. The two mutations were run directly with the `alexei-oscilar` token on a real PR comment and both succeeded, so the permission is available. The backend's end-to-end behavior (judging a finding and issuing the mutations itself) has not yet been observed. The result is recorded in the PR description of the change that introduced this behavior.

### `[address_comments]`

| Field | Type | Default | Description |
|---|---|---|---|
| `enabled` | boolean | `true` | Turns the `address-comments` command on. Set to `false` to disable this push-capable runner. |
| `trusted_commenters` | `"*"` or list of strings | `"*"` | Restricts which comment authors `address-comments` will act on at all. `"*"` (default) considers everyone. |
| `push_every_commits` | integer (>= 0) | `0` | Push after every N commits made in one PR pass. `0` turns the commit counter off. |
| `push_every_minutes` | integer (>= 0) | `60` | Push when the oldest unpushed commit has been ahead of the remote for at least N minutes (measured from when the runner first notices it after a comment finishes, or from the pass start if commits were already ahead). `0` turns the timer off. |
| `push_wait_for_ci` | boolean | `false` | Defer cadence pushes while CI is running. |
| `push_on_cancel` | boolean | `false` | Push local commits when the run is cancelled. |

The `[address_comments]` table rejects unknown keys: a typo or stale key now fails config load with
`address_comments.<key> is not a recognized key`. This is intentional, and it changes behavior for existing
configs: before this change the table ignored unknown keys and did not type-check `enabled`. Fix the config by removing the unknown key (or renaming it to a
documented one). `enabled`, `push_wait_for_ci` and `push_on_cancel` must be booleans, and `push_every_commits`
and `push_every_minutes` must be non-negative integers (booleans and strings are rejected).

Default change: with `push_every_minutes = 60`, a pass that runs longer than 60 minutes now pushes during the loop
instead of only at the end. Set `push_every_commits = 0` and `push_every_minutes = 0` to restore the old one-push-per-pass
behavior.

An inline comment thread carrying a `focused-review`-bot reply (marked
`[focused-review-bot]`) is addressed without any reaction or other human
approval. It is addressed as long as that reply is the last one in the thread
and the thread is neither resolved nor minimized. If the thread-state lookup
fails, marked threads are skipped (fail closed). No config flag changes this,
and there is no human approval gate, so to limit whose comments are acted on,
restrict `trusted_commenters` (the default `"*"` is permissive). The thread is
addressed using that reply's own content as the actual "comment to address"
(not the terse original finding it responded to). See
[`address-comments`](commands/address-comments.md#notes) for details.

A bot-authored PR-level (issue) comment is addressed when the current user's
login reacts to it with a rocket. It is addressed in the next run, and again
after each edit of that comment while the rocket stays. Removing the rocket
stops it. At most 10 rounds are run per rocket. Removing and re-adding the
rocket resets the count. The cap is a module constant
(`MAX_ROUNDS_PER_ROCKET`), not a setting, so there is no field for it in the
table above. A rocket does not override `trusted_commenters`: a bot that is
not in a non-empty `trusted_commenters` list is still blocked. Reading the
reactions is an optional signal: a host without it behaves as if no comment
had a rocket (see the `address_comments_reactions` row in the policy table
below). See [`address-comments`](commands/address-comments.md#rocket-path) for
details.

### `[auto_approve]`

Used by `pr_review run auto-approve` (and `pr_review run all`). Off by default.

| Field | Type | Default | Description |
|---|---|---|---|
| `enabled` | boolean | `false` | Turns the `auto-approve` command on. While `false`, the command does nothing and exits 0. |
| `viewed_max_lines` | integer | `75` | A file with fewer than this many modified lines (added + removed) is marked as viewed. |
| `approve_max_lines` | integer | `500` | A PR whose total modified lines are fewer than this is approved. |

The comparison is strictly less than, so a value of `0` never matches and disables that feature. Invalid values (a non-boolean `enabled`, or a negative or non-integer threshold) raise `ConfigError` naming the field. Like `max_diff_lines` in `[regret_review]`, `75` and `500` are round, conservative starting points pending real usage data. See [`auto-approve`](commands/auto-approve.md) for the full rules.

### `[ci_fix]`

Settings for the `ci-fix` runner. Off by default. Whether `ci-fix` joins `pr_review run all` is not decided here.

| Field | Type | Default | Description |
|---|---|---|---|
| `enabled` | boolean | `false` | Turns the `ci-fix` runner on. While `false`, the runner does nothing. |
| `max_fix_attempts` | integer | `3` | Maximum number of agent fix runs per PR. Must be a positive integer. |

Unknown keys and invalid values (a non-boolean `enabled`, or a zero, negative, boolean or non-integer `max_fix_attempts`) raise `ConfigError` naming the key.

### `[merge]`

Settings for the `merge` runner. Off by default: with `enabled = false` the runner does nothing and a run ends at an open PR.

| Field | Type | Default | Description |
|---|---|---|---|
| `enabled` | boolean | `false` | Turns the `merge` runner on. |
| `require_all_files_viewed` | boolean | `true` | Only merge a PR whose files have all been marked as viewed. |
| `max_changed_lines` | integer | `500` | Maximum total modified lines for a PR to be merged. Equal to the `[auto_approve]` `approve_max_lines` default, so merge is not more permissive than approve by default. Must be a positive integer. |

Unknown keys and invalid values (a non-boolean `enabled` or `require_all_files_viewed`, or a zero, negative, boolean or non-integer `max_changed_lines`) raise `ConfigError` naming the key.

No secrets belong in these sections. Credentials come from `host_token_cmd` (or the host's default).

### `[local_review]`

Optional. Used only by `pr_review run local-review`. All other commands ignore it. Both fields are optional, and an absent section behaves as if both were unset.

| Field | Type | Default | Description |
|---|---|---|---|
| `base` | string | unset | Default base ref for the review. Local-review base order: `--base` > `[local_review].base` > `[repo].base_branch` > `origin/HEAD` target > `main` (the final fallback). A `[repo].base_branch` value `<B>` is tried as `origin/<B>` first, then `<B>`. If neither resolves the command fails and does not fall through. Local-review stays offline: it never asks the code host for the default branch. See [Base branch resolution](commands/review-prs.md#base-branch-resolution). |
| `output_dir` | path | unset | Default output root. The built-in default is `~/.local/share/dotharness/reviews`. The `--output-dir` flag overrides this. The value is stored as written (`~` is not expanded at load time). |

```toml
[local_review]
# base = "main"
# output_dir = "~/reviews"
```

### `[regret_review]`

| Field | Type | Default | Description |
|---|---|---|---|
| `enabled` | boolean | `false` | Turns the `regret-review` pass on. Off by default — unlike the other commands, this is the one pass you must explicitly opt into. |
| `max_diff_lines` | integer | `50` | The bugfix-shaped threshold: a PR is skipped entirely when its diff (added + removed lines across all files) exceeds this size. `50` is a round, conservative starting point for "small fix" — pending real usage data. |
| `authors` | string or list of strings | `"*"` | Which PR authors the pass applies to. `"*"` means all authors. Otherwise it is a list of GitHub usernames. Applies to the **current** PR's author. The introducing PR's author is never filtered. The point is tracing *whoever's* old comment was ignored. |
| `regret_review_timeout` | integer | `300` | Per-PR wall-clock budget (seconds) for the pass's own git/`gh` calls (blame, commit→PR lookups, comment fetches), checked and decremented before each call. Does not bound the backend invocation itself, which uses `harness.backend_timeout_seconds` independently. |

### `[test_layer_review]`

| Field | Type | Default | Description |
|---|---|---|---|
| `enabled` | boolean | `true` | Runs the test-layer pass inside the design review step, as its own backend call just before the design backend call. It looks for integration-layer tests that re-assert cases a logic-layer test already covers, and makes no backend call when the changed files lack a test file or a non-test file. Its inline findings carry the design-review marker, and its summary appears in the `# Design Review` PR-level comment under a `## Test Layers` subheading (omitted when there is nothing to report). The pass has no marker or state of its own. Setting it to `false` skips the pass and its backend call. A non-boolean value raises `ConfigError`. |

```toml
[test_layer_review]
# enabled = true
```

### `[convention_docs]`

| Field | Type | Default | Description |
|---|---|---|---|
| `enabled` | boolean | `true` | Turns the convention-doc pass on or off. Defaults to `true` when the section or key is absent. A non-boolean value raises `ConfigError`. |
| `max_chars` | integer | `20000` | Cap on the total text injected across all convention docs, in characters (about 3000 tokens). It is not measured in bytes or tokens, and it is not per document. Must be a positive integer: a boolean, non-integer or value below 1 raises `ConfigError`. |

An unknown key in `[convention_docs]` raises `ConfigError`. Extra doc paths are named under `[repo]` with `extra_convention_docs`.

```toml
[convention_docs]
# enabled = true
# max_chars = 20000
```

### `[quint]`

The optional quint review is one extra review pass on a pull request. It asks an agent to write a small throwaway [Quint](https://github.com/informalsystems/quint) model of the changed code, checks the model with the `quint` tool, and posts the result as a PR comment. It is off by default.

With no `[quint]` section, or `enabled = false`, behavior, prompts and state are byte-identical to today: no new reads, state keys, backend calls or submodule sync.

The quint review runs at most twice per PR: a first run that does not complete posts a non-final comment and is retried once, and the second run always ends with the final comment. It is not re-run when new commits are pushed. `local-review` is unaffected.

| Field | Type | Default | Description |
|---|---|---|---|
| `enabled` | boolean | `false` | Turns the quint review on. |
| `paths` | list of strings | `[]` (empty) | Globs that select eligible PRs. A PR is eligible when a changed file matches one of them. An empty list makes every PR eligible. When no changed file matches, the pass makes no backend call and posts no comment. |
| `max_files` | integer | `50` | Most changed files the spec step writes a model for. |
| `quint_path` | string | absent | Path of the `quint` binary. Absent means `quint` is looked up on `PATH`. |
| `max_samples` | integer | `3000` | Samples per invariant for `quint run`. |
| `verify` | boolean | `true` | Also run `quint verify` on the invariants. The step is skipped when Java is not available. When it runs, the pass starts one `apalache-mc server` on a free local port and passes it to every `quint verify` with `--server-endpoint`. The server is stopped when the pass ends. If the server cannot be started (for example `apalache-mc` is missing or the port is taken), verify is recorded as `error` and the pass continues without a retry. |
| `verify_max_steps` | integer | `8` | Step bound for `quint verify`. |
| `keep` | boolean | `false` | Keep the temporary analysis directory after the pass, for debugging. |
| `budget_minutes` | integer | `600` | Wall-clock budget for the whole pass, in minutes. |
| `step_timeout_minutes` | integer | `20` | Wall-clock limit for each step, in minutes. It also sets the time limit of each backend call in the quint phases. |
| `max_steps` | integer | `25` | Depth (steps per trace) of the simulation with `quint run`. |
| `seed` | integer | `1` | Random seed for `quint run`. It is fixed so a run can be replayed. The seed of each check is recorded in the check list. |
| `simulate_timeout_seconds` | integer | `60` | Time limit, in seconds, of each `quint run` process. |
| `verify_timeout_seconds` | integer | `120` | Time limit, in seconds, of each `quint verify` process. |

The integer keys, including `max_steps`, `seed` and the two timeout keys, must be positive integers (so `seed = 0` is refused). Fractions are not accepted. A boolean, a non-integer or a value below 1 raises `ConfigError`. These also raise `ConfigError`:

- A non-boolean `enabled`, `verify` or `keep`.
- A `paths` that is not a list of strings.
- A `quint_path` that is not a string.
- A `[quint]` that is not a table.
- An unknown key in `[quint]`.

**Phase keys.** The four steps (triage, spec, integrate and report) each pick their backend and model like any other phase. Set them under `[harness.phases.<phase>]` with the keys `quint_triage`, `quint_spec`, `quint_integrate` and `quint_report`. A step with no entry uses `[harness] backend`. A step never falls back to another step's backend. The `[quint]` section has no backend field of its own. The integrate step was called `quint_consolidate` before. The old key is still accepted as a deprecated alias (a warning is logged and it maps to `quint_integrate`). Setting both is a `ConfigError`.

**Integration model.** Each modeled file gets its own spec module, analyzed on its own. When two or more modules typecheck, the integrate step may write one more model that imports them and states a cross-component invariant or observation. With one module, or when the agent finds no such property (it writes nothing, or its model declares no invariant or observation of its own), there is no integration model and only the modules are analyzed. Otherwise the integration model is analyzed last. Invariants are `val inv<Name>` definitions and observations are declared with the `observation` keyword.

**Availability.** When `enabled = true`, each pass first checks two things. The `quint` binary must be found and must be version 0.35.0 or later. The `vendor/quint` submodule must be synced. If a check fails, the pass is skipped with a log record and the PR is left unmarked, so the next cycle tries it again. Nothing is posted and no state changes.

**Marker.** A finished quint review carries the marker `<!-- dotharness-review-quint -->` in its PR comment. A PR that has the marker is done. Every inline comment ends with the same marker, but an inline comment does not mark the PR done. The marker is also on two other comments. A run that does not complete and has a retry left instead posts a non-final comment with the marker `<!-- dotharness-review-quint-incomplete -->`. It does not mark the PR done. One is the short comment the harness posts when the model still fails its checks after the repair attempts. The other is the comment posted when triage decides the PR is not worth modeling.

**Inline comments.** The report step posts an inline comment for each violation whose model has a valid `// @source: <path>:<ref>` annotation. Everything else stays in the general comment, which is always posted. See the [overview](overview.md) for the forms of `@source` and the rules. The report template now declares `host-post-inline-comment-cmd` as well as `host-post-comment-cmd`:

```
<!-- host-variables: host-post-inline-comment-cmd, host-post-comment-cmd -->
```

`host-post-inline-comment-cmd` is the command the agent runs to post one inline comment. The harness fills `{REPO}`, `{PR_NUMBER}` and `{COMMIT}` (the HEAD SHA). The agent fills `<PATH>` and `<N>` with the validated origin, and the body is appended. A command needs `{COMMIT}`, `<PATH>` and `<N>`, and each comment uses a single line. The reference host (`HOST_POST_INLINE_COMMENT_CMD` in `src/dotharness/code_host/reference.py`) is:

```
gh api repos/{REPO}/pulls/{PR_NUMBER}/comments -f commit_id="{COMMIT}" -f path="<PATH>" -F line=<N> -f body=
```

A host that does not define the variable gets no inline comments: with no inline command the harness gives the agent no validated origin, so everything goes in the general comment. As with the design and traceability passes, a host map that lacks the variable makes the report prompt fail to render (`PromptVariableError`), so a custom host must define it. A failed inline comment does not change the result of the pass.

**State key.** `quint_reviewed_prs` is a list of PR numbers in the `self_review` state file. Only `self-review` uses it. `review-requested` keeps no persisted state. For it, a PR is done when the marker is in its PR comments. It skips an unavailable Quint silently in each cycle. The key behaves as follows:

- It is written lazily, and only for a PR whose pass ended marked.
- `quint_attempts` maps a PR number to the number of non-final runs that `self-review` has made. It is also created lazily. The attempt count a run uses is the larger of this count and the number of non-final quint comments already on the PR, so runs by `self-review` and `review-requested` on the same repo are counted together. If the comments cannot be read, `self-review` uses the state count alone. `review-requested` counts comments only. A PR whose pass failed or was skipped as unavailable is not added, and is retried.
- It is not part of the state defaults. A repo that never enables the quint review never gets the key.
- Pruning of closed PRs touches it only when the key already exists in the file.

```toml
[quint]
# enabled = false
# paths = ["src/**/*.py"]
# max_files = 50
# quint_path = "/usr/local/bin/quint"
# max_samples = 3000
# verify = true
# verify_max_steps = 8
# keep = false
# budget_minutes = 600
# step_timeout_minutes = 20
# max_steps = 25
# seed = 1
# simulate_timeout_seconds = 60
# verify_timeout_seconds = 120

[harness.phases.quint_spec]
# backend = "claude"
# model = "<model>"
```

## Unsupported-capability policy

A code host declares which capabilities it supports. When a runner calls an operation of a capability the host does not
declare, the host raises `UnsupportedCapabilityError`. The error carries the capability name. Each runner site declares one
of three behaviors in the `UNSUPPORTED_CAPABILITY_POLICY` constant in `src/dotharness/pr_review/runners/common.py`:

- **degrade**: skip the operation silently and continue with reduced behavior.
- **warn**: log a warning naming the capability, continue, and fail open.
- **stop**: re-raise. The runner's top-level handler exits non-zero, with the code used today for an uncaught host error.

Only `UnsupportedCapabilityError` is handled. Any other host error follows the site's existing handling. A stop site never
swallows `UnsupportedCapabilityError` in a broad host-error handler. No log line written by the policy holds the token or
the token command. The reference host declares all six capabilities, so no policy fires with the default configuration.

| Site | Capability, operation | Policy |
|---|---|---|
| `merge` | `ChangeRequests.squash_merge` | stop |
| `merge` | `ChangeRequests.get` | stop |
| `auto_approve` | `ChangeRequests.approve` | stop |
| `auto_approve` | `ChangeRequests.reviews` | stop |
| `auto_approve` | `ChangeRequests.commits` | stop |
| `auto_approve_viewed` | `ChangeRequests.viewed_files` | degrade |
| `auto_approve_viewed` | `ChangeRequests.mark_viewed` | degrade |
| `ci_fix` | `Checks.*` | stop |
| `ci_checks_workflows` | `Checks.list_workflows` | degrade |
| `required_checks` | `Checks.list_checks` | stop |
| `reviewer_request` | `ChangeRequests.request_reviewer` | warn |
| `reviewer_request` | `ChangeRequests.get` | warn |
| `regret_review` | `ChangeRequests.find_by_commit` | stop |
| `traceability` | `WorkItems.get` | stop |
| `traceability` | `WorkItems.linked_work_items` | stop |
| `current_user` | `Session.current_user` | warn |
| `address_comments_reactions` | `Discussion.comment_reactions` | degrade |

Why: `merge`, `auto_approve` approval, `ci_fix`, required checks, regret review and traceability stop because a silent
degrade would change what `pr_review` posts or approves. One example is a false "no linked ticket" comment. Another is a gate that
reads all checks instead of required ones. Viewed state and the workflow listing are conveniences. Reviewer requests are
a best-effort side effect. The current user keeps the fail-open `""`. Comment reactions are an optional signal, so a host
without them behaves as if no comment had a reaction.

Any host call not listed above is **stop**. Examples are `ChangeRequests.list` in the review runners, and `Discussion` reads and writes
such as `post_comment` in regret review and `Discussion.comments` in idempotency checks.

## Path defaults when installed

Three settings depend on where files live once dotharness is installed as a package.

### D-2: `[vibe_heal] python` needs dotharness installed

`pr_review` starts vibe_heal as `<python> -m dotharness.vibe_heal`. The interpreter in `[vibe_heal] python` must
therefore have dotharness installed. `pr_review validate` only checks that the path exists, not that dotharness is
importable, so a wrong interpreter is found when `review-prs` runs, not at validation time.

### D-10: `vibe_types_repo` default and graceful degradation

The top-level `vibe_types_repo` defaults to `<repo>/vendor/vibe-types`. This is the vendored checkout found by walking up from
the installed source to the first directory containing `.git`. When that directory cannot be located (an installed
package), the default is `~/.harness/vendor/vibe-types`, so existing deployments keep working. The old location
`[focused_review] vibe_types_repo` is deprecated but still read when the top-level key is absent.

If the checkout is an empty submodule directory (no `.git` of its own), the git and working-tree steps are skipped and
the resolver falls back to HTTP for the pinned URL. If the checkout is missing, the file is missing, a git command
fails, or the HTTP fetch fails, the resolver returns nothing and logs a warning naming the comment and URL. The comment is
then processed as it would be without a knowledge file, and the PR run is never aborted. (`focused-review` skips such a
comment, as before.) Resolved content is capped at 50,000 bytes.

### D-7: `knowledge_dir` has a packaged fallback

`[harness] knowledge_dir` defaults to `~/.harness/knowledge` (prompt templates at `<knowledge_dir>/pr-review/*.md`).
When the key is not set and that directory does not exist, the knowledge shipped inside the package
(`src/dotharness/knowledge/`, found with `importlib.resources`) is used. A `knowledge_dir` set explicitly is used as
written and never falls back. `pr_review validate` reports it when the path does not exist. This is the only setting
with a packaged fallback. Note that the template written by `pr_review init` sets `knowledge_dir` explicitly, which opts
out of the fallback.

### Other installed-package notes

- Comments cache: `~/.harness/cache/pr-<n>-comments.json` holds the comments fetched for PR `<n>`. The location is
  unchanged from the original tool.
- Harness-repo guard: backend runs watch the dotharness source checkout's HEAD to catch a runaway backend that commits
  into it. When the package is installed outside a checkout (for example in `site-packages`) there is nothing to watch
  and this guard is skipped. The repo-identity check for the configured repository (`[repo] name`) always runs. See
  `docs/design/shared-async-layer.md`, "I-3 packaging-sensitive paths and repo guard".

## Full example

```toml
# dotharness configuration — DO NOT COMMIT this file
# Add .harness.toml to your global gitignore

# vibe_types_repo = "~/.harness/vendor/vibe-types"  # default: <repo>/vendor/vibe-types
# target_language = "en"   # "en" or "es". Absent means "en"

[harness]
backend = "opencode"               # "opencode", "claude" or "pi"
# host_token_cmd = "gh auth token"  # command printing the host token. Absent means the reference host default
# host = "reference"                # code host. Absent means "reference"
backend_timeout_seconds = 900

# [harness.host_options]
# (options passed to the selected host)

# [harness.path_prepend]
# java = "/Users/you/.sdkman/candidates/java/current/bin"
# node = "/Users/you/.nvm/versions/node/v22.20.0/bin"

# [harness.env]
# JAVA_HOME = "/Users/you/.sdkman/candidates/java/current"

# review_knowledge_file = "/path/to/review-guide.md"

[repo]
name = "org/repo"
working_dir = "/path/to/repo"
# opencode_dir must live inside working_dir if set
# opencode_dir = "/path/to/repo/apps/backend"
# base_branch = "develop"  # short name. Unset uses the resolution chain

[vibe_heal]
enabled = false
# python = "/path/to/dotharness/.venv/bin/python3"  # must have dotharness installed
# authors = "*"
# vibe_heal_timeout = 600
# vibe_heal_post_timeout = 120
# min_reanalysis_interval_hours = 24.0
# prune_projects_enabled = false
# prune_older_than_minutes = 60
# prune_projects_timeout = 120

[focused_review]
enabled = false

[address_comments]
# enabled = true
# trusted_commenters = "*"
# push_every_commits = 0
# push_every_minutes = 60
# push_wait_for_ci = false
# push_on_cancel = false

[auto_approve]
# enabled = false
# viewed_max_lines = 75
# approve_max_lines = 500

[ci_fix]
# enabled = false
# max_fix_attempts = 3

[merge]
# enabled = false
# require_all_files_viewed = true
# max_changed_lines = 500

[regret_review]
enabled = false
# max_diff_lines = 50
# authors = "*"
# regret_review_timeout = 300

# [quint]
# enabled = false
# paths = []
# max_files = 50
# max_samples = 3000
# verify = true
# verify_max_steps = 8
# keep = false
# budget_minutes = 600
# step_timeout_minutes = 120

# [[repo.subdir]]
# path = "."
# pre_commands = []
# coverage = false
# timeout = 300

# A fuller monorepo example for [[repo.subdir]] with both pre_commands forms:
# [[repo.subdir]]
# path = "services/api"
# pre_commands = [
#   "npm ci",
#   { cmd = "npm run build", critical = true },
# ]
# coverage = true
# timeout = 600
# env_file = "~/secrets/api.env.vibeheal"  # optional. May live outside the repo
```

## Validation

`pr_review validate` loads the config, then checks the following, accumulating
every error before exiting:

- `repo.working_dir` exists on disk.
- `harness.knowledge_dir` exists on disk.
- The binary of every backend a phase resolves to is on `PATH` (`opencode`,
  `claude` or `pi`, looked up from the backend registry), each distinct backend
  checked once. The tool-level `harness.backend` is checked only when some phase
  uses it. See [`[harness.phases.<phase>]`](#harnessphasesphase).
- `gh` is on `PATH`.
- If `vibe_heal.enabled` is `true` and `vibe_heal.python` is set, that path
  exists on disk.

Any parse-time problem (invalid `backend`, missing `repo.name`/`repo.working_dir`,
an `opencode_dir` outside `working_dir`) is reported immediately, and
`pr_review validate` exits `1` before these checks even run. If all checks pass,
it prints `Config valid: <repo.name> backend=<backend>` and exits `0`. When at
least one phase sets its own `backend`, the line ends with the configured phases
in the fixed phase order, for example
`Config valid: org/repo backend=opencode phases: review=claude ci_fix=pi`. A
phase with only a `model` does not change the output. If any check fails, it
prints each failure to stderr and exits `1`. A missing backend binary reads
`harness.backend: binary '<bin>' not found on PATH`, followed by
` (phase a, b)` when explicit phases share that backend. A backend used only by
explicit phases is reported as `harness.phases.<first phase>.backend: ...`.
