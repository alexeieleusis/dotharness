# Conventions (synthetic replay fixture)

## Shared alternatives

- Hook: use `useDebouncedValue` from `src/shared/hooks/useDebouncedValue.ts` for debouncing. Do not write a local debounce hook.
- Layout: use `<Stack gap="md">` from `src/shared/ui/Stack.tsx` for vertical spacing. Do not hand-build flex column styles inline.
- Control: use `<Button variant="primary">` from `src/shared/ui/Button.tsx`. Do not use a raw `<button>` element.
- Default prop: `<Avatar>` declares `size = "md"` as its default. Do not pass `size="md"` explicitly.

## Rules

- REPLAY_RULE_DATE_FORMAT: every date shown to a user goes through `formatDisplayDate` from `src/shared/format/date.ts`. Never call `toLocaleDateString` directly.
