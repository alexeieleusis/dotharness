"""Selection, markers, write-back order, dry run, lock and exit codes of ``plan refine-work-item`` (fakes, no network)."""

import asyncio
import logging
from dataclasses import replace

import pytest
from typer.testing import CliRunner

from dotharness.code_host import CodeHostError, UnsupportedCapabilityError
from dotharness.code_host.declarations import REMOVE_LABEL, UPDATE_BODY
from dotharness.code_host.testing import InMemoryCodeHost
from dotharness.language import TEMPLATE_SECTION_TITLES
from dotharness.lock import keyed_lock
from dotharness.spec_prism_flow import cli as cli_module
from dotharness.spec_prism_flow import refine_agent as refine_agent_module
from dotharness.spec_prism_flow import refine_work_item as rwi
from dotharness.spec_prism_flow.cli import cli
from dotharness.spec_prism_flow.requirements_stage import TEMPLATE_FILENAME
from dotharness.subprocess_runner import RunResult

LABEL = "refine"
REPO = "owner/repo"
WRITE_OPS = ("WorkItems.post_comment", "WorkItems.update_body", "WorkItems.remove_label", "Discussion.post_comment")


def _doc() -> str:
    return "\n".join(f"## {n}. {title}\n\ntext\n" for n, title in enumerate(TEMPLATE_SECTION_TITLES, start=1))


@pytest.fixture
def host() -> InMemoryCodeHost:
    h = InMemoryCodeHost(repository=REPO)
    h.add_repository(REPO, is_current=True)
    return h


@pytest.fixture
def agent(monkeypatch):
    calls = []

    async def fake(backend, prompt, *, checkout_path, target_language="en", model=None, timeout=0):
        calls.append(prompt)
        return fake.output  # ty: ignore[missing-attribute]

    fake.output = _doc()  # ty: ignore[missing-attribute]
    monkeypatch.setattr(rwi, "run_refine_agent", fake)
    fake.calls = calls  # ty: ignore[missing-attribute]
    return fake


@pytest.fixture
def env(tmp_path, monkeypatch, host):
    knowledge = tmp_path / "knowledge"
    (knowledge / "spec-prism-flow").mkdir(parents=True)
    (knowledge / "spec-prism-flow" / TEMPLATE_FILENAME).write_text("TEMPLATE")
    (tmp_path / ".spec-prism-flow.toml").write_text(
        f'[plan]\nworkspace_dir = "{tmp_path / "ws"}"\nphase_dir = "{tmp_path / "ph"}"\n'
        f'[harness]\nknowledge_dir = "{knowledge}"\n[work_items]\nlabel = "{LABEL}"\nrepository = "{REPO}"\n'
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli_module, "create_code_host", lambda _selection: host.code_host())
    monkeypatch.setattr(cli_module, "REFINE_LOCK_DIR", str(tmp_path / "locks"))
    return tmp_path


def _run(runner: CliRunner, *args: str):
    return runner.invoke(cli, ["plan", "refine-work-item", *args])


def _writes(host):
    return [c.operation for c in host.writes]


def _item(host, number=1, **kw):
    return host.add_work_item(
        host.add_repository(REPO), title=f"T{number}", number=number, **({"labels": [LABEL]} | kw)
    )


def _seed_comment(host, number, body):
    """Seed a work item comment through the fake's public API, then forget that it was a write."""
    asyncio.run(host.code_host().work_items.post_comment(host.add_repository(REPO), number, body))
    host._writes.clear()
    host.calls.clear()


def _current(host, number):
    return next(w for w in host.work_items[host.add_repository(REPO)] if w.number == number)


def _comments(host, number):
    return host.comments.get(host.add_repository(REPO), {}).get(number, ())


def test_named_item_backup_then_update_then_label(runner, env, host, agent):
    _item(host, 1, body="ORIGINAL BODY")

    result = _run(runner, "1")

    assert result.exit_code == 0, result.output
    assert "#1: refined" in result.output
    ops = [op for op in _writes(host) if op in WRITE_OPS]
    assert ops == ["WorkItems.post_comment", "WorkItems.update_body", "WorkItems.remove_label"]
    item = _current(host, 1)
    assert item.body.endswith(rwi.PROCESSED_MARKER)
    assert LABEL not in item.labels
    backup = _comments(host, 1)[0].body
    assert rwi.BACKUP_MARKER in backup
    assert "ORIGINAL BODY" in backup


