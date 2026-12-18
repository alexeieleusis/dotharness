# Contributing

## GitHub Pages

`.github/workflows/docs.yml` builds and deploys Pages through Actions. Old
multi-site URLs are not redirected.

## Migration ledger rule

[`docs/migration-ledger.md`](migration-ledger.md) records the migration history.
The ledger is frozen at I-6.

## Development

```bash
uv sync
uv run pytest
uv run ruff check . && uv run ruff format --check .
uv run zensical build -s
```

Unset `VIRTUAL_ENV` if `uv run` complains about a mismatched environment.

## Shared async layer

`dotharness.subprocess_runner` and `dotharness.ai_backend` are the shared way to run
subprocesses and launch `claude`, `opencode` or `pi`. The comparison of the old copies, the
decisions and the contract for I-3 to I-5 are in
[`design/shared-async-layer.md`](design/shared-async-layer.md).

### Adding a backend

Each coding-agent CLI is one `Backend` (a `Protocol` in `src/dotharness/backends/__init__.py`)
registered in a registry. `ai_backend.launch`, `select_backend`, the config validators and the
`vibe_heal` factory all ask the registry. No consumer branches on a backend name. To add one:

1. Add a member to `BackendName` in `backends/__init__.py`. It is a `StrEnum`, the one typed place
   for permitted names. `tests/backends` asserts that the enum and the registry agree.
2. Create `src/dotharness/backends/<name>.py`. It holds a frozen options dataclass. Every flag is
   off by default, and callers choose the flags. It also holds a `build_<name>_command` argv
   builder. It also holds a class that sets `name`, `executable`, `survivor_process_name`,
   `options_type`, `build_command` and `prompt_reference`. Setting `survivor_process_name` to
   `None` skips the post-timeout `pgrep -x` check. Subclass `BackendBase` to get no-op
   `before_run` and `monitor_cwd` hooks. Override them only when the CLI needs a pre-flight check or
   a cwd monitor. End the module with `register(<Name>Backend())`.
3. Import the module at the bottom of `backends/__init__.py` so that importing the package
   registers it. `BackendOptions` is `Any`, so nothing in `ai_backend.py` changes.
4. Add a `PROFILES` entry in `vibe_heal/ai_tools/profiles.py` (display name, launcher options,
   output parsing). Also add a profile (the options each tool passes) to the profile table of each
   consumer: `PR_REVIEW_PROFILES` in
   `pr_review/backend.py`, `PROSE_REVIEW_PROFILES`, `READ_ONLY_PROFILES` and `NO_TOOLS_PROFILES` in
   `spec_prism_flow/prose_review.py`,
   `AGENT_PROFILES` in `sisyphus/agent.py`, `PRESENT_PROFILES` in `sisyphus/present.py`.
   `tests/backends/test_backend_profiles.py` fails until every table has an entry for the new name.
5. Run the conformance suite, `tests/backends/test_backend_conformance.py`
   (`dotharness.backends.testing`). It runs for every registered backend. Add argv tests
   for the new builder.

A new backend needs no change to the per-phase resolver (`backends/phases.py`). The model-support
check asks whether the backend's options type has a `model` field, so it is generic.

### Per-phase backend selection

A tool that lets a phase pick its own backend and model reads a table per phase:

```toml
[<tool>.phases.<phase>]
backend = 'claude'            # optional; one of the registered backend names
model = '<model name>'        # optional; non-empty string
```

`resolve_phase` in `src/dotharness/backends/phases.py` applies these rules. `format_phase` renders
the result as `phase <phase> -> backend <backend> [model <model>]` for run records and logs.

1. Precedence is phase override, then tool-level backend, then tool default.
2. A `model` without a `backend` keeps the inherited backend.
3. An unknown phase key, an unknown backend, a non-table entry or a key other than `backend` and
   `model` fails at config load. The error lists the valid values. An empty `model` is an error.
4. A non-empty `model` for a backend whose options have no `model` field logs a warning at load and
   is ignored.
5. There is no fallback: when a resolved backend cannot run, the error names the phase, the backend
   and the cause.
6. Timeouts stay tool-level. The phase table carries no timeout or permission setting.
7. `model` must never hold a credential.

Valid phase keys, backend names per tool and example config are in each tool's own docs.

## Finding and decision IDs

I-6 findings are `F-<area>-<n>` and carry a verdict (`apply now`, `defer`, `no action (justified)`). Triage table, I-7
hand-off list and fixture decision IDs are in `docs/design/shared-async-layer.md` (sections k to m). Decisions from D-13 on
record any fixture edit or any later-added item. No apply-now PR merges before the user approves the triage table (D-1).

## Tooling provenance

These choices were made in I-1 and are recorded here because no other file records
them.

### Ruff version

Ruff 0.15.7 and 0.17.3 checked pr-review, spec-prism-flow and sisyphus at
`cb0efc1` (no findings). They also checked vibe-heal `src/vibe_heal` at
`9363868` (78 findings: TRY003 33, TRY300 16, UP041 11, B008 10, UP017 6,
UP042 1, UP035 1).
`ruff==0.17.3` is pinned, in the dev group and in `.pre-commit-config.yaml`. The
ignore list stays `E501` and `E731` (plus `S101` in tests). TRY003, TRY300, B008 and
the UP rules were not added to it. The vibe-heal findings are left for I-2, when vibe-heal
is migrated.

### Cookiecutter answers

The project layout follows the cookiecutter-uv template with these answers:

- no Dockerfile
- no devcontainer
- no PyPI publishing
- no mypy (`ty` is the type checker)

The files were written by hand. Cookiecutter was not run.

### Excludes for vendor

Ruff, `ty` and pre-commit exclude `vendor`.

### Coverage policy

The project-wide branch coverage floor is 91%. It is `fail_under` in
`[tool.coverage.report]` of `pyproject.toml`, enforced by `make test` and in CI.
The measured value when it was set was 91.47%. The target is 91% with a Codecov threshold of 0.5%. Never lower
`fail_under = 91` in `[tool.coverage.report]`.
