# Code host: implementer guide

Status: this guide belongs to the design for #192 and is current for the final state of Phase 4 (#196). The package `src/dotharness/code_host/` exists, and vibe-heal, sisyphus and pr-review call only the capability interfaces. The reference host and the fake implement every method of the six interfaces. The current interface version is 4 (`CODE_HOST_INTERFACE_VERSION` in `src/dotharness/code_host/version.py`). Version 3 added `Discussion.comments_script()` and version 4 added the required `Repository.origin_matches` (#242). The disclaimer rule (section 3b) did not change the version. Code location: `src/dotharness/code_host/`.

This guide is an ordered checklist for the author of a new code-host implementation. It states no contract. Each step points to
the section of the design page [`docs/design/code-host.md`](../code-host.md) that owns the contract. The pointer names the section
by its exact heading title (the headings are unnumbered).

This guide uses terms such as Code host, Capability interface, Consumer, Reference implementation and Anchor the way the design
page uses them. The design page's "Terms used here" list (under Inventory) is the glossary. Examples use the placeholder host
`examplehost` and the token value `<token>`.

## 1. Choosing capabilities

1. List the capability interfaces in the design page section "Interfaces" (`Session`, `Repository`, `ChangeRequests`,
   `Discussion`, `Checks`, `WorkItems`).
2. Pick the subset that `examplehost` can honor.
3. Leave the others undeclared. Declare an unimplemented capability absent, not stubbed.

Pointers: "Interfaces" and "Declarations", subsection "Capabilities".

## 2. Declaring capabilities, limits and anchors

1. Build the one declaration value the host exposes. It carries three parts: the capability set, the limits and the anchor
   rules.
2. Declare the capabilities chosen in section 1.
3. Declare the limits (time and list bounds) the host enforces.
4. Declare the anchor rules for inline review comments, if you declare `Discussion`.

Pointers: "Declarations" (subsections "Capabilities", "Limits" and "Anchor and anchor rules") and "Reference implementation
values", which shows what the reference implementation declares.

## 2a. Work item write operations

`WorkItems.update_body(repo, number, body)` and `WorkItems.post_comment(repo, number, body)` are optional operations, like
`WorkItems.remove_label`. Each has its own key in `unsupported_operations`, its own timeout entry in
`limits.timeouts.per_operation` and its own conformance tests (B-WI-6 and B-WI-7).

1. Implement both methods. The facet must have them even when the host cannot do the work.
2. A host that cannot do one declares its key (`"WorkItems.update_body"`, `"WorkItems.post_comment"`) in
   `unsupported_operations` and makes the method raise `UnsupportedCapabilityError(capability="WorkItems")`. A consumer
   checks `supports_operation` and does not probe by calling.
3. Declare `limits.max_work_item_body_chars` (Unicode code points). `update_body` rejects a longer body with a plain
   `CodeHostError` before any call, never truncates, and adds no disclaimer. A missing work item raises `CodeHostError`.
4. `post_comment` appends the disclaimer itself when it is enabled (section 3b); callers never do. The comment must show in
   `Discussion.comments` for the same number. `Discussion.post_comment` is a different operation for change requests.
5. Declare a per-operation timeout for each (the reference host uses 10 seconds). A timeout is a write timeout.

## 3. Mapping errors

1. Map every host failure onto the design page's error types, including the three error distinctions and the
   unsupported-capability error.
2. Never place the token (`<token>`) or the token command in an error message.
3. Raise `OSError` from `for_current_branch` and `post_review` when the host client is not installed. `Session.available()` returns
   `False` instead and never raises.
4. Return `reason` in `ReviewPostResult` only when `fell_back` is true.
5. Provide the comments script. Interface version 3 added it, and the current version is 4. `Discussion.comments_script()` returns the path of a stdlib-only Python
   file with the `fetch` and `reply` subcommands. It must exist, must not import `dotharness`, and must make its own host calls
   (the reference host ships `src/dotharness/code_host/scripts/pr-comments.py`). Runners run this file as a child process and
   no consumer names a script path. A host that cannot provide one does not declare `Capability.DISCUSSION`.

Pointers: "Error model", subsections "Hierarchy", "Failure conventions per call site", "Unsupported-capability policy" and
"Message and secret rules".

## 3a. Providing the behavior the consumers rely on

These points are easy to miss. The conformance suite asserts each one.

1. **Token command (DEV-6).** If `examplehost` runs a configured token command, split it with `shlex.split`, run it without a
   shell, and bound it with the declared `Session.credential` timeout (30 s in the reference). A timeout raises
   `CodeHostTimeoutError` with `write=False`. A failure message holds the exit code only: no command text, no token.
2. **Agent environment.** `Session.agent_environment_names()` returns the variable names as data. `Session.agent_environment(base)`
   returns the base entries first, in their own order, and then the credential variables. A credential variable overrides a
   base entry of the same name. `agent_environment` does not change `base`. The reference returns `GITHUB_TOKEN` and `GH_TOKEN` (DEV-5): the names
   are `examplehost`'s own, and a consumer reads them from this method.