def test_extra_sections_after_section_12_are_kept_in_written_body(runner, env, host, agent):
    _item(host, 1, body="ORIGINAL BODY")
    agent.output = _doc() + "\n## 13. Self-check\n\nextra text\n\n## 14. Notes\n\nmore\n"

    result = _run(runner, "1")

    assert result.exit_code == 0, result.output
    assert _current(host, 1).body == rwi.refined_body(agent.output)
    assert "## 13. Self-check" in _current(host, 1).body


def test_empty_body_backup_says_so(runner, env, host, agent):
    _item(host, 1, body="")
    assert _run(runner, "1").exit_code == 0
    assert rwi.EMPTY_BODY_NOTE in _comments(host, 1)[0].body


def test_selection_mode_only_labelled_open_items(runner, env, host, agent):
    _item(host, 1, body="a")
    _item(host, 2, body="b", labels=["other"])
    _item(host, 3, body="c")

    result = _run(runner)

    assert result.exit_code == 0, result.output
    assert rwi.PROCESSED_MARKER in _current(host, 1).body
    assert rwi.PROCESSED_MARKER not in _current(host, 2).body
    assert rwi.PROCESSED_MARKER in _current(host, 3).body
    assert len(agent.calls) == 2


def test_selection_mode_gets_each_item_before_agent(runner, env, host, agent):
    _item(host, 1, body="a")
    _run(runner)
    ops = [c.operation for c in host.calls]
    assert ops.index("WorkItems.list_open") < ops.index("WorkItems.get") < ops.index("WorkItems.update_body")


def test_no_items_selected(runner, env, host, agent):
    result = _run(runner)
    assert result.exit_code == 0
    assert "No work items selected" in result.output


def test_processed_marker_skips_without_agent_or_writes(runner, env, host, agent):
    _item(host, 1, body=f"done\n\n{rwi.PROCESSED_MARKER}")

    result = _run(runner, "1")

    assert result.exit_code == 0
    assert "#1: skipped (already processed)" in result.output
    assert agent.calls == []
    assert host.writes == []


def test_second_run_is_idempotent(runner, env, host, agent):
    _item(host, 1, body="orig")
    _run(runner, "1")
    runs, comments = len(agent.calls), len(_comments(host, 1))

    again = _run(runner, "1")

    assert again.exit_code == 0
    assert len(agent.calls) == runs
    assert len(_comments(host, 1)) == comments


def test_failure_marker_skips(runner, env, host, agent):
    _item(host, 1, body="orig")
    _seed_comment(host, 1, f"{rwi.FAILURE_MARKER}\nfailed")

    result = _run(runner, "1")

    assert result.exit_code == 0
    assert "failure marker present" in result.output
    assert agent.calls == []
    assert host.writes == []


def test_invalid_output_fails_item_and_records_marker_only(runner, env, host, agent):
    agent.output = "not a document"
    _item(host, 1, body="orig")

    result = _run(runner, "1")

    assert result.exit_code == cli_module.REFINE_EXIT_FAILED
    assert _current(host, 1).body == "orig"
    assert LABEL in _current(host, 1).labels
    assert [op for op in _writes(host) if op in WRITE_OPS] == ["WorkItems.post_comment"]
    assert rwi.FAILURE_MARKER in _comments(host, 1)[0].body
    assert rwi.BACKUP_MARKER not in _comments(host, 1)[0].body
    # bounded retry: the next run skips it
    assert "failure marker present" in _run(runner, "1").output


def test_agent_error_fails_item(runner, env, host, agent, monkeypatch):
    async def boom(*_a, **_k):
        raise rwi.RefineAgentError("timed out")  # noqa: TRY003

    monkeypatch.setattr(rwi, "run_refine_agent", boom)
    _item(host, 1, body="orig")
    result = _run(runner, "1")
    assert result.exit_code == cli_module.REFINE_EXIT_FAILED
    assert "agent failed: timed out" in result.output


def test_body_edited_during_agent_run_writes_nothing(runner, env, host, agent, monkeypatch):
    _item(host, 1, body="ORIGINAL BODY")
    repo = host.add_repository(REPO)
    original_output = agent.output

    async def edit_then_answer(*_a, **_k):
        await host.code_host().work_items.update_body(repo, 1, "EDITED BY STAKEHOLDER")
        host._writes.clear()
        return original_output

    monkeypatch.setattr(rwi, "run_refine_agent", edit_then_answer)
    result = _run(runner, "1")

    assert "body changed during the run" in result.output
    assert not [op for op in _writes(host) if op in WRITE_OPS]
    assert _current(host, 1).body == "EDITED BY STAKEHOLDER"
    assert not _comments(host, 1)


