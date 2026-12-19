# Usage

`sisyphus` is a single-shot command line tool. One invocation reads one config, does one pass and exits.
There is no daemon, no loop and no scheduler installer. Run it from cron or launchd.

```
sisyphus run --config <file> [--base <branch>]
sisyphus intake <work-item-ref> --config <file>
sisyphus status [--all] [--check-prs] [<work-item-ref>] --config <file>
sisyphus resume <work-item-ref> --config <file> [--base <branch>]
sisyphus archive --config <file>
sisyphus doctor --config <file> [--base <branch>]
```

`resume` also continues an item that finished `intake` cleanly (see "`sisyphus intake`").

## `sisyphus run`

1. Loads the config (`.sisyphus.toml`, see [configuration](configuration.md)).
2. Takes the per-clone lock for `[project].repo_dir` without blocking, and holds it for the whole
   invocation (pick, every item, digest write). If another run holds it, exits 0
   quietly before doing anything else.
3. Auto-resumes stopped items whose blocker is cleared (see "Stopped items and resume"), oldest stop first.
   Items still waiting for you never stop the loop. They are listed under "Needs you" as "Awaiting you".
4. Picks as many new items as the tracker offers and Sisyphus has not started (no run record), up to the
   amount left of `[limits].max_tickets_per_run` (default 1. Resumed and new items share it):
   - Linear: assigned to `assignee`, in `pick_state`, in Linear's priority order (urgent first, no priority
     last).
   - Host (`kind = "host"`, alias `github`): open, assigned to `assignee`, labeled `pick_label` (default `sisyphus`), oldest first. An issue
     with an open linked PR, or one mentioned as `#N` in an open PR body, is skipped. Merged or closed PRs do
     not exclude an issue. Archived items (see "`sisyphus archive`") are excluded by the archive record check, not
     by PR state. Sisyphus removes `pick_label` from the issue when the item settles (the draft PR is
     open, or you abandon it) unless `remove_label_when_settled = false` or the code host cannot remove a label. See "Dead ends: `sisyphus abandon`" and
     the orchestrator doc. To queue the issue again, relabel it by hand: `resume --again` does not restore the
     label, and items settled before this behavior existed are not back-filled.
   - File: the `*.md` ticket files in `[source.work_item].dir`, in Linear priority order (1 to 4 first, none
     last), then oldest modification time first, then `ref`. No `assignee` is needed and no PR lookup runs. A file
     whose front matter is invalid (see "Ticket files and the producer") is skipped with a one-line note on
     stderr. Finished ticket files stay in place: they are skipped because the item has a run record, not
     because the file is removed.
