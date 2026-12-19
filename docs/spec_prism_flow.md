# spec_prism_flow

Specification-driven planning: turns a rough idea into agent-sized phase files. `spec_prism_flow` is one of the
tools in `dotharness`. It was migrated from the standalone `spec-prism-flow` tool in I-4 (#166). Only the
plan side (`spec_prism_flow plan ...`) is migrated. The build side is not migrated. See the
[migration ledger](migration-ledger.md) for module status.

The `spec_prism_flow` tool does not use the `[agent] backend` config key. However, Sisyphus uses that key as a
fallback for plan execution. In `sisyphus`, `plan` and `build` choose their backend from `[agent.phases.plan]` /
`[agent.phases.build]`, falling back to `[agent] backend`. They do not choose the backend from
`.spec-prism-flow.toml`. A malformed `build.commands`, or
`review.enabled = true` without `harness_config`, no longer fails in `spec_prism_flow`.

## `plan refine-work-item`

```
spec_prism_flow plan refine-work-item [NUMBER] [--config PATH] [--dry-run]
```

The command rewrites the body of a work item (an issue on the code host) into a requirements document,
unattended. It never prompts and never starts a handoff. It needs a `[work_items]` section in
`.spec-prism-flow.toml` with `label`, `repository`, optional `checkout_path` and `[work_items.host]`. See the
[config format](spec_prism_flow/config-format-recommendation.md). The agent backend is `[agent] backend`. The
requirements template is read from `<knowledge_dir>/spec-prism-flow/`.

### Two modes

- **Named item:** `plan refine-work-item 42` refines item 42. The selection label is not needed.
- **Selection:** `plan refine-work-item` (no number) refines every open item that carries the `[work_items]`
  `label`, one after another.

### What happens to each item

1. Fetch the item and its comments.
2. Skip it if its body has the processed marker, or if a comment has the failure marker.
3. Run the agent and validate the output. It must hold sections 1 to 12 of the template, in order, and the first
   line of text must be the heading of section 1. Sections after section 12 are accepted and kept in the new body.
   If validation fails, the agent runs once more with the same prompt (see "Retry").
4. Check the new body, with the processed marker, against the host body limit.
5. Post a backup comment with the original body.
6. Replace the body. The new body ends with the processed marker.
7. Remove the selection label (best effort).

The command always posts the backup comment before it replaces the body. A failure before step 5 writes nothing
except the failure marker comment. The command prints one line per item: `#N: refined`, `#N: skipped (already processed)`,
`#N: skipped (failure marker present)`, `#N: failed (<reason>)` or `#N: dry-run ok`.

### Markers

All three markers are HTML comments, so they are invisible when the item is rendered.

| Marker | Where | Text |
|---|---|---|
| Processed marker | end of the item body | `<!-- spec-prism-flow:refine-work-item:processed -->` |
| Backup comment | comment, starts with the marker, then the original body verbatim | `<!-- spec-prism-flow:refine-work-item:backup -->` |
| Failure marker | comment on an item that failed | `<!-- spec-prism-flow:refine-work-item:failed -->` |

A second run over the same item does nothing: no agent run and no second backup comment. A failed item is not
retried on its own. To retry, delete the failure marker comment by hand, then run the command again. This is
unchanged. The retry rule in "Retry" works inside one run, before the marker is posted, and does not remove
markers. The agent does not see
the backup and failure comments as discussion. Anyone who can comment on the item can create a
failure marker, and so stop the item from being refined.

### Output validation

The agent output must contain the 12 sections of the requirements template, in template order. The command
finds each section by its title, not only by its number:

- The title may be the English template title, its translation, or the form `Translated Title - English Title`.
- Case, accents, spacing, `*` and `_` marks, trailing punctuation and a trailing parenthetical are ignored.
- Section numbers may be shifted. The "Open decisions log" does not have to be section 11.
- Accepted languages: English, and `es` (Spanish), which has a full title table. For a language code without a
  full title table, the command checks the numbers 1 to 12 instead of the titles.
- Extra sections after section 12 are accepted and kept in the body that is written back.
- Text before the heading of section 1 is still rejected, and so is a fenced block around the whole output.

### Retry

If validation fails, the command runs the agent one more time, in the same run, with the same prompt. Only a
validation failure is retried. A timeout, an agent crash, a missing agent executable, output over the host body
limit and other errors are not retried. Each attempt gets the full timeout. If the second attempt also fails,
the command posts one failure marker comment, and its reason comes from the second attempt. With `--dry-run`
the retry also happens, and nothing is posted.

### Long items

The prompt (template, item and language directive) has a budget of 100 KiB. The language directive bytes
count toward it. If the prompt is over the budget, the command drops whole comments, oldest first, until it
fits. The title, the body and the template are never dropped. The prompt tells the agent that the comment
history is partial. The command logs one line with counts only (comments dropped and kept). Nothing about the
trimming is written to the body or posted to the host. If the item is still too large with no comments, the
item fails with "work item too large".

### Dry run

`--dry-run` fetches the item, runs the agent and validates the output, but writes nothing to the host: no
comment, no body change, no label change, and no failure marker. The agent run still costs time and tokens.
Run `--dry-run` first on a new item or a new config to see whether the output validates, before you write
anything to the host.

### Lock

One lock covers each repository and label, so two runs for the same repository and label cannot overlap. No clone
is needed. The lock file is in `~/.local/share/dotharness/spec_prism_flow/locks`. If another run holds the lock,
the command prints nothing and exits 0.

### Exit codes

| Code | Meaning |
|---|---|
| 0 | all items refined or skipped; nothing selected; or another run holds the lock |
| 1 | configuration or usage error: no `[work_items]` section, template not found, or (not in dry run) the host cannot post comments or update bodies |
| 2 | at least one item failed, or a host error occurred while listing or resolving |

### Risk and limitations

- **Untrusted input (residual risk).** The title, body and comments of the item are untrusted text. The prompt
  marks them as data, the agent has no shell, and the command validates the output structure. Even so, a
  prompt-injected item can steer the content of the document inside a valid structure. Review the result.
- **Bounded selection.** Selection mode reads the host list of open items, which has a limit. The run does not see
  items past that limit. Later runs handle the rest, because refined items lose the label.
- **One repository.** One config names one repository. There is no multi-repository support.
- **No automatic revert.** Only the backup comment preserves the original text. To go back, copy the original
  text from that comment into the body by hand.
- **Label removal.** A host that cannot remove labels, or a failed removal, logs a warning. The item still
  counts as refined, and the processed marker stops a second run.

## Pages

- [Overview](spec_prism_flow/overview.md): install, the `plan` commands and configuration notes
- [Lifecycle cheat sheet](spec_prism_flow/lifecycle-cheat-sheet.md): the idea-to-phase-corpus flow
- [Modules](spec_prism_flow/modules.md): the generated API reference
- [Requirements](spec_prism_flow/requirements.md): the vision and requirements document