def test_over_limit_fails_before_backup(runner, env, host, agent):
    limit = host.declaration.limits.max_work_item_body_chars
    agent.output = _doc() + "x" * limit
    _item(host, 1, body="orig")

    result = _run(runner, "1")

    assert result.exit_code == cli_module.REFINE_EXIT_FAILED
    assert "over the host limit" in result.output
    comments = _comments(host, 1)
    assert all(rwi.BACKUP_MARKER not in c.body for c in comments)
    assert _current(host, 1).body == "orig"


def test_marker_counted_in_limit(runner, env, host, agent):
    limit = host.declaration.limits.max_work_item_body_chars
    doc = _doc()
    agent.output = doc + "x" * (limit - len(doc) - len(rwi.PROCESSED_MARKER) - 2)
    _item(host, 1, body="orig")
    assert _run(runner, "1").exit_code == 0
    agent.output = agent.output + "xy"
    _item(host, 2, body="orig")
    assert _run(runner, "2").exit_code == cli_module.REFINE_EXIT_FAILED


def test_backup_failure_leaves_body(runner, env, host, agent):
    host.fail_next("WorkItems.post_comment", CodeHostError("nope"), apply=False)
    _item(host, 1, body="orig")

    result = _run(runner, "1")

    assert result.exit_code == cli_module.REFINE_EXIT_FAILED
    assert _current(host, 1).body == "orig"
    assert "WorkItems.update_body" not in _writes(host)


def test_update_failure_after_backup_marks_failed(runner, env, host, agent):
    host.fail_next(UPDATE_BODY, CodeHostError("nope"))
    _item(host, 1, body="orig")

    result = _run(runner, "1")

    assert result.exit_code == cli_module.REFINE_EXIT_FAILED
    assert _current(host, 1).body == "orig"
    assert LABEL in _current(host, 1).labels
    bodies = [c.body for c in _comments(host, 1)]
    assert any(rwi.BACKUP_MARKER in b and "orig" in b for b in bodies)
    assert any(rwi.FAILURE_MARKER in b for b in bodies)
    assert "body update failed after backup" in result.output


def test_failure_marker_record_failure_is_tolerated(runner, env, host, agent):
    agent.output = "bad"
    host.fail_always("WorkItems.post_comment", CodeHostError("nope"))
    _item(host, 1, body="orig")
    assert _run(runner, "1").exit_code == cli_module.REFINE_EXIT_FAILED


def test_label_removal_unsupported_warns_but_succeeds(runner, env, host, agent, caplog):
    host.fail_next(REMOVE_LABEL, UnsupportedCapabilityError("no", capability="WorkItems"))
    _item(host, 1, body="orig")
    with caplog.at_level(logging.WARNING):
        result = _run(runner, "1")
    assert result.exit_code == 0
    assert "#1: refined" in result.output
    assert "cannot remove labels" in caplog.text


def test_label_removal_failure_does_not_fail_item(runner, env, host, agent):
    host.fail_next(REMOVE_LABEL, CodeHostError("nope"))
    _item(host, 1, body="orig")
    assert _run(runner, "1").exit_code == 0
    assert rwi.PROCESSED_MARKER in _current(host, 1).body


def test_one_failure_does_not_stop_others(runner, env, host, agent, monkeypatch):
    outputs = iter(["bad", "bad", _doc()])  # item 1 fails both attempts (one retry), item 2 succeeds

    async def fake(*_a, **_k):
        return next(outputs)

    monkeypatch.setattr(rwi, "run_refine_agent", fake)
    _item(host, 1, body="a")
    _item(host, 2, body="b")

    result = _run(runner)

    assert result.exit_code == cli_module.REFINE_EXIT_FAILED
    assert "#1: failed" in result.output
    assert "#2: refined" in result.output


def test_missing_item_fails(runner, env, host, agent):
    result = _run(runner, "99")
    assert result.exit_code == cli_module.REFINE_EXIT_FAILED
    assert "work item not found" in result.output


