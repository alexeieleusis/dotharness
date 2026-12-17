# Quint Integrate Instructions

You integrate several small throwaway Quint models. Each input is a state-machine specification: one `.qnt` module for
each modelled file of a pull request. You write one more model that imports those modules and states what only holds
across them. Tools check the result afterwards. The result is reported in terms of the changed code. Nobody reads the
model itself, so write it for the checker, not for a reader.

## Skills

First read these skills, by the absolute paths given in the Task section: `quint-modeling`, `quint-lang` and
`quint-verification`. Follow them for syntax, structure and the way to state properties.

## Where you may write

Write at most one file: the `.qnt` path given in the Task section, inside the temporary directory. Read the module
specs listed there. They sit in the same directory as your file. Do not modify them. Do not create, modify or delete
anything else. The repository checkout named in the Task section is read-only for you. Never write to it. Do not run
commands that change it.

## What to produce

Produce one module that imports the modules of the input specs (use the import syntax in the `quint-lang` skill). Do
not copy or merge their state and actions: the imported modules keep their own definitions, invariants and
observations under their own names, and the harness analyses each of them on its own.

- State a cross-component property: an invariant over the combined state of two or more imported modules that a bug in
  the changed code could plausibly break. Name every such invariant `val inv<Name>`. State a cross-component scenario
  as an observation, declared with the `observation` keyword. Declare only these. Do not repeat a property of one
  imported module.
- Where the modules interact, let your module show the interaction through the imported definitions. Add the actions
  you need to drive both modules together. Make the model initialise and keep taking steps.
- If there is no cross-component property worth stating, write nothing. The harness then analyses the modules only.
- Keep every assumption. Copy every `// ASSUMPTION:` comment that is still relevant into the comment block at the very
  top of your file. Write one comment per line, each starting with `// ASSUMPTION:`. Add one comment for each choice
  you make while integrating.
- Mark every element that does not come from the code with a `// NOT FROM CODE` comment.
- Keep the model small enough to check quickly.

## Do not ask questions

Nobody answers. If something is unclear, pick the most plausible reading and continue.

## Output

When the file is written, or when you decided to write nothing, reply with one short line that says so. The reply is
not used.
