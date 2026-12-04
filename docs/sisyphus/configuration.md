# Configuration

Each target repository declares its Sisyphus settings in a `.sisyphus.toml` file.
`sisyphus.config.load_config(path)` loads and validates the file. It fails with a `ConfigError` that names the section and key when the file has any of these problems:

- unknown keys
- unsupported kinds
- a missing `dir` for `file`
- wrong value types
- non-positive limits
- mixed trackers

## Path rule

The loader returns path values (`repo_dir`, `workspace_dir`, `brief_path_template`, `[source.work_item]` `dir`,
`digest.path_template`, `[archive]` `dir` and the `[knowledge]` paths) exactly as written.
Relative paths resolve against the invoking working directory, not the directory that holds the config file.
The loader never touches the filesystem for them. The one exception is `[archive] dir`, which commands resolve
against `[project].workspace_dir` (see [`[archive]`](#archive)). When validating `[refactor] pattern_set`, the loader lists the packaged `knowledge/patterns/`
through `stack.pattern_set_names()` (see [`[refactor]`](#refactor)). That is packaged data, not a user-supplied path value.

## Secrets

The file names a command (`token_cmd`) and never holds a secret. The loader does not run `token_cmd` and does
not read environment variables.

## Top-level keys

### `target_language`

| Key | Type | Default |
|---|---|---|
| `target_language` | string | `en` |

A top-level key: put it before the first `[table]` header. Values are `en` and `es` (lowercase ISO 639-1). The input is lowercased and stripped, so `" ES "` means `es`.
With `en`, or no key, every prompt and every `<stage>_prompt.md` is byte-identical to before.
With `es`, `launch` adds a Spanish directive to every prompt Sisyphus launches: each agent stage (`plan`, `build` and the others) and the presentation call.
Protected tokens (code, identifiers, file paths, shell commands, CLI flags, JSON keys, schema and heading markers the harness parses, URLs, quoted source text, commit messages and PR titles) stay unchanged.
The generated-by-an-automated-tool disclaimer on PR bodies stays English.

An invalid value (for example `fr`, an empty string or a non-string) is not an error. Sisyphus logs one warning and uses `en`:

```
Invalid target_language '<value>': must be one of 'en' or 'es'; falling back to 'en'
```

## Sections

Only `[project]` is required. Every other section is optional. An absent optional key is `None` unless a
default is listed.

### `[project]`

| Key | Type | Default |
|---|---|---|
| `repo_dir` | string | none |
| `workspace_dir` | string | none |
| `brief_path_template` | string | none |
| `base_branch` | string | none (the repository default branch, else `main`) |
| `code_host` | bool | absent (a code host is used) |

`base_branch` is the PR base branch, also the branch the intake clone starts from. Precedence: `sisyphus run --base <branch>`,
then `[project].base_branch`, then the repository default branch as the code host declares it. The final fallback is
`main`, used when the host cannot be read. A repository whose default branch is `main` and that does not set
this key behaves as before. A repository whose default is `develop` now gets `develop` with no configuration.

Set the key explicitly when the host default may not be your integration branch. The hazard is a stale
legacy `main` that is still the host default while the team works on another branch: Sisyphus would
target `main`. Set `base_branch` to the real branch. Also set it if you work on your own stacked branch (a branch whose PR targets
another unmerged branch).

The key is per tool. `pr_review` has `[repo].base_branch` and `vibe_heal` has `DOTHARNESS_BASE_BRANCH`. The keys are
not shared. For a repository that uses several tools, set the same short name (for example `develop`, not
`origin/develop`) in each. A mismatch is not detected.

`code_host = false` declares that the project has no code host. Sisyphus then builds no host client and
makes no code-host call. The open-PR stage and the pre-work PR step are skipped, with one digest line:
`no code host configured: pull request skipped`. An absent key or `true` keeps the host. The key needs a tracker that
does not live on the host (`kind = "linear"` or `"file"`). Using `kind = "host"` or `"github"`, or no
`[source.work_item]`, is a config error. A `[source.host]` table next to `code_host = false` is also a config
error, because it would configure a host that is never used. Pushing to `origin` still works as before: an `origin` that accepts pushes remains a precondition. See
[No code host](usage.md#no-code-host).

`sisyphus doctor` rejects an unsupported `<token>` in `brief_path_template` and checks that `workspace_dir` exists and is writable; see [`sisyphus doctor`](usage.md#sisyphus-doctor).

In `brief_path_template`, `<item-id>` is the folded stem of the work-item reference: the reference is
ASCII-lower-cased and escaped, substituted as `template.replace("<item-id>", encode_item(item))`. For example
`#147` gives `_23147` and the mixed-case `ENG-12` gives `eng-12`, so the brief is `<workspace_dir>/eng-12.brief.md`
with the template above. References that differ only in ASCII case (`ENG-12` and `eng-12`) are one work item.

### `[source.work_item]`

Declares the single tracker. Exactly one tracker is allowed.

| Key | Type | Default |
|---|---|---|
| `kind` | string, `linear`, `host` (the host-backed tracker), `github` (alias of `host`) or `file` | none |
| `instruction` | string | none |
| `assignee` | string | none |
| `pick_state` | string (linear, or the producer for `file`) | none |
| `pick_label` | string, a label or tag (host, or the producer for `file`). For host, Sisyphus reads it to pick and writes it: it removes the label or tag when the item settles | `sisyphus` when `kind = "host"` (or `"github"`), else none |
| `remove_label_when_settled` | bool, removes the label or tag when the item settles (host only, needs `pick_label`. Rejected for `linear`, ignored for `file`) | depends on the host: on for `kind = "host"` (or `"github"`) when the host can remove a label, off when it cannot, else none |
| `dir` | string (file only, required for `file`) | none |

A `[source.linear]`, `[source.github]` or `[source.file]` table is rejected (as "two trackers" when `[source.work_item]` is
also present). `[source.host]` is not a tracker table: it is the host options table and stays valid next to `[source.work_item]`. `pick_state` with `kind = "host"` (or `"github"`) and `pick_label` with `kind = "linear"` are rejected as
mixed-tracker keys. `kind = "file"` accepts both, because the producer prompt reads them.

For `kind = "file"`, `dir` is required and names the directory of ticket files (`<dir>/<ref>.md`). Sisyphus
expands `~` in it. Sisyphus itself ignores `assignee`, `pick_state` and `pick_label` for `file`. These are parameters of the producer prompt
(`knowledge/sisyphus/linear-feed-prompt.md`). The prompt reads them from this table to choose the Linear ticket to export.
The producer requires `assignee` and `pick_state`. `pick_label` is optional. `dir` is rejected for any other kind.

For a host-backed kind, intake fetches the ticket through the code host and writes `<workspace_dir>/tickets/<enc>.md`
before the agent runs. The brief is redrafted when the ticket changes (comments, body, labels, state). A fetch failure
leaves the item retryable (no checkpoint, no fallback to agent-side retrieval). Comments need the code host's
`Capability.DISCUSSION`. It is not checked at startup, and a code host without it fails the intake mid-run. `147` and
`#147` are the same item (canonical `#147`). `linear` stays agent-fetched through MCP. `dir` for `file` has no default
and must not be `<workspace_dir>/tickets`. If the workspace later switches to a host-backed kind, the `_23147.md`
stems would pass the file tracker's reference check and be listed. The code does not guard against this. The commands
that take a reference are `intake`, `resume` and `abandon`. `run` takes none.

For `kind = "host"` (or its alias `"github"`), Sisyphus both reads and writes `pick_label`. With `remove_label_when_settled` on (the
default when the host can remove a label), it removes the label from the issue when the item settles. The item settles when the finish trigger has opened the
draft PR, or when you run `sisyphus abandon #<number>`. The label is removed even if the draft PR gate failed.
That gate failure stays in the digest and the PR. A removal failure is a digest note (finish) or one stderr
line (abandon), never a stop and never a changed exit code. Re-queuing is a manual relabel. `resume --again` does not restore the label, and items settled earlier are not back-filled. Set `remove_label_when_settled = false` to
keep the label. If the code host cannot remove a label from a work item, an absent key means off and nothing is
attempted or reported. An explicit `true` there prints one startup warning and is treated as `false`. Merged or closed PRs still do not exclude an issue from the pick.

### `[source.host]`

| Key | Type | Default |
|---|---|---|
| `token_cmd` | string | none (`gh` uses its own authentication) |
| `name` | string, the name of a code host | none (the reference host) |
| `options` | table | `{}` |

`name` selects the code host. It must be a non-empty string. Without it, Sisyphus uses the reference host.
`options` holds the settings of that host and is passed to the host as given. `options` without `name` is a config error.
The loader checks only the types. It does not run `token_cmd`.

`token_cmd` runs once at startup, with no shell. Its stdout is the token. The reference host passes the token to
`gh` as `GH_TOKEN` only. When `token_cmd` is unset, no command runs and `gh`
uses its own authentication, as in earlier releases. If the command fails, the CLI stops with a `config error:` line (see
[Credentials and backends](usage.md#credentials-and-backends)). The host runs in `[project].repo_dir`.

#### Unsupported-capability policy

Sisyphus uses the `Repository`, `ChangeRequests` and `WorkItems` capabilities of the code host. A host may not
declare one of them. The table shows what Sisyphus does at each call site.

| Call site | Capability | Policy | Basis |
|---|---|---|---|
| `pick_items` candidate listing and linked/open-PR check (`host` kind, or its alias `github`) | WorkItems | stop | design (DEC-22) |
| Label removal (finish and `abandon`) | WorkItems | warn (digest note or one stderr line, never a stop) | design (DEC-22) |
| `find_pr`, `open_pr` in the open-PR stage | ChangeRequests | stop (a host error is a C8 stop). With `[project] code_host = false` the stage is skipped and no host call is made | inferred |
| `pr_state` in branch cleanup | ChangeRequests | degrade (a failed lookup keeps the branch with a note) | inferred |
| `status --check-prs` state lookup | ChangeRequests | warn (one `warning:` line to stderr, item shown) | inferred |
| default-branch lookup for intake | Repository | degrade (any failure returns `None`) | inferred |

For the first row, Sisyphus checks the capability at startup. With `kind = "host"` (or `"github"`) and no `WorkItems` capability,
the command stops before any host call with exit code 1. This message names the spelling you wrote: `config error: [source.work_item] kind =
"host" needs a code host with the WorkItems capability, which the configured host does not declare`.

#### Timeouts

The reference host applies the limits it declares: 30 seconds by default, and 10 seconds for the PR state lookup
and for label removal. Earlier, other Sisyphus calls to the code host CLI had a 3600-second limit. They now have 30 seconds.
This is a documented deviation from the design goal G1. A read timeout raises `CodeHostTimeoutError` with
`write=False`. A label removal timeout raises it with `write=True`.

`sisyphus doctor` bounds its own network-facing calls (`git ls-remote` against `origin` and the code host reads) at
10 seconds each, and a timeout there is a `WARN`. See [`sisyphus doctor`](usage.md#sisyphus-doctor).

### `[agent]`

| Key | Type | Default |
|---|---|---|
| `backend` | string, `claude`, `opencode` or `pi` | none (required whenever an agent phase runs) |
| `phases` | table of phase entries, one `[agent.phases.<key>]` table per phase | none |

`pi` runs `pi --print --no-session` (no permission system, so it can run any tool). The registered names are the single source of the accepted values. See "Adding a backend" in `docs/contributing.md`.

#### `[agent.phases]`

Optional. Each table under `[agent.phases]` overrides the backend, and optionally the model, for one phase.

The valid phase keys are:

- `intake`
- `plan`
- `prework`
- `build`
- `refactor`
- `presentation`
- `prework_vibe_heal`
- `refactor_vibe_heal`

An unknown phase key is a config error that lists the valid keys, for example
`[agent.phases]: unknown phase 'x'; valid phases: ...`.

A phase entry takes these keys. Any other key is a config error.

| Key | Type | Default |
|---|---|---|
| `backend` | string, `claude`, `opencode` or `pi` | the `[agent] backend` value |
| `model` | non-empty string | none (the backend default) |

An unknown backend name, and an empty or non-string `model`, are config errors.

- Fallback order: the phase entry `backend`, then `[agent] backend`. Sisyphus has no tool default.
- `[agent] backend` is still required whenever an agent phase runs, even if every phase sets its own `backend`. Phase
  entries only override it. If it is unset, the run fails with `config error: [agent] backend is not set`.
- A phase whose backend cannot run fails with an error that names the phase, the backend and the cause. It does not fall
  back to `[agent] backend`.
- `prework_vibe_heal` and `refactor_vibe_heal` take only `backend`. A `model` there is ignored with a warning.

```toml
[agent]
backend = "claude"

[agent.phases.plan]
backend = "opencode"
model = "<model>"

[agent.phases.build]
backend = "pi"

[agent.phases.prework_vibe_heal]
backend = "claude"
```

### `[limits]`

All values are positive integers.

| Key | Type | Default |
|---|---|---|
| `max_run_minutes` | integer | 180 |
| `max_tickets_per_run` | integer | 1 |
| `max_leaves_per_run` | integer | 32 |
| `presentation_timeout_minutes` | integer | 5 |

`presentation_timeout_minutes` is the time limit, in whole minutes, for the call that rewrites a checkpoint stop
message (see [`[presentation]`](#presentation)). It is separate from `max_run_minutes`.

### `[presentation]`

Optional.

| Key | Type | Default |
|---|---|---|
| `present_stops` | boolean | `true` |

By default Sisyphus rewrites a checkpoint stop message through the agent backend. `present_stops = false` turns
that off, and so does `--raw` on `run` and `resume` (for one invocation). With either set, Sisyphus makes no
call, writes no `.stopped.md` and shows the raw text. A `.stopped.md` left by an earlier invocation is still
shown by `status` and the digest.

### Ignored sections

The harness (pr-review) reads `[source.ci]` and `[merge]`. Sisyphus ignores them. They are accepted
in the file and have no effect.

### `[digest]`

| Key | Type | Default |
|---|---|---|
| `path_template` | string | `"<workspace_dir>/digest-<date>.md"` |

The supported placeholders are `<date>` and `<workspace_dir>`; `sisyphus doctor` fails on any other `<token>` (see [`sisyphus doctor`](usage.md#sisyphus-doctor)).

### `[knowledge]`

| Key | Type | Default |
|---|---|---|
| `sizing_file` | string | none |
| `conventions_path` | string | none |

### `[refactor]`

Optional.

| Key | Type | Default |
|---|---|---|
| `enabled` | bool | `true` |
| `pattern_set` | string | none |

- `enabled = false` records the `refactor` stage as skipped. It shows as `stages_skipped` in the digest. Setting
  `enabled = false` also skips the health step (the closing `vibe_heal cleanup-pr` pass, see [Usage](usage.md#health-step)). There is no
  separate key for it.
- The health step runs only when vibe_heal is configured. vibe_heal needs SonarQube and `sonar-scanner`. A large
  repository may need a longer scanner timeout: set `SCANNER_TIMEOUT_SECONDS` in the env file (the
  `.env.vibeheal.example` default is 300. Sisyphus does not check it).
- `pattern_set` names a directory under `knowledge/patterns/`. The packaged sets are `generic`, `fastapi` and
  `react`.
- An unknown `pattern_set` name is a `ConfigError` at load time. The message lists the valid names: the
  directories present under `knowledge/patterns/`, so the three packaged sets are the current ones, not a fixed
  list.
- With `pattern_set` set, all candidates (added or heavily modified source files) get that one set.
- The 50% modified-share threshold for existing files is a constant (`MODIFIED_SHARE_MIN` in `sisyphus/stack.py`),
  not a config key. There is no flag or gate for it.
- A `.sisyphus.toml` without `[refactor]` loads unchanged, with `enabled = true`.
- There is no per-run CLI override: the `[refactor]` config table is the only switch.

### `[build]`

Optional. This table is not part of `.sisyphus.toml`. The gate reads it from `.spec-prism-flow.toml` (default
`<repo_dir>/.spec-prism-flow.toml`. Each item works on its own copy). Sisyphus does not validate it at load time.
A malformed `build.commands` or `[[build.gate]]` entry is an error naming the file and key. It is raised the first time
the gate plan is built — the refactor or prework stage, when that stage has commits — and the open-PR stage validates
again before creating a PR.

| Key | Type | Default |
|---|---|---|
| `commands` | list of strings | none |
| `gate` | array of tables (`[[build.gate]]`) | none |

The gate plan runs in three places: the refactor stage (after each group's commits, and over the health step's
commits), the prework stage (once, when the pre-work branch has commits) and the open-PR stage (at HEAD). The gate plan covers
the *touched package directories*. A touched package
directory is the nearest ancestor of a changed file (starting at the file's own directory) that holds a package
marker: `Makefile`, `pyproject.toml`, `package.json`, `Cargo.toml` or `go.mod`. A changed file with no marked
ancestor below the root belongs to the repo root.

- `build.commands` is a list of non-empty strings. An empty list counts as absent. The commands run with the repo
  root as the working directory, in file order, and only when the root is a touched package directory (see "When
  the root counts as touched" below).
- Each `[[build.gate]]` entry has these keys. An unknown key is an error.
  - `run`: a non-empty string, the command.
  - `packages`: a non-empty list of repo-relative directories. An absolute path or a path with a `..` segment is an
    error. `packages = ["."]` means the repo root.
- An entry without `packages` applies to every touched directory, including the root when the root is touched.
- An entry with `packages` applies only when a touched directory equals one of the listed directories. Only
  equality counts: a listed parent does not match a touched subdirectory.
- Order. At the root: `build.commands` first, then the matching `[[build.gate]]` entries in file order. At every
  other touched directory: the matching entries only, in file order. Directories are visited in sorted path order.

```toml
[build]
commands = ["make check"]

[[build.gate]]
run = "pytest -q"
packages = ["services/api"]

[[build.gate]]
run = "npm test"
packages = ["web"]
```

#### When the root counts as touched

The root is among the touched package directories only when at least one of these holds:

- A changed file has no marked ancestor directory below the root. Examples: editing `README.md`, or editing
  `docs/x.md` when `docs/` holds no package marker.
- The root itself holds a package marker and is the nearest marked ancestor of a changed file.

The root is not touched when every changed file sits under a marked subdirectory. Example: only
`services/api/handler.py` changed and `services/api/` holds `pyproject.toml`. Then `build.commands` does not run,
even if the root holds a `Makefile`. The directory names here are illustrations.

#### Migration

`build.commands` is no longer per-directory. It used to run in every touched package directory. It now runs at the
repo root only, and only when the root is touched. Per-directory commands belong in `[[build.gate]]`.

Before:

```toml
[build]
commands = ["make check"]
```

After:

```toml
[[build.gate]]
run = "make check"
```

An entry without `packages` applies to every touched directory, so an entry without `packages` reproduces the old behaviour one-to-one. Add
`packages` to narrow an entry to some directories. Keep `build.commands` only for commands that belong at the root.

There is no `[build.dirs]` table and no config key that chooses where `build.commands` runs.

#### When the gate does not run

The gate adds a note `gate not run for PR #N: <reason>` to the digest, or `gate not run: <reason>` when there is no
PR number (no code host, or no PR). In the refactor and prework stages the note is prefixed with the stage label
instead: `refactor gate not run: <reason>` (also `health gate not run: <reason>` and `prework gate not run: <reason>`)
— there is no PR number yet. It writes no gate record, so the PR does not merge through
[`pr_review merge`](../pr_review/commands/merge.md). The reason is one of:

- `no build.commands in <spf>`: neither `build.commands` nor `[[build.gate]]` is configured. `<spf>` is the path of
  the item's `.spec-prism-flow.toml`.
- `no changed files to gate`: the branch has no changed files against its base.
- `no [[build.gate]] entry applies to the touched package directories`: `build.commands` is not configured, entries
  exist and none applies.
- `build.commands runs only at the repo root, which this change did not touch`: `build.commands` is configured, the
  root is not touched and the plan is empty. This is also the reason when `[[build.gate]]` entries exist but none
  applies to the touched directories.

#### When a command fails

- The first failing command is recorded and the remaining commands are skipped. The run sets `GATE_FAILED_KEY`
  (`"gate-failed"`) to 1 in the run record's retries and adds the note
  `gate command '<cmd>' failed in <dir> (exit N): <tail>`.
- In the open-PR stage the gate does not raise: the failure is recorded and the run completes. In the refactor and
  prework stages a failed gate stops at C5 (see the C5 row of the
  [stop table](usage.md#stopped-items-and-resume)).
- The gate record `{"head_sha": "<sha>"}` is written only when at least one command ran, all passed and a PR number
  exists.

### `[prework]`

Optional.

| Key | Type | Default |
|---|---|---|
| `enabled` | bool | `true` |

- `enabled = false` records the `prework` stage as skipped. It shows as `stages_skipped` in the digest.
- The stage cleans the existing source files that the leaf Scope sections name, on a `<item-branch>-prework` branch,
  and opens one draft pre-work PR the feature PR stacks on (see [Usage](usage.md#prework-stage)).
- It uses `vibe_heal` only when it is configured. Sisyphus looks for env files (`.env.vibeheal`, `env.vibeheal`,
  their `.*` variants, then `.env`) in the repository root and, when the caller supplies it, the directory of
  `.sisyphus.toml`, then for `env_file` entries under `[[repo.subdir]]` in `.harness.toml`, `harness.toml`,
  `.pr_review.toml` or `pr_review.toml` in the same places. When none is found it notes
  `prework: vibe_heal not configured` and runs the pattern pass alone. Nothing under `[prework]` configures the tool.
- The mere presence of such a file counts as "configured", including an unrelated plain `.env`. Sisyphus does not
  check that the file defines `SONARQUBE_URL`, `SONARQUBE_TOKEN` and `SONARQUBE_PROJECT_KEY`. If the file lacks them,
  the `vibe_heal` call fails and the stage stops at C5 on every run. Set `enabled = false` to avoid that, or remove
  or rename the file.
- The pattern pass uses `[refactor] pattern_set` when set.
- On resume the stage runs again from its start unless it completed: see "Prework stage" in [Usage](usage.md#prework-stage).
- An unknown key or a non-boolean `enabled` is a `ConfigError`. A `.sisyphus.toml` without `[prework]` loads unchanged,
  with `enabled = true`.
- There is no per-run CLI override: the `[prework]` config table is the only switch.

### `[archive]`

Optional.

| Key | Type | Default |
|---|---|---|
| `dir` | string | `archive` |

`sisyphus archive --config F` moves the files of settled items from `[project].workspace_dir` into the archive
directory (see [`sisyphus archive`](usage.md#sisyphus-archive)). A recorded gate failure does not keep an item from being moved. The layout is flat and keeps the original
names, for example `<archive>/_23147.json`, `<archive>/_23147.md` (the code host ticket file of a host-backed item) and
`<archive>/plan-147/`. The command refuses the item when a brief named `<enc>.md` has content that differs from that
ticket file. The directory is created on first use.

- A relative `dir` resolves against `[project].workspace_dir`, not the invoking working directory, so the
  default is `<workspace_dir>/archive`. This is an exception to the Path rule above. A relative `dir` needs
  `[project].workspace_dir`. Without it the command fails with a config error.
- An absolute `dir` is allowed and may be on another filesystem (the move is copy-then-delete).
- The archive directory must not equal or contain the workspace root. That is a config error.
- The loader checks only that `dir` is a string and returns it as written. It does not expand `~`, resolve it
  or touch the filesystem. Callers expand `~` and resolve the path, and check the rule above, when they use it.

## Minimal example

```toml
[project]
repo_dir = "."

[source.work_item]
kind = "github"

[limits]
max_tickets_per_run = 1
```