def test_dry_run_runs_agent_but_writes_nothing(runner, env, host, agent):
    _item(host, 1, body="orig")

    result = _run(runner, "1", "--dry-run")

    assert result.exit_code == 0
    assert "#1: dry-run ok" in result.output
    assert len(agent.calls) == 1
    assert host.writes == []
    assert not any(c.operation in WRITE_OPS for c in host.calls)


def test_dry_run_failure_records_no_marker(runner, env, host, agent):
    agent.output = "bad"
    _item(host, 1, body="orig")
    result = _run(runner, "1", "--dry-run")
    assert result.exit_code == cli_module.REFINE_EXIT_FAILED
    assert host.writes == []


def test_lock_held_exits_quietly(runner, env, host, agent):
    _item(host, 1, body="orig")
    with keyed_lock(cli_module._refine_lock_key(REPO, LABEL), cli_module.REFINE_LOCK_DIR):
        result = _run(runner, "1")
    assert result.exit_code == 0
    assert result.output == ""
    assert agent.calls == []
    assert host.writes == []


def test_lock_key_needs_no_clone(env):
    assert cli_module._refine_lock_key(REPO, LABEL) == cli_module._refine_lock_key(REPO, LABEL)
    assert cli_module._refine_lock_key(REPO, LABEL) != cli_module._refine_lock_key(REPO, "other")


def test_missing_work_items_section_is_config_error(runner, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".spec-prism-flow.toml").write_text('[plan]\nworkspace_dir = "w"\nphase_dir = "p"\n')
    result = _run(runner, "1")
    assert result.exit_code == 1
    assert "[work_items] section is required" in result.output


def test_missing_template_is_config_error(runner, env, host, agent):
    (env / "knowledge" / "spec-prism-flow" / TEMPLATE_FILENAME).unlink()
    result = _run(runner, "1")
    assert result.exit_code == 1
    assert "template not found" in result.output


def test_unsupported_write_operation_is_config_error(runner, env, host, agent, monkeypatch):
    base = host.declaration
    decl = replace(base, unsupported_operations=frozenset({*base.unsupported_operations, UPDATE_BODY}))
    host.declaration = decl
    result = _run(runner, "1")
    assert result.exit_code == 1
    assert UPDATE_BODY in result.output


def test_invalid_number_is_usage_error(runner, env):
    assert _run(runner, "0").exit_code != 0


def test_help_documents_exit_codes(runner):
    out = _run(runner, "--help").output
    assert "Exit codes" in out and "--dry-run" in out


def test_comments_in_prompt_exclude_own_markers(runner, env, host, agent):
    _item(host, 1, body="orig")
    _seed_comment(host, 1, "human comment")
    _seed_comment(host, 1, f"{rwi.BACKUP_MARKER}\nold body")
    _run(runner, "1")
    assert "human comment" in agent.calls[0]
    assert "old body" not in agent.calls[0]


def test_log_lines_have_no_prompt_text(runner, env, host, agent, caplog):
    _item(host, 1, body="SECRET-BODY-TEXT")
    with caplog.at_level(logging.INFO):
        _run(runner, "1")
    assert "refine work item #1: refined" in caplog.text
    assert "SECRET-BODY-TEXT" not in caplog.text


# --- retry once on validation failure (#383, area D) ---


def _sequence(monkeypatch, outputs):
    """Replace the agent step with one that returns the given outputs in turn; returns the received prompts."""
    prompts = []
    queue = iter(outputs)

    async def fake(backend, prompt, *, checkout_path, target_language="en", model=None, timeout=0):
        prompts.append(prompt)
        item = next(queue)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(rwi, "run_refine_agent", fake)
    return prompts


def test_invalid_then_valid_retries_with_same_prompt_and_writes_second_output(runner, env, host, agent, monkeypatch):
    prompts = _sequence(monkeypatch, ["bad", _doc()])
    _item(host, 1, body="orig")

    result = _run(runner, "1")

    assert result.exit_code == 0, result.output
    assert len(prompts) == 2
    assert prompts[0] == prompts[1]
    assert all(rwi.FAILURE_MARKER not in c.body for c in _comments(host, 1))
    assert _current(host, 1).body.startswith("## 1.")
    assert rwi.PROCESSED_MARKER in _current(host, 1).body


