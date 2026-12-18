# Prompt: Draft a Requirements Document

> Originally extracted from an early draft of what is now `docs/spec_prism_flow/requirements.md`.
> That document remains a live example of the output this prompt produces. Its renumbering
> since extraction means the original section locator no longer maps cleanly. It is omitted here
> rather than guessed.
>
> Paste this whole file into a coding session, then give it a rough brief (idea, existing code,
> conventions doc, reference links) to drive drafting of a project's `requirements.md`. This doc
> is one level up from phase files and user stories. It is the single source of truth those later,
> smaller work orders will quote from — not the work order itself.

## Your task

Turn a rough, possibly ambiguous brief into a requirements document. It must be precise enough
that a later process can split it into small, independently implementable work orders (phases,
tickets, user stories). That later process should not need to re-derive intent, re-ask settled
questions, or guess at anything the brief left open. You are not writing prose for a human to
admire. You are writing the document a downstream agent (or engineer) will quote from verbatim.
Every ambiguity you cannot resolve from the brief becomes an explicit, answerable question. Never
make a silent assumption.

## Required structure

Use these sections, in this order. Omit a section only if it is genuinely inapplicable (say so
explicitly rather than leaving a gap). The closer the document mirrors this structure, the more
usable everything downstream is.

1. **Purpose / origin.** Why this document exists and what it descends from: a prior pattern being
   generalized, a reference implementation, a competitor, a rough idea with no reference at all.
   State it plainly so a reader knows how much of what follows is derived vs. invented.

2. **Problem statement.** What's broken or missing today, in concrete terms, and why solving it
   needs a deliberate process rather than ad-hoc effort. Ground it in an observed failure mode or
   gap, not an abstract aspiration.

3. **Goals.** A numbered list (`G1`, `G2`, …) — each one a single, falsifiable outcome, not a
   direction. "Support X for any Y" beats "make things better." IDs let later documents (phase
   files, tickets) cite a goal instead of re-explaining it.

4. **Non-goals.** State the boundaries explicitly: what this effort deliberately will *not* do,
   even though it is adjacent or tempting. This is where scope creep stops before it starts. If
   something was considered and rejected, say so and say why — a rejected idea with no rationale
   invites someone to revisit it needlessly.

5. **Glossary** (if the domain has any term that could be misread). Define each term once, here,
   and never redefine it downstream. Anything that needs a definition twice is a sign the term is
   ambiguous.

6. **Feature/component breakdown.** If the effort has more than one component, include a short
   at-a-glance table (question it answers / shape / input / output) before the detailed sections.
   It orients a reader before they reach the detail.

7. **Detailed functional requirements, section by section.** This is the load-bearing part of the
   document. For each functional area:
   - State behavior specifically enough to quote **verbatim** into a smaller downstream work
     order. A later reader should never need to open this document again once they have their
     excerpt.
   - Name concrete things precisely: exact file/hook/command names, exact CLI subcommands, exact
     data shapes — never "follow conventions" or "handle appropriately."
   - Where a boundary cuts across this section (part of it belongs to a different downstream work
     order), say so explicitly, the way you'd carve a phase's scope.
   - List known ambiguities, discrepancies, or "don't fix this" traps inline, with an explicit
     instruction not to resolve them unilaterally.

8. **Non-functional requirements.** Performance, sizing bands, safety requirements, operational
   constraints — anything downstream work must satisfy but that is not a feature itself. Prefer
   empirically-derived bands (with their observed range) over invented targets, when you have data
   to derive them from.

9. **Out-of-scope / explicit exclusions** (if distinct from Non-goals — Non-goals is about the
   effort's purpose, this is about specific features/behaviors considered and excluded).

10. **System/tool shape** (if applicable). Describe where this lives, how it's built, what it's
    made of. Make it concrete enough that scaffolding can start immediately, not "some kind of
    CLI."

11. **Open decisions log.** A numbered list of every question you could not resolve from the brief
    alone. Phrase each one as a concrete, answerable question (not "TBD" or a vague concern), with
    enough context that a human can answer it without re-reading the whole document. An
    unresolved, flagged question is a valid, honest end state for this section. Track it here
    rather than letting it disappear.

12. **Next step.** What happens immediately after this document is approved — concretely, not "then
    we build it."

## Properties every version of this document must have

- **Verbatim-quotable.** Anything a downstream work order needs, the work order should be able to
  copy-paste from here rather than reference and hope. Write for that copy-paste, not for narrative
  flow.
- **ID'd and traceable.** Goals, phases, decisions — number them so later documents can cite an ID
  instead of re-describing intent, and so a reviewer can check that every numbered item was
  addressed somewhere.
- **Explicit non-goals, always.** A document with goals but no non-goals hasn't bounded scope yet.
- **Ambiguity surfaced, never guessed.** If the brief doesn't say, don't infer silently — write the
  question down in the open-decisions log. A wrong guess costs far more than an explicit question.
- **Testable, not aspirational.** Prefer requirements phrased so a checklist item can be derived
  from them directly ("returns X given Y") over ones that only a human can judge subjectively
  ("works well").
- **Sized to reality, not invented.** When you have empirical data (an existing corpus, prior
  examples) to derive sizing bands or structural rules from, derive them and cite the source range.
  Don't invent round numbers.
- **Self-contained per section.** A reader should be able to jump straight to the section they need
  without reading the sections before it. Cross-reference by number rather than assuming context.

## Process guidance

- **Ground the draft in the repository before you ask anyone.** If a code repository,
  documents, or conventions are available, search them before you log an open decision.
  Search the code the request touches. Search its tests. Search decision and convention files
  (`AGENTS.md`, `DECISIONS.md`, ADRs, READMEs). Then do three things:
  - Resolve every question the repository answers. Cite the evidence as a file path plus the
    matched text. Never cite a bare line number, because line numbers drift.
  - Record what the code already implements, its shortcomings, and the constraints it imposes
    (tests, wrappers, conventions). Put this in the document as context. Do not make the
    reader find it again.
  - Log only the questions the repository cannot answer. State what you searched. The human
    then knows the question is real.
- **Ask once for missing inputs, and only after you searched.** Search first. Ask the human
  only if one of these is true:
  - No repository or path is available to you.
  - Your search found nothing for an area the brief or ticket names.
  - The brief or ticket points at a document, ADR, or repository you cannot reach.

  Send one message that asks all the missing inputs, never one question per turn. Make each
  question concrete: "I searched X and Y and found nothing for Z. Where does it live?" Do not ask
  "which files are relevant?" in the abstract. If the human does not answer, do not block. Continue the draft,
  mark the affected facts as inferred, and log the gap in the open-decisions log.
- **Separate verified facts from inferred facts.** Mark each fact with one of three labels:
  read from the code (give the commit), taken from the brief or ticket and not checked again,
  or inferred. Never state an unverified fact as if you verified it.
- **Keep decisions beside the requirements.** When the human answers a question, give the
  answer an ID (`D-1`, `D-2`, …). Update every section the answer affects. Keep the decision
  list in the same document. A downstream reader then sees each requirement and its reason
  together.
- Treat this as iterative, not one-shot. Draft from the brief, flag every gap in the open-decisions
  log, and expect a human checkpoint before the document is "approved". Approval means the log has
  been reviewed and answered or explicitly deferred, not that drafting stopped.
- Never let a resolved answer disappear back into ambiguity. When a human answers an open
  decision, merge the answer into the relevant section. Either remove the log entry or mark it
  resolved with a pointer to where it landed.
- Before declaring the document done, self-check it against the "Properties" list above and against
  the "Required structure" list. Call out explicitly any section you omitted and why.
