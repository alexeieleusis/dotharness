# code_health

`code_health` ranks refactor hotspots: units of code whose structural smells are weighted by how much git churn they see.
`code_health` is one of the tools in `dotharness`. It is a Python port of the `refactor-hotspots.ts` script, with
pluggable unit strategies and smell providers.

## Pages

- [Overview](code_health/overview.md): the `hotspots` command, flags, scoring and the JSON output

## Quick start

```
code_health hotspots
code_health hotspots --root src/feature --all --since "6 months ago"
code_health hotspots --json /tmp/hotspots.json
```

The default `react-hooks` smell provider checks components against the patterns in
`src/dotharness/knowledge/patterns/react/` (see `QUICK_REF_PATTERNS.md` there).