def test_invalid_then_invalid_posts_exactly_one_failure_comment(runner, env, host, agent, monkeypatch):
    prompts = _sequence(monkeypatch, ["bad", "bad", "never used"])
    _item(host, 1, body="orig")

    result = _run(runner, "1")

    assert result.exit_code == cli_module.REFINE_EXIT_FAILED
    assert len(prompts) == 2
    comments = _comments(host, 1)
    assert len(comments) == 1
    assert rwi.FAILURE_MARKER in comments[0].body
    assert _current(host, 1).body == "orig"


def test_agent_error_is_not_retried(runner, env, host, agent, monkeypatch):
    prompts = _sequence(monkeypatch, [rwi.RefineAgentError("timed out"), _doc()])
    _item(host, 1, body="orig")

    result = _run(runner, "1")

    assert result.exit_code == cli_module.REFINE_EXIT_FAILED
    assert len(prompts) == 1
    assert len(_comments(host, 1)) == 1
    assert "agent failed: timed out" in _comments(host, 1)[0].body


def test_over_limit_output_is_not_retried(runner, env, host, agent, monkeypatch):
    limit = host.declaration.limits.max_work_item_body_chars
    prompts = _sequence(monkeypatch, [_doc() + "x" * limit, _doc()])
    _item(host, 1, body="orig")

    result = _run(runner, "1")

    assert result.exit_code == cli_module.REFINE_EXIT_FAILED
    assert len(prompts) == 1
    assert "over the host limit" in result.output


def test_generic_agent_exception_is_not_retried(runner, env, host, agent, monkeypatch):
    prompts = _sequence(monkeypatch, [RuntimeError("boom"), _doc()])
    _item(host, 1, body="orig")

    result = _run(runner, "1")

    assert result.exit_code == cli_module.REFINE_EXIT_FAILED
    assert len(prompts) == 1
    assert "agent step failed: RuntimeError" in result.output


def test_retry_log_has_counts_only(runner, env, host, agent, monkeypatch, caplog):
    _sequence(monkeypatch, ["bad PROMPT-LEAK-OUTPUT", _doc()])
    _item(host, 1, body="SECRET-BODY-TEXT")
    _seed_comment(host, 1, "SECRET-COMMENT-TEXT")

    with caplog.at_level(logging.INFO):
        _run(runner, "1")

    assert "refine work item #1: validation failed, retrying (attempt 2 of 2)" in caplog.text
    for secret in ("SECRET-BODY-TEXT", "SECRET-COMMENT-TEXT", "PROMPT-LEAK-OUTPUT", "TEMPLATE"):
        assert secret not in caplog.text


@pytest.mark.parametrize("outputs", [["bad", _doc()], ["bad", "bad"]])
def test_dry_run_retries_and_posts_nothing(runner, env, host, agent, monkeypatch, outputs):
    prompts = _sequence(monkeypatch, outputs)
    _item(host, 1, body="orig")

    _run(runner, "1", "--dry-run")

    assert len(prompts) == 2
    assert host.writes == []
    assert not any(c.operation in WRITE_OPS for c in host.calls)


def test_failure_marker_reason_is_from_the_second_attempt(runner, env, host, agent, monkeypatch):
    first, second = "FIRST-ATTEMPT-OUTPUT", _doc().split("## 2.")[0]  # second is missing sections 2..12
    from dotharness.spec_prism_flow.refine_agent import validate_refined_output

    reason_first = validate_refined_output(first).reason
    reason_second = validate_refined_output(second).reason
    assert reason_first != reason_second
    _sequence(monkeypatch, [first, second])
    _item(host, 1, body="orig")

    _run(runner, "1")

    body = _comments(host, 1)[0].body
    assert reason_second in body
    assert reason_first not in body


def test_each_attempt_gets_the_full_timeout(runner, env, host, agent, monkeypatch):
    timeouts = []
    outputs = iter(["bad", _doc()])

    async def fake_launch(backend, prompt, **kwargs):
        timeouts.append(kwargs["timeout"])
        return RunResult(returncode=0, stdout=next(outputs), stderr="")

    monkeypatch.setattr(rwi, "run_refine_agent", refine_agent_module.run_refine_agent)
    monkeypatch.setattr(refine_agent_module, "launch", fake_launch)
    _item(host, 1, body="orig")

    result = _run(runner, "1")

    assert result.exit_code == 0, result.output
    assert timeouts == [refine_agent_module.REFINE_TIMEOUT_SECONDS] * 2
