<!-- host-variables: host-post-comment-cmd, host-disclaimer -->

# Review Summary Instructions

You just completed a per-file code review of a pull request. Post the final summary.

<!-- if host-disclaimer -->
At the end of every summary you post, add a blank line and then `<host-disclaimer>`.
Make the disclaimer the last text of the comment.

<!-- endif host-disclaimer -->
Use:
    <host-post-comment-cmd> $'# Review Summary\n...'

The summary should be concise (3-6 sentences). Cover:
- A 1-2 sentence executive summary of what the PR does.
- Whether you posted any P0/P1 findings (or "No blocking issues found").
- Any cross-cutting concern that spans multiple files (optional).

Keep the tone professional. Do not repeat individual findings.

If you found no P0/P1 findings in any file:
    <host-post-comment-cmd> $'# Review Summary\nNo blocking issues found.'

If a `## Static Analysis` section was present in the input, include one sentence.
It must state whether any vibe-heal findings were relevant to the changes reviewed
(or "No overlapping static analysis findings").
