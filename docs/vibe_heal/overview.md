# Overview

AI-powered SonarQube issue remediation that automatically fixes your code quality problems using
Claude Code, opencode or Pi.

## Features

- **Branch cleanup**: Automatically fix all modified files in a branch before code review
- **Code deduplication**: AI-powered removal of duplicate code blocks
- **Branch review**: Report SonarQube issues scoped to changed lines and post inline PR comments
- **`sonar-project.properties` support**: Honors your existing scanner configuration file — only adds missing auth or host flags, and temporarily patches the project key/name for temp-project runs
- AI-powered issue fixing with **Claude Code**, **opencode** or **Pi**
- **Enriched AI prompts** with full rule documentation and code context
- Automatic git commits per fix with conventional commit format
- Issue ordering (reverse line order to avoid line number shifts)
- Support for both SonarQube old and new API formats
- Dry-run mode for testing without committing
- AI tool auto-detection (tries Claude Code first, then opencode, then Pi)

## Commands

| Command | Description |
|---|---|
| `vibe_heal fix <file>` | Fix SonarQube issues in a single file |
| `vibe_heal dedupe <file>` | Remove code duplications from a single file |
| `vibe_heal cleanup` | Fix all modified files in the current branch |
| `vibe_heal dedupe-branch` | Remove duplications from all modified files in the current branch |
| `vibe_heal cleanup-pr` | Fix issues and duplications on lines changed by the current branch (PR scope) |
| `vibe_heal review` | Report issues on changed lines. Optionally post them to a pull request |
| `vibe_heal review --baseline` | Refresh the real SonarQube project's analysis (for CI baseline maintenance) |
| `vibe_heal config` | Show current configuration |
| `vibe_heal version` | Show version information |

## Language

`DOTHARNESS_TARGET_LANGUAGE` sets the language the AI tool answers in. Set it in the environment, `.env.vibeheal` or `.env`.

| Setting | Value |
|---|---|
| Key | `DOTHARNESS_TARGET_LANGUAGE` |
| Values | `en`, `es` (case and surrounding whitespace are ignored) |
| Default | `en` |

With `en` or no value, prompts are sent unchanged. An invalid value falls back to `en` and logs one warning:
`Invalid DOTHARNESS_TARGET_LANGUAGE '<value>': must be one of 'en' or 'es'; falling back to 'en'`.
The generated-by disclaimer stays in English.

## Quick links

- [Branch Cleanup Guide](branch-cleanup-guide.md) — full guide for the `cleanup`, `dedupe-branch` and `cleanup-pr` commands
- [Review Guide](review-guide.md) — full guide for the `review` command and PR commenting
- [Architecture](architecture.md) — system design and module structure
- [API reference](api.md) — generated reference for `dotharness.vibe_heal`
- [`vibe_heal` entry page](../vibe_heal.md)
