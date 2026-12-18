# Config format recommendation

This page recommends a file format for each section of the `spec_prism_flow`
configuration after the plan-side-only migration. It also records what happens
to the sections that are no longer validated. It is a **recommendation only**.
Nothing here is applied: no code, parser, default or existing config file
changes because of this page.

The shapes below come from the config dataclasses in
`src/dotharness/spec_prism_flow/config.py`. No real config files were
inspected. This page refers to files by name pattern only: `.spec-prism-flow*.toml`,
`.harness*.toml`, `.sisyphus*.toml`. For the command-line side, see
[Overview](overview.md).

## Summary

**Recommendation: keep TOML.** The remaining keys are flat scalars and paths.
TOML types them directly. TOML is already in use and validated.

| Section | Keys | Recommended format | Change from today |
|---|---|---|---|
| `[agent]` | `backend` | TOML table | Kept. Currently unused |
| `[plan]` | `workspace_dir`, `phase_dir`, `conventions_path` | TOML table of paths | No |
| `[prose_review]` | `enabled`, `backend`, `model`, `phases` | TOML table | No |
| `[harness]` | `knowledge_dir` | TOML table | No |
| `[work_items]` | `label`, `repository`, `checkout_path`, `host` | TOML table | New |

`spec_prism_flow` no longer validates `[build]`, `[review]` and `[vibe_heal]`.
See [Sections no longer validated](#sections-no-longer-validated).

## Per-section recommendations

### `[agent]`

- **Keys:** `backend`.
- **Type in use:** `backend: str`, default `"claude"`. Allowed values are
  `claude` and `opencode`. Any other value raises `ConfigError`.
- **Recommended format:** keep as a TOML table.
- **Reason:** a single string.
- **Change from today:** none. The key is validated. The refine-work-item
  command uses it to pick its agent backend. No `plan` command reads it.

### `[plan]`

- **Keys:** `workspace_dir`, `phase_dir`, `conventions_path`.
- **Types in use:** `workspace_dir: Path` (required), `phase_dir: Path`
  (required), `conventions_path: Path | None` (optional, default none). A
  leading `~` is expanded.
- **Recommended format:** keep as a TOML table of paths.
- **Reason:** three scalar values with no nesting. Paths are plain strings in
  TOML.
- **Change from today:** none.

### `[work_items]`

- **Keys:** `label`, `repository`, `checkout_path`, and a `[work_items.host]` sub-table.
- **Types:** `label: str` (required), `repository: str` (required),
  `checkout_path: Path | None` (optional, `~` expanded). `checkout_path` becomes
  the host's working directory.
- **`[work_items.host]`:** `name` is a string: the code host. Absent means the
  reference host. `options` is a table and needs `name`. `token_cmd` is a
  string. The semantics match `[source.host]` in
  [Sisyphus configuration](../sisyphus/configuration.md#sourcehost). The loader
  checks types only and never runs `token_cmd`. There is no `disclaimer` key:
  the AI disclaimer stays on.
- **`[plan]` is not needed:** a config with `[work_items]` and no `[plan]`
  loads. D-15: `plan` stays a required field. It is filled with a placeholder.
  The placeholder's `workspace_dir` and `phase_dir` raise `ConfigError` when
  read. A partial `[plan]` still fails. A config with `[plan]` and no
  `[work_items]` loads with `work_items = None`. `require_work_items()` raises
  `ConfigError`. A config with neither fails to load.
- **Language:** no new key. `target_language` controls output language.

### `[prose_review]`

- **Keys:** `enabled`, `backend`, `model`, `phases`.
- **Types:** `enabled: bool`, default `false`. `backend: str`, default
  `"claude"`. `model: str`, non-empty, optional. `phases`: a table keyed by
  phase.
- **Valid phase key:** `prose_review` only.
- **Valid backends:** `claude`, `opencode`, `pi`.
- **Backend precedence:** the phase entry `backend`, then `[prose_review]
  backend`, then `"claude"`.
- **Model precedence:** the phase entry `model`, then `[prose_review] model`,
  then none. With no model, the backend uses its own default.
- A phase `model` without a phase `backend` keeps the inherited backend.
- The flat `model` applies to whichever backend wins. If a phase backend needs
  a different model name, set the model in that phase entry.
- The whole `[prose_review]` table is validated at load, also when
  `enabled = false`. Unknown keys directly inside `[prose_review]` are ignored.
  Unknown keys in a phase entry are errors.
- An unavailable backend is logged and the pipeline continues. There is no
  fallback.

```toml
[prose_review]
enabled = true
backend = "claude"            # default for every prose-review phase
model = "<model name>"        # optional default model

[prose_review.phases.prose_review]
backend = "opencode"          # optional override
model = "<model name>"        # optional override
```

- **Recommended format:** keep as a TOML table.
- **Reason:** a flag and strings, all direct in TOML.
- **Change from today:** adds two keys. `model` sets a default model for
  prose review. `phases` sets a backend and model for one named phase.

### `[harness]`

- **Keys:** `knowledge_dir`.
- **Type in use:** `knowledge_dir: Path`, optional. When absent, the shared
  default knowledge directory is used. A leading `~` is expanded.
- **Recommended format:** keep as a TOML table.
- **Reason:** a single path.
- **Change from today:** none.

## Sections no longer validated

`spec_prism_flow` no longer validates `[build]`, `[review]` and `[vibe_heal]`.
The config loader ignores unknown keys and tables, so an existing config file
that still contains these sections loads without error. The loader does not check their
contents. A malformed `[build]` or `[review]` table no longer fails
`spec_prism_flow`, and the values have no effect on it.

Sisyphus owns `[build]`. Sisyphus documents and validates the keys under
that section, not here.

## Out of scope

- Applying any format or validation change described above.
- Migrating or rewriting existing config files.
- Documenting `[build]` keys.
