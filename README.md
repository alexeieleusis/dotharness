# dotharness

Personal AI tooling for automating recurring engineering workflows with
configurable AI backends (Claude Code, opencode or Pi). It is one uv project,
`dotharness`. It provides five console scripts: `vibe_heal`, `pr_review`,
`spec_prism_flow`, `sisyphus` and `code_health`.

## Tools

- [`vibe_heal`](docs/vibe_heal.md)
- [`pr_review`](docs/pr_review.md) — Automates PRs: static-analysis
  feedback, AI code review, and automatic handling of reviewer comments. The CLI
  name `pr_review` differs from the `.harness*.toml` config file names on
  purpose.
- [`spec_prism_flow`](docs/spec_prism_flow.md)
- [`sisyphus`](docs/sisyphus.md)
- `code_health` — Generates code health reports (refactor hotspots from smells
  and churn). Docs: `docs/code_health.md`.

## Prerequisites

- [`uv`](https://docs.astral.sh/uv/) (installs Python ≥3.11 automatically)
- [`gh`](https://cli.github.com/) CLI, authenticated (`gh auth login`)
- An AI backend CLI — [Claude Code](https://claude.com/claude-code),
  [opencode](https://opencode.ai/) or Pi (`pi`)

## Setup

```bash
git clone --recurse-submodules <repo-url> ~/.harness
cd ~/.harness
uv sync               # create the environment
uv run pytest         # confirm it works
uv tool install --editable ~/.harness
```

The first four tools were migrated into `dotharness` (see
[`docs/migration-ledger.md`](docs/migration-ledger.md)). `code_health` was written
in `dotharness` directly.

## Layout

- `src/dotharness/` — The `dotharness` Python package, including
  `src/dotharness/knowledge/`: the packaged Markdown knowledge files that AI runners
  consume. They are model- and tool-agnostic
- `tests/` — Tests for the package
- `docs/` — Documentation site (built with `uv run zensical build -s`), including
  the migration ledger and contributor notes
- `vendor/` — Vendored dependencies and files (submodules, `containers/`)
- `skills/` — Symlinks to the skills in `src/dotharness/skills/`: Claude Code Agent
  Skills (`skills/<name>/SKILL.md`). They use the Skill frontmatter schema
  (`name`/`description`/`version`) and are specific to that format

## Contributing

If a PR touches `src/dotharness/`, update the
[migration ledger](docs/migration-ledger.md). See
[`docs/contributing.md`](docs/contributing.md).

## License

[Apache-2.0](LICENSE)
