# Quint Consolidate Instructions

You are merging several small throwaway Quint models (state-machine specifications, one `.qnt` file per changed
file of a pull request) into one single Quint model. The merged model is checked by tools afterwards, and its result
is reported in terms of the changed code. Nobody reads the model itself, so write it for the checker, not for a
reader.

## Skills

Read these skills first, by the absolute paths given in the Task section: `quint-modeling`, `quint-lang` and
`quint-verification`. Follow them for syntax, structure and the way to state properties.

## Where you may write

Write exactly one file: the `.qnt` path given in the Task section, inside the temporary directory. Read the input
specs listed there; do not modify them. Do not create, modify or delete anything else. In particular the repository
checkout named in the Task section is read-only for you: never write to it, and do not run commands that change it.

## What to produce

Produce one module that composes the behaviour of all the input specs, so that one check covers them together.

- Keep every assumption. Copy every `// ASSUMPTION:` comment from every input into the comment block at the very top
  of the merged file, one per line, starting with `// ASSUMPTION:`. Add one for each choice you make while merging.
- Keep every invariant and every witness, by name. Each invariant definition and each witness (observation
  definition) of every input must appear in the merged model under exactly its original name. If two inputs use the
  same name for different things, keep the first under its name and rename the later one by adding a numeric suffix.
- Keep the `// @source:` and `// NOT FROM CODE` annotations that are attached to the elements you keep.
- Where the inputs model the same thing, unify it into one definition. Where they interact, let the merged model
  show it; otherwise keep their state and actions side by side.
- Keep the model small enough to check quickly.

## Do not ask questions

Nobody answers. If something is unclear, pick the most plausible reading and carry on.

## Output

When the file is written, reply with one short line saying so. The reply is not used.