5. Runs each item through the orchestrator (intake, plan, prework, build, refactor (which ends with a `vibe_heal cleanup-pr` pass, see [Health step](#health-step)), push, open PR) and
   stops at the first checkpoint (C1..C8). With `[project] code_host = false` the open-PR stage is skipped (see [No code host](#no-code-host)). Before starting each further item it checks `max_run_minutes`. Once the limit is exceeded, the run starts nothing else and notes it under "Limits hit" (exit 0).
   An item is finished when its draft PR is open: "draft PR open, handed to the human". Nothing runs after
   that. Sisyphus always creates the PR as a draft. The human validates it and marks it ready. `review-prs`,
   `auto-approve` and `ci-fix` skip drafts, so pr-review waits until the draft is marked ready. If
   pr-review is configured, self-review and vibe-heal analyze the draft in the meantime. If a non-draft open PR
   already exists for the branch, Sisyphus reuses it and neither converts nor edits it.
6. Writes one merged digest to `[digest].path_template`, which defaults to `<workspace_dir>/digest-<date>.md` when unset. It never overwrites an existing file: a second run
   on the same day writes `digest-<date>-2.md`, then `-3`, and so on.

When there is nothing to do, the run prints nothing and exits 0. When something ran, one line per item and the digest path go to
stdout.

`--base <branch>` is the PR base branch. Precedence: `--base`, then `[project].base_branch` in the config,
then the repository default branch as the code host declares it, then `main` (the final fallback, used when the
host cannot be read). The same base is where the intake clone starts. If none of `origin/<base>`, local `<base>`
and `origin/main` exists, the run stops at C8. The message names those candidates and which link
(`--base` flag, `[project].base_branch`, host default branch, final fallback) chose `<base>`.

If the host default may be a stale legacy `main` while work happens on another branch, set
`[project].base_branch` explicitly. `sisyphus resume` embeds the resolved base. The per-tool base keys
(`[project].base_branch`, pr_review `[repo].base_branch`, vibe_heal `DOTHARNESS_BASE_BRANCH`) are separate: set the
same short name in each tool you use on a repository. A mismatch is not detected.

The CLI takes the clone lock once, at the start of `run` and `intake`, and releases it when the invocation ends
(including on error). It calls the orchestrator with `lock_held=True`. The orchestrator does not lock again
(`flock` is not re-entrant). There is no unlocked window between the pick and the items, or between items.

### Credentials and backends

Credentials come only from the inherited environment and `[source.host].token_cmd` (no shell. Its stdout is
the token, passed to `gh` as `GH_TOKEN` only). Without `token_cmd`, `gh` uses its own authentication. Linear always reads its API key from `LINEAR_API_KEY` in the
environment. `token_cmd` is never sent to Linear. `gh` must be installed and able to reach the repository. The `file` kind needs no API key and makes no network
call to pick an item.

Sisyphus reaches the code host through the code-host interface (see
[`docs/design/code-host.md`](../design/code-host.md)). `[source.host].name` and `[source.host].options` select the
host (see [Configuration](configuration.md#sourcehost)). With no `name`, Sisyphus uses the reference host. A
command that builds the services (for example `run`) runs `token_cmd` once at startup, before any work. If it fails, the command
stops with exit code 1 and one of these messages (they never show the command line or the token):

- `config error: [source.host] token_cmd failed (exit N) or printed no token`
- `config error: [source.host] token_cmd failed to run (<Detail>)`, where `<Detail>` is `TimeoutExpired`,
  `OSError` or `ValueError`

If `name` is not a known host, the command stops with exit code 1 and
`config error: code host setting [source.host] name = "<value>": <reason>`.

Code-host calls have a 30 second limit. The calls that read a PR state or remove a label have a 10 second
limit. Sisyphus calls to the code host CLI used a 3600 second limit before. The shorter limit is a documented deviation from
that earlier value.

`[agent].backend` selects the agent command, run inside `repo_dir`:

| backend | command |
|---|---|
| `claude` | `claude -p <prompt> --dangerously-skip-permissions` |
| `opencode` | `opencode run <prompt>` |

The agent's working directory is the dedicated clone (see the safety rails), but that is not a
sandbox. `claude --dangerously-skip-permissions` can read and write anywhere the invoking user can, and Sisyphus
does not scrub the environment: the agent inherits the full environment of the `sisyphus` process, including
`LINEAR_API_KEY` or `GH_TOKEN` if they are exported there. (Sisyphus adds a token produced by `token_cmd` only to the
code host CLI calls Sisyphus makes itself, not to the agent command.) Intake feeds ticket and issue text to the agent, so
a prompt injection in that text could try to exfiltrate those credentials or push elsewhere. Mitigate it by:

- using a least-privilege token scoped to the one repository (and a Linear key limited to what is needed).
- running Sisyphus under a dedicated OS user or in a container, with nothing else of value reachable.
- preferring `token_cmd` over exporting tracker credentials in the environment, and keeping them out of the
  crontab/plist environment.

Calls to the real `claude`/`opencode`,
code host CLI, Linear and `git push` use subprocess and `urllib`. Tests cover these calls with fakes
only. They have not been exercised against the real services.

## `sisyphus intake`

Runs only the intake stage for one work item reference: the agent drafts the brief at the path from
`brief_path_template`. Prints `brief: <path>` and any open decisions (checkpoint C1). Needs
`[project].repo_dir`, `workspace_dir` and `brief_path_template`. Takes the same lock. Exits 0 quietly if held.

A clean finish (zero open decisions) leaves a parked record: a run record that is not abandoned, with stage `intake`,
`stage_status` `complete`, no checkpoint and no stop record. Intake then prints `next: sisyphus resume REF --config F`
after the `brief: <path>` line. With open decisions (checkpoint C1) it prints no `next:` line.

For a host-backed tracker (`kind = "host"` or `"github"`) intake fetches the ticket through the code host and writes it
to `<workspace_dir>/tickets/<enc>.md` before the agent runs. The agent reads that file and does not fetch the ticket
itself. The brief is redrafted when the ticket changes (comments, body, labels or state). A fetch failure leaves the
item retryable: no checkpoint is set and there is no fallback to agent-side retrieval. Comments need the code host's
`Capability.DISCUSSION`. It is not required at startup, but a code host without it fails the intake mid-run. Bare `147`
and `#147` are the same item, and the canonical form is `#147`. Linear stays agent-fetched through MCP. The
commands that take a work item reference are `intake`, `resume` and `abandon`. `run` takes no reference.

`sisyphus resume REF --config F` continues a parked record from the `plan` stage using the existing brief. It does not
re-run the intake agent and does not re-draft the brief, and completed stages are skipped. It does re-parse the brief
for blocking open decisions first: if any remain, the item stops at C1 as usual, otherwise it continues to `plan`.
`--reset-retries` is accepted on a parked record. A parked record also stays "waiting" until you continue or abandon
it: every `run` lists it under "Needs you" (see "Stopped items and resume").

### File names and case

File names under `workspace_dir` use `<enc>`, the encoded work-item reference (the folded stem
`encode_item(item)`), for example `#147` gives `_23147` and the mixed-case `ENG-12` gives `eng-12`. The
reference is lower-cased (ASCII only) first, so references that differ only in ASCII case are one work item and share
one record. The stored record keeps the original spelling.

**Upgrade precondition.** Records created under the old encoding (which escaped upper case, for example `ENG-12`
gave `_45_4e_47-12`) are not found after upgrading, so `is_started`, `resume`, `status` and `archive` will not see
them. Process or archive all existing items before upgrading. There is no warning and no migration command.

## Ticket files and the producer

With `kind = "file"` Sisyphus reads tickets from `<dir>/<ref>.md`. Each file is a front-matter block, then the
ticket body:

```markdown
---
ref: ENG-123
title: Rate-limit the export endpoint
url: https://linear.app/acme/issue/ENG-123
priority: 2
---

<description, acceptance criteria and relevant comments>
```

`ref` must equal the file-name stem and use only letters, digits, `.`, `_` and `-` (a name made only of dots is
rejected). `title`, `url` and `priority` (integer 0 to 4, 0 meaning none) are optional. A bad `priority` counts as
0 and a missing `title` becomes `ref`. The body is untrusted ticket content and is not parsed. An invalid
file (missing `---` line, missing `ref`, bad `ref`) is skipped and one line naming the file and the reason goes
to stderr. A missing or empty `dir` picks nothing. Finished ticket files stay in place.

### Producer: exporting Linear tickets

`knowledge/sisyphus/linear-feed-prompt.md` is a prompt that exports one Linear ticket into `dir`. Its only
parameter is `<config path>`. It reads `dir`, `assignee`, `pick_state` and the optional `pick_label` from
`[source.work_item]`. It lists matching tickets through the Linear MCP in priority order and takes the first one
with no file in `dir` yet. It writes `<dir>/<ref>.md` and stops. It never overwrites a file and only reads Linear. There
is no `sisyphus` subcommand for it. Run it with the agent CLI, with the parameter substituted:

```
claude -p "<prompt with <config path> replaced by /path/to/.sisyphus.toml>" --dangerously-skip-permissions
```

As for the backends above, `--dangerously-skip-permissions` grants the invoking user's full access, and Linear text
is untrusted input. Prerequisites: the Linear MCP connector is authorized for the user who runs it, and `dir`
exists and is writable from where the producer runs.

The producer is safe to repeat. A ticket Sisyphus finished stays in Linear status `pick_state`, but its file is
still present (never re-written) and it has a run record (never re-picked). If you delete a ticket file by hand,
the producer writes it again and Sisyphus still skips it because of the run record.

For host-backed trackers there are no ticket files in `[source.work_item].dir`: intake writes the code host ticket to
`<workspace_dir>/tickets/<enc>.md` (see "`sisyphus intake`"). `dir` is required for `file` and has no default. It must
not be `<workspace_dir>/tickets`. If it points there and the workspace later switches to a host-backed kind, the
`_23147.md` stems pass the file tracker's reference check and the file tracker would list them. This is a configuration
choice and the code does not guard against it.

## Stopped items and resume

When a run stops (a checkpoint C1..C8, or an unexpected error), Sisyphus writes a stop record next to the run
record, `<workspace_dir>/<item>.json.stopped.json`. It contains the stage, the checkpoint, the questions or
blocker, the exact action you must take, and the exact resume command. The digest's "Needs you" section shows it (question,
`Action:`, `Resume:`), and `sisyphus status` prints it. A stop or a resume never resets the run record's
retry counters.

**Restructured stop text.** The raw stop text of a checkpoint stop (C2..C8) is long. At the end of each `run` or
`resume`, Sisyphus makes one backend call for all items that stopped in that invocation and gets a clearer
rewrite of each. It writes the rewrite to `<workspace_dir>/<enc>.stopped.md` (`<enc>` is the encoded item ref, for
example `_23204`), next to the run record. The rewrite replaces the raw text in the terminal, the digest "Needs you"
entry (which names the stop record path), the `Awaiting you.` entries of items still waiting, and `sisyphus status`
(which prints the file under `question:`, indented, and stays read-only: no lock, no agent). The stop record
itself is never changed. Sisyphus uses an existing `.stopped.md` as is and never regenerates it on a later run. Items that
end clean, are abandoned or stop on an unexpected error get no rewrite and no backend call. Stop lines now print at
the end of the invocation, after this step.

If the call fails (timeout, non-zero exit, empty or unusable output), one
line naming the cause goes to stderr. The raw text is shown everywhere, no `.stopped.md` is written, and the
exit code does not change. `--raw` on `run` or `resume` (or `[presentation] present_stops = false`, see
[configuration](configuration.md)) skips the call and shows the raw text. `[limits] presentation_timeout_minutes`
sets the call timeout.

**Single dedicated clone.** You never edit code in the clone and never move anything between repositories. You
answer in files under `workspace_dir` (outside the repo): the brief, or an answer file. Each item has its own
branch `sisyphus/<slug>-<8 hex>`, so partial work stays on its branch while another item runs. The clone must
be clean between items: a new item, and a build checkout, refuse to start on a dirty clone (checkpoint C8 plus a
digest entry). Sisyphus never stashes, resets or discards anything. A resume at push or PR checks
out the item's own branch first (or, if it was already deleted after a clean finish, works from `origin/<branch>`
detached). Committed work is never redone.

**Local branch cleanup.** After a clean finish (every wanted stage complete, no checkpoint, no error, no stop or
abandoned mark, and the branch was created by Sisyphus) Sisyphus deletes the local branch so the clone does not collect
stale branches. Sisyphus keeps the branch, with a `Branch kept: REF <branch> ...` note in the digest's Deviations,
unless the clone is clean, base can be switched to and fast-forwarded from `origin/<base>`, and one proof holds.
Sisyphus checks the proofs in this order, cheapest first: (1) the head is an ancestor of `origin/<branch>`. (2) the head is an ancestor of
`origin/<base>` (a merge-commit or rebase merge, even after GitHub deleted the remote branch). (3) `gh pr view`
says the PR is MERGED with a head equal to the local head. After (1) or (2) `git branch -d` must agree (a refusal keeps the branch). Proof (3) proves
a squash-merged branch, and Sisyphus deletes it with `git branch -D`, which is used on that path only (never `--force`, no recovery ref. The reflog is
the last resort). When nothing is proven the note lists each proof tried and why it failed. When the code host
lookup of the PR fails, the reason reads `code host lookup of <ref> failed (<ErrorType>): <detail>`. When no code
host client is available, it reads `no code host client available`. A failed lookup always keeps the branch.
Never a remote branch or PR change. A deletion is shown under Done and names the proof used. For proof (3) it gives
the full head SHA, the PR number and `git fetch origin pull/<N>/head`, which recovers the commit from GitHub. Rerunning after the branch is gone
is a silent no-op. The run record, digest, stop and answer
files and `<brief>.intake.json` are never deleted. `sisyphus archive` may move them (all except the digest) into
the archive directory once the item is settled (see "`sisyphus archive`").

**Answering.** C1: edit the brief and mark each open decision resolved. C2, C3, C4: write your answer to
`<workspace_dir>/<item-encoded>.answer.md` (the path is in the action text. Any non-empty text counts). The
agent gets the answer text with its next prompt and the file is renamed `*.answer.md.used`.
Before the rename, one JSON line with the question and the answer is appended to
`<workspace_dir>/<item-encoded>.answers.jsonl`, which is archived with the item. Its fields are `item`,
`checkpoint`, `stage`, `stage_status`, `leaf`, `questions`, `detail`, `stopped_at`, `answer`, `answered_at`. A
crash between the write and the rename can duplicate a line. Consumers may dedupe on `item` + `stopped_at` +
`answer` (`answered_at` differs between the retry and the original). Readers must tolerate a truncated last line.
C1 answers are not logged because they live in the brief.

**Automatic or explicit.** Each `run` first resumes the stopped items that are cleared, with no agent call
needed to decide: C1 when the brief no longer has blocking open decisions, C2..C4 when the answer file is
non-empty, C8 after 30 minutes since the stop, at most 3 automatic retries. Everything else (C5, C6, C7, errors)
needs `sisyphus resume`. `sisyphus resume REF --config F [--base B]` also works for any stopped item at any time
(for a not yet answered one it simply stops again with the same question). It also continues a parked record (see "`sisyphus intake`"). It errors (exit 1) when there is no
run record or the item is neither stopped, abandoned (with `--again`) nor a parked record. The message is
`<item> is not stopped (stage <stage>, <status>); nothing to resume`. It exits 0 quietly if another invocation holds the lock.

A parked record is listed in the digest's "Needs you" section as ``ITEM: Waiting to be continued after a clean intake. Resume: `sisyphus resume ITEM --config F` ``
(no `[checkpoint]` prefix and no `Action:`). The line repeats on every `run` that gets the lock, until the item is
continued or abandoned. A workspace holding only a parked item still writes a digest and prints `digest: <path>`.

| stop | what stopped | what you do | clears | what resume does |
|---|---|---|---|---|
| C1 | brief has open decisions | edit the brief, mark them resolved | automatic (brief re-parsed) | re-parses the brief (never redrafts it), then plan init, plan, prework, build, push, PR |
| C2 | OPEN_QUESTIONS.md unresolved after draft-overview | write the answer file | automatic (answer file) | re-runs the plan stage with your answer, then build |
| C3 | a leaf has an open question | write the answer file | automatic (answer file) | re-runs build with your answer. The build prompt continues from the stopped leaf. A refactor or prework stop at C3 or C4 uses the same answer-file flow |
| C4 | a leaf deviation may change later leaves | write the answer file (accept or redirect) | automatic (answer file) | same as C3 |
| C5 | retries exhausted or scope violation (in the build stage, an edit outside the declared Scope, test files and the leaf's prework allowed list, see [Per-leaf allowed list](#per-leaf-allowed-list). The detail names the declared and the prework-expanded scope), or intake changing the target repository. In the refactor stage: retries exhausted, a refactor gate failure, a scope violation (code edits outside the group's files without a listed reason), a `vibe_heal cleanup-pr` run that exits non-zero without making a commit, or `health gate failed` (the gate over the commits of the health step). The prework stage stops at C5 for the same reasons, and also when a `vibe_heal` command exits non-zero | decide: change the leaf or config, or fix the cause. For an intake stop, revert or remove the paths listed in the detail by hand and run `sisyphus resume REF --config F`. No `--reset-retries` is needed. To give the stage that stopped another budget, run `sisyphus resume REF --config F --reset-retries` | explicit | re-runs the stage. Build, refactor and prework each have their own retry budget, 3 each (`DEFAULT_MAX_RETRY_CYCLES`). Build uses `build:retry-cycles`, refactor uses `refactor:retry-cycles` (the health step shares it) and prework uses `prework:retry-cycles`. The budget of the stage that stopped is kept, so an exhausted budget stops again at C5 without a new agent run, unless you pass `--reset-retries` (below), which gives that stage a fresh budget of 3 (it does not skip the stage) |
| C6 | a limit was hit | raise the limit in `.sisyphus.toml` (`max_run_minutes` needs nothing: the clock is per invocation) | explicit | leaf limit: re-counts the leaves, no re-plan. Time limit: continues at the next stage |
| C7 | branch cannot be updated without rebase | no automatic way out: run `sisyphus abandon REF --config F` (the branch and any PR stay as they are for you to handle) | explicit | after you fixed the branch outside Sisyphus: re-runs the push stage on the same branch and PR |
| C8 | a code host call (see "Failure text" below), Linear or git network call failed, or a dirty clone. In the prework stage: the push of the pre-work branch or the opening of its draft PR failed | fix access. For a dirty clone, clean it yourself | automatic retry after 30 minutes, 3 times, then explicit | retries the failed call in the same stage. A prework stage that stopped at C8 runs again from its start (see "Prework stage" below) |
| error | unexpected exception | fix the cause shown | explicit | re-runs the in-progress stage |

**Failure text.** The text of a code host failure is new and may change. It holds the exit code and a short reason
from the host. It never holds the command line or the token. A C8 stop for a code host call shows this text as its
detail. The same text appears in these places:

- Digest: `Label kept: <item> label '<label>' removal failed: <ExcType>: <message>`. `<ExcType>` is the class name
  of a `CodeHostError` subclass, such as `CodeHostTimeoutError`. A label removal failure is a digest note and never a
  stop.
- Branch cleanup: the keep-reason in "Local branch cleanup" above.
- `sisyphus status --check-prs`: the `warning:` line (see "`sisyphus status`").
- With `kind = "host"` (or its alias `github`), a host without the `WorkItems` capability stops the command at startup, before any host
  call, with exit code 1 and a `config error:` line (see the policy table in
  [Configuration](configuration.md#unsupported-capability-policy)).

## Fresh retry budget: `resume --reset-retries`

`sisyphus resume REF --config F [--base B] --reset-retries` is the only way to zero retry counters, and it is
explicit: `run`, auto-resume, plain `resume` and loading a record never reset anything. Use it after you fixed the
cause by hand (in the brief or the answer file) or decided to give the stage another budget. It does **not** skip
the stage: it gives the recorded stage a fresh budget (build, refactor or prework: `max_retry_cycles`, 3) and then continues the
resume as usual. It is only valid for a stopped item (same errors as `resume`), takes the same lock, and
combines with `--again` for an abandoned item.

It resets the counters of the stage recorded in the item's run record, nothing else:

| recorded stage | counters set to 0 | never touched |
|---|---|---|
| intake, plan, push, open-pr | `auto-retry` | `build:retry-cycles`, `refactor:retry-cycles`, `prework:retry-cycles`, `plan:leaf-limit`, `branch-created` |
| prework | `prework:retry-cycles`, `auto-retry` | `build:retry-cycles`, `refactor:retry-cycles`, `plan:leaf-limit`, `branch-created` |
| build | `build:retry-cycles`, `auto-retry` | `refactor:retry-cycles`, `prework:retry-cycles`, `plan:leaf-limit`, `branch-created` |
| refactor (agent groups and the health step share this one budget) | `refactor:retry-cycles`, `auto-retry` | `plan:leaf-limit`, `build:retry-cycles`, `prework:retry-cycles`, `branch-created` |

`auto-retry` is the C8 automatic-resume count (stage independent). `branch-created` is not a retry counter (it
records that Sisyphus made the branch, which the push guard relies on) and `plan:leaf-limit` is a marker that
stops a C6 resume re-planning. Neither is ever reset. The table mirrors `resume.RESET_KEYS`: one row per recorded stage (intake, plan, push and open-pr share the first row. `base_branch` in the run record is not a counter and is never reset). If the recorded stage
has no counter above zero (for example an item stopped at C1) the flag is still accepted: it records a reset with
no keys ("no counters to reset") and continues.

Every reset is recorded durably in the run record (additive `resets` list: time, stage, each key with its
previous value) and is shown by `sisyphus status` and under Deviations in the digest, for example
`Retry reset: PROJ-7 at stage build on 2026-03-04T05:06:00+00:00: build:retry-cycles 3->0, auto-retry 1->0`.

## Prework stage

The `prework` stage runs between `plan` and `build`. It cleans the existing source files the plan will modify, so
those cleanups do not end up mixed into the feature PR. Disable it with `[prework] enabled = false` (see
[Configuration](configuration.md#prework)). The stage is then recorded as skipped.

What it does, in order:

1. **Pre-work set.** Sisyphus reads the `## Scope` section of every leaf file in the plan and keeps the entries that
   exist at `origin/<resolved base>` (the tree at that ref, not the working tree) and are source files. Entries with
   `*` are globs: `*` matches within one path segment and `**` crosses directories (`?` and `[` are literal). Test files are dropped.
   Lines of a Scope section that are not `- <path>` bullets are skipped. An absolute path or a `..` entry, or a
   failing tree listing, stops the run with an error stop (not a checkpoint): the message starts with `prework:`.
   If the set is empty the stage ends `complete` with the note `prework: no existing source files in the plan scope`
   and does nothing else.
2. **Branch.** The stage cuts `<item-branch>-prework` from `origin/<resolved base>` (on a re-run it checks out the
   branch that exists).
3. **Health pass.** For each file, one at a time, `vibe_heal dedupe <file>` then `vibe_heal fix <file>` (the tool must
   be on `PATH`). When the detection found an env file, every call carries it with `--env-file`. With no detected
   file the tool reads its own defaults (`.env.vibeheal` or `.env` in the repository root, then the process
   environment). A non-zero exit stops at C5 and counts one cycle of `prework:retry-cycles`. If vibe_heal is not
   configured the pass is skipped with the note `prework: vibe_heal not configured` and only the pattern pass runs.
4. **Pattern pass.** The files are grouped by stack, and one agent runs per group with the same pattern sets and
   prompt as the refactor stage. Every file of a group is listed (no share is computed). The agent writes
   `prework-<set>.md` in the handoff directory and its group state in `prework-input.json`, neither of which the
   refactor stage or the build completion check reads. An incomplete or out-of-scope group stops at C5.
5. **Gate.** The existing gate plan runs once for the pre-work branch against the resolved base. A failure stops at
   C5 and leaves the commits.
6. **Pre-work PR.** If the stage made any commit, Sisyphus pushes `<item-branch>-prework` (through the same push
   guard as every push) and opens one draft PR from it into the resolved base. The title is `Prework: <item title>`.
   The body starts by saying it is code-health preparation for the item with no feature change and that the
   feature PR follows, then lists the files processed, the commits per tool, and each group's deviations and listed
   edits. It has the same length limit and the same path redaction and mention neutralising as the feature PR body,
   and it does not carry a closing keyword. Sisyphus does nothing else to it: no label, no reviewer request, no
   ready-for-review, no merge. The pre-work PR body does not link to the feature PR. If a PR for the branch is
   already open it is reused, so a re-run opens no second one. With no commits nothing is pushed and no PR opens.
   A failing push or host call stops at C8. With `[project] code_host = false` the branch is still pushed and still
   becomes the stored base, but no PR is opened: the step adds the digest note `no code host configured: pull request skipped`
   (the same single note covers the feature PR). A failing push still stops at C8.

### Stacked feature PR

After the pre-work branch is pushed, the run record stores it as the effective base (`base_branch`). The feature
branch is then cut from `origin/<item-branch>-prework`, and the build, the refactor measurement, the gate, the
phase list and the feature PR all use that branch as their base. The feature PR is opened against the pre-work
branch and its body gains one line, `Stacked on the pre-work PR: <link>`. With no pre-work commits the base stays
the resolved base (`--base`, then `[project].base_branch`, then the host default branch, then `main`) and the
body has no such line. With no code host the pre-work branch is still pushed and still stored as the base, so the feature
branch is stacked on it as above. There is no PR, so the body line does not exist.

The push guard still protects the resolved base and the default branch, never the pre-work branch. A resume uses
the stored effective base, not a freshly resolved one. When the `prework` stage runs again it clears the stored base
first and works from the resolved base. Sisyphus does not retarget the feature PR after the pre-work PR is merged
and does not store the pre-work PR number. The pre-work branch is not in the set of branches Sisyphus cleans up,
abandons or archives. Remove it by hand when the stack is done.

### Per-leaf allowed list

Prework edits files that leaf `Scope` sections name, so a build leaf can find its files already changed, moved or
split. To keep that from looking like a scope violation, the build stage computes, for each leaf, a list of
prework-changed files the leaf may also edit. The build orchestration prompt gives the orchestrator each
leaf's list under the heading `Files prework changed that this leaf may also edit: <leaf>`. The prompt also says to
give a leaf's sub-agent only its own section, and the build execution prompt lets the leaf edit those files in
addition to its declared `Scope`.

When it is computed:

- In the build stage, after the feature branch is prepared, and only when the stored base branch is the pre-work
  branch (the pre-work stage pushed commits). With no pre-work base nothing is computed and the prompt is the same as
  before.
- From git on every run, including a resume at build. Nothing is stored. The range is
  `origin/<resolved base>..<item-branch>-prework`.
- If the git call fails, its output cannot be read, or a Scope path is absolute or contains `..`, the build runs with
  no list (the declared `Scope` alone applies) and the digest records a note. This is not a stop. With no
  prework changes to any leaf's files, no list is given either.

Which files a leaf may also edit. A path that prework added, modified or renamed (not deleted, and still present on
the pre-work branch) is on a leaf's list when any of these holds:

- it matches an entry of the leaf's `Scope`.
- it derives from a path in the leaf's `Scope`, by rename, or by split (the path was added in a commit that also
  modified an in-scope path).
- it is a test file next to an allowed source path: in the same directory, or in a `tests` or `__tests__` sibling
  of it.

A file that derives from several leaves is on the list of each. Only leaf `Scope` sections are read. Phase files are
never modified. There is no configuration switch, and the prework stage, C5 and the retry bounds are unchanged.

An edit outside the declared `Scope`, test files and the leaf's list is still a C5 stop. Its detail says the file
is outside both the declared scope and the prework-expanded scope and names both.

### Which vibe_heal setups count as configured

The detection reads files only and starts nothing. In order, vibe_heal counts as configured when any of these exists
in the repository root, then in the directory of `.sisyphus.toml` (when the caller passes it as
`OrchestratorOptions.config_dir`. The CLI does not pass it yet, so today only the repository root is searched):

1. an env file: `.env.vibeheal`, `env.vibeheal`, then `.env.vibeheal.*` and `env.vibeheal.*` in sorted order
   (`.example`, `.sample` and `.template` files are ignored), then `.env`.
2. an `env_file` value in a `[[repo.subdir]]` table of `.harness.toml`, `harness.toml`, `.pr_review.toml` or
   `pr_review.toml` (a relative value resolves against that file's directory and counts only when the target
   exists. A malformed TOML file counts as no reference).

When none is found the stage notes `prework: vibe_heal not configured` and runs the pattern pass alone.

When a file is found, the stage passes it to the health pass with `--env-file` on every `vibe_heal` call. That is
what makes variant names such as `.env.vibeheal.self` usable: the tool itself only looks for `.env.vibeheal` or
`.env` by default.

### Resume

The stage's inputs (the set and the detection) are computed each time the stage is about to run, from the tree at
`origin/<resolved base>`. After a stop inside the stage, a resume runs the whole stage again. `vibe_heal` runs again on
every file (a clean file gives exit 0 and no commit). A group whose `prework-<set>.md` handoff exists and whose clone
is clean is not given to the agent again. The gate and the PR step run once more. A completed stage is skipped,
and the effective base in the run record carries the stack into the build. `sisyphus resume REF --config F
--reset-retries` at a stopped prework gives that stage a fresh budget of 3. To force a fresh agent pass for a group,
delete its `prework-<set>.md` file, as for the refactor stage.

## No code host

Set `[project] code_host = false` (see [Configuration](configuration.md#project)) when the project has no code
host Sisyphus can talk to. The run then makes no code-host call. Intake, plan, pre-work, build, refactor and push run
as usual, and the work item comes from Linear or ticket files.

- **Open-PR stage.** It still validates the gate configuration and runs the gate plan, then completes. It does not
  look for or open a PR and does not stop at C8. The digest gets one line under deviations:
  `no code host configured: pull request skipped`. The line appears once per item, even across a resume.
- **Gate.** A failing gate is still recorded (`gate failed`) and the run still completes. No gate record file is
  written, because there is no PR number to key it by.
- **Pre-work PR step.** The pre-work branch is pushed and stored as the base. No PR opens. A failing push still
  stops at C8.
- **Done entry.** The finished item is listed under Done as `<item>: no pull request (no code host)`. This is not the
  same entry as `<item>: local branch removed`. `sisyphus status` treats the item as finished, as for an item with a PR.
  No PR number is stored, so `status --check-prs` has nothing to look up.
- **Branch cleanup.** It runs as before. The two git proofs still apply. The merged-PR proof has no host to ask, so a
  branch that only that proof could delete is kept.

An `origin` that accepts pushes is still required.

## Refactor stage: input files and known limits

The refactor stage works on candidates: source files added on the branch (git status `A`), and existing source files
(status `M`) that are heavily modified. A file is heavily modified when at least 50% of it was written on the branch:
the lines added against the base, divided by the lines of the file at the tip, is 0.50 or more. Such a file is
refactored as a whole, like an added file. The threshold is a constant, not a config key. If there are no candidates,
the stage ends `complete` with the note `refactor: no added or heavily modified source files` and makes no agent call. The [health step](#health-step) still runs.
The PR "Refactor" section lists the modified files with their share.

Known limits:

- The boundary is exact: a file at 49% is out, a file at 50% is in.
- Whitespace-only edits count (no `-w`).
- A handler added to an existing router file is not refactored when that file is below 50%.
- Moved or renamed files are not refactored. Only status `A`, and `M` at 50% or more, is listed.
- A formatter that rewrites whole files can inflate the share and pull a file in.
- Modified test files are not refactored.

## Refactor stage: gate failures and handoffs

A refactor gate failure that stops at C5 leaves `GATE_FAILED_KEY = 1` set in the run record's retries. The gate
itself only sets the flag. The refactor stage turns the failed gate into the C5 stop.

`finished_cleanly` treats that flag as a failed run, so the item is not reported as a clean finish while the flag
is set. The later `open-pr` gate clears the flag only on a pass: a failing `open-pr` gate leaves it set, and a
gate that is not run does not clear it.

To force a fresh agent pass for a group, the human deletes that group's `refactor-<set>.md` handoff file from
`<handoff dir>` (the per-item handoff directory under `workspace_dir`. `<set>` is the pattern set name, such as
`generic`, `fastapi` or `react`) and then runs `sisyphus resume REF --config F`. Without the deletion, a resume
does not re-run the agent for a group whose `refactor-<set>.md` already exists and whose clone is clean. It
re-runs only that group's gate, so a human fix committed on the item branch is verified and nothing is redone.
Retries stay bounded by `DEFAULT_MAX_RETRY_CYCLES` = 3. `--reset-retries` gives a new budget (see "Fresh retry
budget: `resume --reset-retries`" above).

`refactor-<set>.md` never matches the leaf handoff pattern `NN-<stem>.md`, so the build completion check ignores
it. A refactor that makes no commits skips the gate and is not an error.

### Health step

The last part of the refactor stage is a `vibe_heal cleanup-pr` pass over the feature branch. It is not a stage of its
own, has no config key and no PR-body section, and it makes no push (the push stage does that).

- **When it runs.** Only when vibe_heal is configured (same detection as the prework stage, see
  [`[prework]`](configuration.md#prework)) and the branch has commits ahead of the base. Otherwise it only adds a
  note (`health: vibe_heal not configured` or `health: no commits on the branch`). It runs even when the refactor
  found no candidate files. It does not run when `[refactor] enabled = false`.
- **Command.** `vibe_heal cleanup-pr --base-branch origin/<base>` in the repository, on the feature branch, with
  `--env-file <path>` added when an env file was detected. `<base>` is the effective base (the stacked prework
  branch when the prework stage opened one). No other option is passed, so the defaults apply and the AI tool comes
  from the env file.
- **Requirements.** vibe_heal needs a SonarQube server and `sonar-scanner`. On a large repository the scanner may
  need a longer timeout: raise `SCANNER_TIMEOUT_SECONDS` in the env file (`.env.vibeheal.example` sets 300. Sisyphus
  does not check it).
- **Clean tree.** `cleanup-pr` needs a clean working tree, so Sisyphus commits leftover edits (including untracked
  files) before the command, and again after it. Each such commit is noted as `health: committed leftover vibe_heal
  edits before|after cleanup-pr as <sha>`.
- **Exit handling.** Exit 0 is success. A non-zero exit is not fatal when the pass made at least one commit since
  just before the command (the exit code and output tail are noted). With no commits it is a C5 stop,
  `vibe_heal cleanup-pr failed (exit N): <tail>`, and counts one cycle of `refactor:retry-cycles`.
- **Gate.** The existing gate runs over all commits the step made. A failing gate counts one cycle of
  `refactor:retry-cycles` and stops at C5 with `health gate failed: ...`. The commits stay. When the gate cannot be
  planned it is noted as `health gate not run: <reason>`.
- **Marker.** After the command, `health-cleanup.done` is written in `<handoff dir>` (two lines: the HEAD the step
  started from, then the final HEAD). A resume at the same HEAD skips the command and re-runs only the gate. A
  marker that does not match HEAD is stale and is removed. Delete the file to force a new pass.
- **Retries.** The step shares the refactor budget (`refactor:retry-cycles`, 3). `sisyphus resume REF --config F
  --reset-retries` at a stopped refactor gives it a fresh budget (see above).

## Dead ends: `sisyphus abandon`

Some stops have no clean way forward (C7 above all: Sisyphus never rebases or force-pushes, and the dedicated
clone is not yours to edit). `sisyphus abandon REF --config F` is the explicit way out. It takes the same
invocation-wide lock as `resume` (quiet exit 0 if another run holds it), requires a run record (exit 1 with a
message otherwise) and then:

- marks the item abandoned: the stop record becomes `kind: "abandoned"` with the time in `stopped_at`, and the
  run record's checkpoint is cleared. The run record, the local branch, the digest and the answer/brief files stay.
- removes the waiting state: the item is no longer "awaiting you", and is never auto-resumed. It is never re-picked either (any run record makes an item non-pickable).
- for a host work item, removes the issue's pick label or tag after the abandoned stop record is written. This runs only
  when `pick_label` is set, `remove_label_when_settled` is on (the default when the host can remove a label) and `REF` has the form `#<number>`. Any
  other ref form, `kind = "linear"` or `"file"`, `remove_label_when_settled` off, or a host that cannot remove a label makes no call and prints nothing. If the removal fails, `abandon`
  prints one stderr line, `<ref>: pick label '<label>' not removed: <ExcType>: <message>`, and still exits 0 (`<ExcType>` is the class name of a
  `CodeHostError` subclass, such as `CodeHostTimeoutError`): the
  item stays abandoned. A label the issue does not carry is not an error. A label that does not exist in the
  repository is a configuration error you must fix, and shows up as that stderr line.
- never touches the remote branch or any PR, never rewrites history or force-pushes. What happens to them is for
  you to decide by hand. The issue's pick label is the only thing on the remote that `abandon` changes.

Abandoning an already abandoned item is a no-op (exit 0, `<ref>: already abandoned`, no label call, so a failed
removal is not retried by running `abandon` again. Remove the label by hand). `status` shows `state: abandoned`, `abandoned_at` and
the `re-enable` command. The digest lists a short "Abandoned" note under Deviations (not under "Needs you").

**Re-enabling is deliberate:** `sisyphus resume REF --config F --again` clears the abandoned mark and resumes
from the recorded stage (without `--again`, `resume` refuses an abandoned item and says so). `--again` on an item
that is not abandoned is an error. Reusing `resume` keeps the surface small: one command continues work, one
flag says "I know I abandoned this". `--again` does not restore the pick label. Relabel the issue by hand to
queue it again.

## `sisyphus archive`

`sisyphus archive --config F` moves every settled item's files out of `[project].workspace_dir` into the archive
directory, so the workspace only holds items that still matter. Nothing is deleted. The directory comes from
`[archive] dir` (default `archive`. A relative path is resolved against `[project].workspace_dir`, an absolute
path is allowed and `~` is expanded).

- **Files moved**, per item: the run record `<enc>.json`, the stop record `<enc>.json.stopped.json`,
  the restructured stop text `<enc>.stopped.md`, `<enc>.answer.md`, `<enc>.answer.md.used`, the code host ticket file `<enc>.md` (host-backed items), the brief with its `.intake.json` sidecar, and the whole `plan-<n>/`
  tree. `<enc>` is the encoded work-item ref used in file names, for example `_23147`.
- **Flat layout, original names**, for example `<archive>/_23147.json`, `<archive>/_23147.md` (the code host ticket) and `<archive>/plan-147/`. A brief outside
  the workspace moves to `<archive>/<basename>`. A brief that is not found gives a warning (on stderr).
- **Not moved**: digests, the shared pre-#147 `workspace/handoffs/` directory, and `file`-kind tickets in
  `[source.work_item].dir`. Digests are never moved or deleted.
- **Settled** has the same meaning as for `status` (see below): abandoned items, and finished items, are included.
  There is no PR lookup and no `--check-prs`. In-progress, stopped and checkpointed items are never moved. A
  recorded gate failure does not keep an item from being archived.
- **No arguments beyond `--config`**: no `REF`, no `--dry-run` and no `--dir` flag.
- **Output**: one line per archived item (`<ref> -> <archive dir>`), then a total (`archived N item(s)`). When
  there is nothing to archive it prints nothing and exits 0.
- **Lock**: it takes the clone lock like `abandon` and exits 0 quietly when the lock is held.
- **Name collisions**: a destination name that already exists refuses that item. It is reported to stderr, nothing
  is overwritten, the other items continue, and the exit code is 1. A brief named `<enc>.md` (for example from
  the template `<workspace_dir>/<item-id>.md`) whose content differs from the code host ticket file of the same name
  also refuses the item.
- **Safe to rerun**: it creates the archive directory on first use and is idempotent. If it was interrupted, run it
  again. The run record moves last, so an interrupted item is still found and completed.
- **Config error**: an archive directory equal to, or containing, the workspace is a config error (exit 1, nothing
  moved).

**Effect on picking.** `sisyphus run` skips an item that has a run record in the workspace or in the archive
directory (`pick.is_started` checks both). A missing archive directory means nothing is archived. Moving or
deleting the archive re-enables picking of the archived items. No tombstones are written.

**Archived items and other commands.** There is no fallback and no restore (un-archive) command. `resume`,
`abandon` and `status REF` report `no run record for <ref>` for an archived item (for `status` see "`sisyphus
status`" below). `intake` is different: it opens or creates the run record and does not check the archive, so it does not report
that message and would start a fresh record in the workspace. Do not run it for an archived item.

The flat layout is designed so that a future read-only `history` command could read it. No `history` command
exists.

## `sisyphus status`

`sisyphus status [REF] --config F` is read-only (no lock, no agent) and needs no network. For each item (all items without REF) it prints `stage`, `stage_status`, `checkpoint` and `awaiting`. For an abandoned item, `checkpoint` shows `state: abandoned` plus `abandoned_at` and `re-enable`. `awaiting` is `you` for a checkpoint, `error`, or `none` otherwise (including an abandoned item and a parked record).

For a parked record it prints a line `  next: sisyphus resume REF --config F` after the `awaiting:` line. For a stopped item it prints the question, action, resume command and auto-resume rule (with whether it is cleared now), plus every recorded `Retry reset:` line. When `<enc>.stopped.md` exists, `status` prints it (indented under `question:`) instead of the raw detail. Without it the raw text shows as before. Output order is unchanged (file-name order). Without `--check-prs` it makes no network call and no PR lookup.

By default `sisyphus status` hides settled items: abandoned items, and finished items (stage `open-pr` with `stage_status` `complete`, i.e. a draft PR is open and the item is handed to the human) that have no checkpoint and no non-abandoned stop record. A recorded gate failure does not keep an item visible: a finished item whose gate failed is hidden too, and its failure stays visible in the digest and the PR. Records with the legacy stage `ci-fix` (no longer a stage since #129, but still loaded from old run records) are hidden too when they have `stage_status` `complete`, no checkpoint and no non-abandoned stop record. The following are never hidden by default: any item with a checkpoint set (`awaiting: you`) or a non-abandoned stop record (`awaiting: error`), and any item with `stage_status: in_progress`, no checkpoint and no stop record, because it may be running now or be a hard crash. `in_progress` is a per-stage status, not an item state: a stage stopped at a checkpoint or on a runner error stays `in_progress`.

`--all` is a boolean flag that shows every item. The output is identical to the previous behavior. An explicit REF always prints that item, even if settled, without `--all`. An unknown REF exits 1 with `no run record for <ref>`.

`--check-prs` is an opt-in flag (off by default. There is no config-file setting). It queries the code host for each record that would otherwise be shown and has a recorded PR number (`retries["pr-number"]`). It asks the code host for the PR state once per record (10 second limit), one after another. An item whose PR is `MERGED` or `CLOSED` is hidden, even with a checkpoint or stop record and whatever its stage, and counts in the hidden total N.

Items that may need you keep showing: an open PR, a checkpoint with an open or unknown PR, and an `in_progress` item with no checkpoint and no stop record (never looked up). If a lookup fails (offline, host CLI missing, PR deleted, timeout), the item is shown, one `warning:` line goes to stderr and the exit code stays 0. The line reads `warning: cannot check PR #<n> for <item>: <host error text>`. `--all` and an explicit REF skip the lookup. `status` never writes run records or sidecars.

Without `--check-prs`, an item stopped at a checkpoint (for example C5) stays visible even when its PR is already merged. Run `sisyphus abandon <ref>` to hide it, or use `sisyphus status --check-prs`.

When records exist but every one is hidden, `status` prints `no items needing attention (N hidden; use --all)` and exits 0, where N is the number of hidden records. `no items` is kept for an empty or missing workspace. When only some items are hidden, only the shown blocks print, with no "N hidden" trailer.

## `sisyphus doctor`

```
sisyphus doctor --config .sisyphus.toml [--base <branch>]
```

A read-only preflight. It runs every check, prints one line each and a summary, and exits. Run it before the first
`sisyphus run`, after changing the config, or when `run` or `intake` fails on a git or tool error. `--base` is the
same override as for `run`; it only decides which base branch the base check looks up.

`doctor` changes nothing: it has no `--fix` and it never runs `git remote prune`, `git fetch`, a gate command or
the agent. Each `fix:` line only tells you what to do. It makes no run record and no digest. `token_cmd` (the
`[source.host]` credential command) runs once, through the code host build, and every network-facing call (git
against `origin`, the code host) is limited to 10 seconds, so a full run against an unreachable network can take
a minute or more.

### Output

Each check prints one line on stdout:

```
<STATUS> <group>/<check name>: <detail>
  fix: <what to do>
```

The `fix:` line appears for every `FAIL` and for a `WARN` that has one. The last line is the summary,
`N passed, N failed, N warnings`. Lines are sorted by group, in this order: Config, Repo files, Git and code
host, Tools and environment, then by check name.

| status | meaning |
|---|---|
| `PASS` | the check holds |
| `FAIL` | `run` or `intake` will fail or misbehave until you fix it |
| `WARN` | offline, unknown or not verifiable (a timeout, an unclassified `git` error, a detached HEAD, an empty probe result, a gate command first word that cannot be resolved without a shell) |

No detail or `fix:` line contains command arguments, `git` stderr, a token or a credential. If the config cannot
be loaded, `doctor` prints one `FAIL Config/Config loads: <message>` line (no summary), runs no other check and
exits 1. If a `run` holds the clone lock, `doctor` prints `Error: doctor: another run holds the clone lock, no
checks run (...)` on stderr, runs no check and exits 1. `doctor` takes the lock only for an instant, so it never
blocks a later `run`.

### Exit codes

| code | meaning |
|---|---|
| 0 | no check failed (there can be warnings) |
| 1 | at least one `FAIL`; or the clone lock is held by a running `run` (one-line message, no checks); or the config fails to load |

A `WARN` never changes the exit code.

### Checks

Config:
- `Config loads`: always `PASS` once the file loaded; a load failure ends `doctor` early (see above).
- `Brief path template` and `Digest path template`: `FAIL` for a `<token>` that the template does not support, or
  for `<workspace_dir>` when `[project] workspace_dir` is unset. Supported tokens: `<item-id>` and
  `<workspace_dir>` in `[project] brief_path_template`; `<date>` and `<workspace_dir>` in `[digest] path_template`.
  An unset brief template is a `WARN` (intake cannot resolve a brief path).
- `workspace_dir`: `FAIL` when the directory is missing or not writable. An unset key is a `PASS` ("not set"),
  although `intake` and `run` refuse to start without it (known gap).
- `repo_dir is a git repo`: `FAIL` when `[project] repo_dir` is unset, missing or not a git work tree.
- `repo_dir is clean`: `FAIL` when `git status` lists uncommitted or untracked files (the first 5 are named).
- `Branch is free`: `FAIL` when the current branch is checked out in another worktree; a detached HEAD is a `WARN`.
  The last two report "skipped" as a `FAIL` when `repo_dir` is not a git repo.

Repo files:
- `.spec-prism-flow.toml`: `FAIL` when the file is missing from `repo_dir` or does not parse. This is stricter than
  `run`, which tolerates a missing file.
- `Gate command: <first word>`: one row per distinct first word of `build.commands` and `[[build.gate]] run`
  in `.spec-prism-flow.toml` (for example `make` for `make check` and `make test`). `FAIL` when the word is not
  on `PATH` (or a relative path is not an executable file under the clone root). A first word that is an
  environment assignment or a shell builtin is a `WARN`: gates run without a shell, so such a command would fail
  with exit 127 at run time. Nothing is executed and targets such as `check` are not verified.
- `Config file hygiene: <file>`: for `.sisyphus.toml` (when inside the clone), `.spec-prism-flow.toml` and
  `.harness.toml`: `FAIL` when the file exists, is untracked and is not ignored (it would dirty the clone and
  stop the run). The fix names the `.gitignore` entry.

Git and code host (the base is resolved as `--base`, then `[project] base_branch`, then the host default
branch, then `main`; the host checks are skipped with `code_host = false`):
- `Remote reachable`: `git ls-remote origin`. A network error or timeout is a `WARN`; a credential rejection or an
  undefined `origin` is a `FAIL`.
- `No remote branch named sisyphus`: `FAIL` when `origin` has a branch named exactly `sisyphus`, which blocks
  pushes to `sisyphus/<slug>`. The fix is to delete that remote branch.
- `No stale origin/sisyphus ref`: `FAIL` when the local ref `refs/remotes/origin/sisyphus` exists. The fix asks you
  to run `git remote prune origin` yourself.
- `Base branch exists on origin`: `FAIL` when the resolved base is not on `origin` (a failed query is a `WARN`).
- `Session.current_user() works`: builds the code host (running `token_cmd` once) and asks for the current user.
  `FAIL` for a rejected credential or a code host that cannot be built; `WARN` for a timeout or other host error.
- `Pick label probe` and `Assignee probe`: for `kind = "host"` or `"github"`, lists open work items with the
  configured `pick_label` and `assignee`. No match is a `WARN` (unknown, never a `FAIL`). Other kinds, or neither
  key set, give a `PASS`.

Tools and environment:
- `Agent backend executable`: `FAIL` when the backend's executable (for example `claude`) is not on `PATH`. An
  unset `[agent] backend` checks the default backend, although `run` refuses an unset one (known gap).
- `git executable` and `gh executable`: `FAIL` when not on `PATH`; `gh` is not required with `code_host = false`.
- `LINEAR_API_KEY`: `FAIL` when `[source.work_item] kind = "linear"` and the variable is unset or empty (the value
  is never printed). Other kinds give a `PASS` "not used".

### Hint in `run` and `intake` errors

When `sisyphus run` or `sisyphus intake` ends in an error that comes from a failed subprocess (a `git` call that
exited non-zero, `git` not installed, a timeout, or the agent backend exiting non-zero, timing out or not
starting), the error line is followed by one more line on stderr:

```
hint: run 'sisyphus doctor --config <file>' to check your setup
```

`<file>` is the `--config` value as you gave it. The hint is only a pointer. It carries no command, stderr or exit
status, appears once per invocation, and `run` and `intake` do not run `doctor` themselves. It is not printed for
config errors, a held lock, a digest write failure, or a checkpoint stop (C1..C8, exit 0, shown in the digest),
even when the stop was caused by a failed `git push` or `git fetch`. `resume` and the other commands print no hint.

## Exit codes

| code | meaning |
|---|---|
| 0 | success, nothing to do (including `archive` with nothing to archive), lock held, or a run stopped at a checkpoint (C1..C8) after its digest was written (the checkpoint is in the digest's "Needs you" section) |
| 1 | an unhandled error (a subprocess failure adds a `sisyphus doctor` hint line, see "`sisyphus doctor`"; `doctor` itself exits 1 on a failed check, see its own table), a config error (including an `[archive] dir` equal to or containing the workspace), `resume`/`status` of an item that has no record (or `resume` of one that is neither stopped nor a parked record after a clean intake), a digest that cannot be written (message on stderr), or `archive` refusing at least one item |

The digest is always attempted when anything ran, even if the run failed early. The failure is recorded in
its Deviations section.

## Related: `spec_prism_flow plan refine-work-item`

`spec_prism_flow plan refine-work-item [NUMBER] [--config PATH] [--dry-run]` is a separate tool, not a `sisyphus`
command. It rewrites work item bodies into requirements documents, so that `sisyphus` has a better ticket to process.
It is unattended and can run from cron like `sisyphus`. It keeps its own lock (per repository and label, in
`~/.local/share/dotharness/spec_prism_flow/locks`), so it does not conflict with a `sisyphus` clone lock. Exit codes
are 0 (done, nothing to do, or lock held), 1 (config or usage error) and 2 (an item failed). Markers, dry run and
limitations are in [spec_prism_flow](../spec_prism_flow.md#plan-refine-work-item).

## Scheduling

Run it with an absolute config path and an explicit base. Output is empty when there is nothing to do, so a
cron mailer stays quiet.

### cron

```
# every 30 minutes
*/30 * * * * cd /path/to/dedicated/clone && /usr/local/bin/sisyphus run --config /path/to/.sisyphus.toml --base main >> "$HOME/.local/state/sisyphus.log" 2>&1
```

Cron has a minimal `PATH`. Use absolute paths, or set `PATH` at the top of the crontab so the code host CLI (`gh` for the reference host), `git` and `claude` are found.

### launchd

Save as `~/Library/LaunchAgents/com.example.sisyphus.plist`, then
`launchctl load ~/Library/LaunchAgents/com.example.sisyphus.plist`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.example.sisyphus</string>
  <key>ProgramArguments</key>
  <array>
    <string>/usr/local/bin/sisyphus</string>
    <string>run</string>
    <string>--config</string>
    <string>/path/to/.sisyphus.toml</string>
    <string>--base</string>
    <string>main</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key><string>/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin</string>
  </dict>
  <key>StartInterval</key><integer>1800</integer>
  <key>StandardOutPath</key><string>/tmp/sisyphus.out.log</string>
  <key>StandardErrorPath</key><string>/tmp/sisyphus.err.log</string>
</dict>
</plist>
```

`StartInterval` is in seconds. Overlapping runs are harmless: the second one finds the lock held and exits 0.
