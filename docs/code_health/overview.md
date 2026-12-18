# code_health overview

`code_health hotspots` groups source files into units, asks smell providers to score each unit, weights the score
by git churn, and lists the top units.

## Command

```
code_health hotspots [--root src] [--since "12 months ago"] [--top 25] [--min-commits 2]
                     [--ownership 0.25] [--all] [--author EMAIL] [--json PATH]
                     [--unit-strategy react-component] [--smells react-hooks]
```

| Flag | Default | Meaning |
| --- | --- | --- |
| `--root` | `src` | Directory to scan, relative to the current directory. |
| `--since` | `12 months ago` | Git `--since` value for churn. |
| `--top` | `25` | Number of units listed. |
| `--min-commits` | `2` | Number of own commits that always qualify a unit under the ownership filter. |
| `--ownership` | `0.25` | Own-commit ratio that qualifies a unit. |
| `--all` | off | Rank everyone's units instead of only yours. |
| `--author` | `git config user.email` | Author email used for "mine". |
| `--json` | none | Write the ranked list as JSON to this path. |
| `--unit-strategy` | `react-component` | Unit strategy, `default` or `react-component`. |
| `--smells` | `react-hooks` | Comma-separated smell provider names. |

On errors (unknown strategy or provider, missing root, or not a git repository), the command prints `Error: <message>` and exits 1.

## Units

- `default`: one unit per source file (`.py`, `.ts`, `.tsx`, `.js`, `.jsx`).
- `react-component`: an anchor `<slug>.tsx` plus the sibling `use-<slug>*.ts` and `<slug>-domain.ts` files in the same
  directory. Siblings go to the longest matching slug first. Test, story and `__tests__` files are not units.
  An `__tests__` file named after a unit counts toward its churn.

## Scoring

```
churnScore = log2(commits + 1) + 1.5 * fixCommits
finalScore = smellScore * (1 + churnScore)
```

A fix commit has a subject matching `\b(fix|bug)\b`, case-insensitive. The command ignores merge commits.
Rename detection is off, so a rename counts as a delete plus an add. The command ranks only units with
`smellScore > 0`. It sorts them by `finalScore` descending, then by unit key ascending. Unless you pass `--all`,
a unit qualifies when you made at least `--min-commits` of its commits or at least `--ownership` of them.

## The `react-hooks` provider

Per-occurrence weights are capped at 3 occurrences.

| Smell | Weight |
| --- | --- |
| `no-domain-file` (hooks but no `-domain.ts`) | 3 |
| `domain-file-untested` (no `__tests__/<slug>-domain.test.ts`) | 2 |
| `no-hook-separation(file:NL)` (no hooks and a file over 250 lines) | 3 |
| `monolithic-file(file:NL)` (a file over 250 lines, when hooks exist) | 2 each |
| `state-outside-state-hook(N)` (`useState(` outside `*-state.ts`) | 1 per occurrence |
| `mutation-outside-mutations-hook(N)` (`useMutation(` outside `*-mutations.ts`) | 2 per occurrence |

The patterns behind these checks live in `src/dotharness/knowledge/patterns/react/`.

## JSON output

`--json <path>` writes an object with a top-level `schema_version` (currently `1`) and a ranked `units` list.
Each unit has `key`, `dir`, `slug`, `loc`, `smells`, `smellScore`, `commitsAll`, `commitsMine`, `fixCommits`,
`churnScore` and `finalScore`. The output does not include per-file contents. The additional fields `ownership`, `blast_radius`
and `rubber_stamp` appear only when a provider reports them.

## Parity with the TypeScript script

`tests/code_health/test_golden.py` runs the command on a fixture repo. It compares the unit fields above with the
output the original `refactor-hotspots.ts` recorded for the same repo. That output is `tests/data/code_health/expected.json`,
recorded by `tests/data/code_health/build_fixture.py`. The fixture has no renames, no score ties and no `tests/` directories.