3. **Checks.** Declare `Capability.CHECKS` only when all four methods work: `list_checks` (every run of every check, the
   `required_only` subset, an empty sequence when there are none), `list_workflows` (the active workflows, and more than the declared
   bound raises), `failed_log` (the failing part of a job log, or a `CodeHostError` when the check names no job or run) and
   `get_job` (the job and its first failed step, `None` when no step failed). Pending checks are a result, not an error.
4. **Failed is not empty.** A request that failed raises `CodeHostError`. If the result is empty, return it. Only a confirmed
   absence is `None` (`WorkItems.get`) or an empty sequence.
5. **Reads that page.** A read declared unbounded (`None`) returns every item over a page boundary. Retry a failed page as the
   declaration says (`page_attempts`, `page_retry_delay_seconds`), but never retry a timeout or an authentication error. A read
   over its declared bound raises. It never truncates the result.
6. **Timeouts.** A read that times out raises `CodeHostTimeoutError` with `write=False`. A write raises it with `write=True`,
   including the write step of a method that reads first (`mark_viewed`).
7. **Writes that pin a revision.** `squash_merge(expected_head=...)` raises `CodeHostError` and changes nothing when the head
   differs. `approve(head_revision=...)` approves that revision.

Pointers: "Interfaces" (subsections "Session", "ChangeRequests", "Checks"), "Declarations" (subsection "Limits"), "Reference
implementation values" (deviations DEV-1 to DEV-7) and "Conformance suite and in-memory fake" (subsection "Behaviors
asserted").

## 3b. The disclaimer rule

Every dotharness-posted comment, reply and review ends with the fixed text `This comment was generated by an automated tool (AI).`
The rule did not change the interface version (it adds only defaulted fields and an optional prompt variable).

1. **Append in the three posting methods.** `Discussion.post_comment`, `post_review` and `reply` end every text they post with the
   disclaimer, after a blank line, as plain text. `post_review` does this for the review body, every inline comment and the
   fallback comment. Use `append_disclaimer`, `DISCLAIMER`, `DISCLAIMER_SEPARATOR` and `DISCLAIMER_SUFFIX_LEN` from
   `dotharness.code_host.limits`. The append is idempotent: a text that already ends with the disclaimer does not get a second
   copy. A marker at the end of the caller's text stays before the disclaimer.
2. **Truncation keeps it.** When you truncate a review or fallback body for `max_review_body_chars`, reserve
   `DISCLAIMER_SUFFIX_LEN` (55) beside the notice. The result is the text, the notice, then the disclaimer, and it fits
   the limit. Do not truncate inline comments. Do not append to change request bodies (`ChangeRequests.create_draft`): Sisyphus
   does that itself.
3. **Supply `host-disclaimer`.** When the disclaimer is on, `Discussion.prompt_variables()` returns the disclaimer text under
   `host-disclaimer`. When it is off, leave the variable out, so `render_prompt` drops the
   `<!-- if host-disclaimer -->` ... `<!-- endif host-disclaimer -->` block and omits the instruction from the prompt.
   The variable is optional, so a host that never supplies it still renders every prompt.
4. **The opt-out is optional.** To let a tool disable the disclaimer (`HostSelection.disclaimer = False`), set
   `HostRegistration.supports_disclaimer_opt_out = True` and accept the keyword `disclaimer` in your factory (the tool passes it only as
   `False`). With it off, append nothing, reserve nothing and leave `host-disclaimer` out. A host that does not set the flag is
   refused with a `ConfigurationError` ("host does not support turning the disclaimer off") when a tool
   disables the disclaimer.

The conformance behaviors that check it, in `CodeHostConformance` (their docstrings cite `B-DIS-4`, a different group from the
anchor row of that id): `test_review_texts_end_with_disclaimer`, `test_body_truncated_with_notice` (B-LIM-3),
`test_marker_stays_before_disclaimer`, `test_comments_and_post_comment` and `test_review_threads_and_reply`. Your seeder must fill
`PostedItem.inline_bodies`. The suite assumes the disclaimer is on. Test the off switch yourself, as the reference host and the
fake do (`TestDisclaimerOptOut`, `TestFakeDisclaimerOptOut`).

Pointers: "Interfaces", subsection "Disclaimer", "Declarations", subsection "Limits", "Factory and selection", subsections
"Factory" and "Version and stability contract", "Conformance suite and in-memory fake", subsection "Behaviors asserted".

## 4. Exposing the typed options model

1. Define the options model that validates the host's own settings.
2. Pass it to the settings layer through the registration value. The layer forwards the untyped options, and the model
   validates them.

Pointers: "Factory and selection", subsections "Factory" (rule on typed options) and "Extension mechanism".

