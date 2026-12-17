# spec_prism_flow overview

Specification-driven planning: turns a rough idea into agent-sized phase files. Only the plan side is
migrated into `dotharness`. The build side (`build run`, `build status`) is not migrated.

## Install and run

`spec_prism_flow` is a console script of the `dotharness` package:

```
uv run spec_prism_flow plan init BRIEF.md
uv run spec_prism_flow plan draft-overview
uv run spec_prism_flow plan draft-requirements
uv run spec_prism_flow plan decompose
uv run spec_prism_flow plan draft-phases
uv run spec_prism_flow plan review
```

A separate command refines work items on the code host: `spec_prism_flow plan refine-work-item [NUMBER]
[--dry-run]`. See [refine-work-item](../spec_prism_flow.md#plan-refine-work-item).

Every `plan` command takes `--config PATH` (default `./.spec-prism-flow.toml`).

## Configuration notes

- `plan` accepts the `[agent] backend` key but does not use it.
- `[prose_review]` accepts `model` and `[prose_review.phases.prose_review]` for a per-phase backend and model. See
  [config format](config-format-recommendation.md).
- `target_language` is an optional top-level key (place it before the first `[table]`). Values are `en` (default)
  and `es`, case and surrounding spaces ignored. With `es`, every handoff `<stage>_prompt.md` (decompose, overview,
  requirements) and the prose-review prompt end with a short directive to write prose in Spanish. With `en` or no
  key, prompts are unchanged. An invalid value logs one warning and falls back to `en`; it never fails the run.
  The directive tells the model to leave code, identifiers, paths and the schema or heading markers the harness
  parses unchanged. In `spec_prism_flow` these are the `Goals` heading, the `G<N>.` identifiers, and the
  `**Resolved` and `**Deferred` markers; keep them in English. Prose review is best effort for Spanish: it still
  runs, but the `asd-ste100` skill is English only. The disclaimer stays English.
- `spec_prism_flow` no longer fails when `build.commands` is malformed or when `review.enabled = true`
  without `harness_config`. It tolerates and ignores the `[build]`, `[review]` and `[vibe_heal]` tables.

## Pages

- [Lifecycle cheat sheet](lifecycle-cheat-sheet.md): the idea-to-phase-corpus flow, step by step
- [Modules](modules.md): the generated API reference
- [Requirements](requirements.md): the vision and requirements document (Feature B is marked not migrated)
- [Migration ledger](../migration-ledger.md): behavior differences from the click-based original