## 5. Registering

1. By entry point: publish the registration value in the entry-point group the design page reserves, under the name
   `examplehost`.
2. By dotted path: point the selection at the module and attribute holding the registration. For example, use
   `examplehost_pkg.registration:REGISTRATION`. The value must contain a colon: a name without `:` resolves as a
   registered name, never as a dotted path.

Pointers: "Factory and selection" (subsections "Factory", "Extension mechanism" and "Selection per tool") and "Reserved
names", which lists the names you must not use.

## 6. Running the conformance suite

1. Install the dotharness wheel in the environment where you develop `examplehost`. The suite and the in-memory fake are
   included in the wheel.
2. Subclass the suite base class in your own test file. Supply the one hook that returns a fresh target. Use `<token>`
   where a token value is needed.
3. Run the subclass with your test runner. A pass means the implementation behaves as the asserted behaviors describe for every
   capability it declares.
4. The review-flow behaviors (B-NCR, B-REV, B-LIM, B-SEC) are in the same base class, with the behaviors of every other
   method (B-SES, B-REP, B-CR, B-DIS, B-CHK, B-WI, B-ERR-7 to B-ERR-9, B-LIM-4). The seeder you supply stubs your transport
   and records posts (`HostSeeder` in `dotharness.code_host.testing`). It seeds commits, reviews, comments, threads, checks,
   workflows and jobs, sets the acting user, and implements `fail_next(operation, error)`: the next call of `operation` makes
   your transport fail (a timeout, a rejected call), and your host maps that to the error type. A declared operation that
   `examplehost` does not implement goes in `HostDeclaration.unsupported_operations` (`ConformanceTarget.unsupported` reads it), and the suite then asserts that it raises.
5. Consumer tests that need a host without a network can use the in-memory fake instead.

Worked example. The file below is the test module for `examplehost`. `ExampleTransport` is the stub of the host's
transport that you write. It implements `HostSeeder` (`dotharness.code_host.testing`). The module builds the host through the public
factory, with the token `<token>` (the constant `SECRET` in the suite). The selection uses the dotted-path form, so the
module runs without an installed entry point. A bare name such as `examplehost` resolves only when the distribution is
installed (`pip install -e .`) with its entry point. Otherwise `create_code_host` raises `ConfigurationError`:

```python
from dotharness.code_host import HostSelection, create_code_host
from dotharness.code_host.testing import SECRET, CodeHostConformance, ConformanceTarget


class TestExampleHostConformance(CodeHostConformance):
    async def make_target(self) -> ConformanceTarget:
        transport = ExampleTransport()  # a fresh seeder per target
        host = create_code_host(
            HostSelection(
                setting="code_host",
                name="examplehost_pkg.registration:REGISTRATION",
                options={},
                token_cmd=["echo", SECRET],
            )
        )
        return ConformanceTarget(host=host, seeder=transport, secret=SECRET)
```

Running `pytest` on that module runs every behavior for each capability the host declares, including B-DIS-6 (the
`comments_script()` file exists and does not import `dotharness`). For running examples in this repository, read
`tests/code_host/test_in_memory.py` (`TestInMemoryCodeHost`, the fake as the target, with a stub-free seeder) and
`tests/code_host/test_reference_conformance.py` (`TestReferenceHostConformance`, a real host over a stubbed command runner:
the closest model for a new host). Both run in `uv run pytest`.

Pointers: "Conformance suite and in-memory fake", subsections "Module, packaging and run mechanism", "Behaviors asserted" and
"In-memory fake".

## 7. Stating the targeted interface version

1. State the interface version the host targets in its registration value. It is 5 for this dotharness release (the value of
   `CODE_HOST_INTERFACE_VERSION`). A host registered for version 2 does not provide `comments_script()`, a host registered
   for version 3 does not provide `Repository.origin_matches`, and a host registered for version 4 does not provide
   `WorkItems.update_body` and `WorkItems.post_comment`. All fail the exact-match version check.
2. When dotharness changes the version, re-run the suite and update the statement.

Pointer: "Factory and selection", subsection "Version and stability contract".

## 8. Checklist

- [ ] Choose the capabilities, and leave the rest undeclared ("Interfaces" and "Declarations", "Capabilities").
- [ ] Build the declaration with limits and anchor rules ("Declarations").
- [ ] Map the errors, and never place a secret in any message ("Error model").
- [ ] Append the disclaimer in the posting methods, keep it through truncation, and supply `host-disclaimer` when the disclaimer is on (section 3b).
- [ ] Expose the options model through the registration ("Factory and selection", "Factory" and "Extension mechanism").
- [ ] Register the host by entry point or dotted path ("Factory and selection", "Extension mechanism").
- [ ] Conformance suite passes ("Conformance suite and in-memory fake").
- [ ] State the targeted interface version ("Factory and selection", "Version and stability contract").
