"""Integration tests. Exercise the full loop with mocked subprocesses."""

import dataclasses
import subprocess
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import MagicMock, call, patch

import pytest
from bob_tools.planfile import load as _bt_load
from bob_tools.planfile import render_plan as _bt_render
from plan_fixtures import assert_canonical_checkbox, canonical_plan_text

from mcloop.audit import AuditResult, _run_audit_fix_cycle
from mcloop.checks import CheckResult
from mcloop.main import ChainEntry, _checkpoint, _commit, run_loop
from mcloop.runner import RunResult, SubscriptionPreflightError


def _isolated_git_state():
    stack = ExitStack()
    stack.enter_context(patch("mcloop.main._changed_files", return_value=[]))
    stack.enter_context(patch("mcloop.main._has_uncommitted_changes", return_value=False))
    stack.enter_context(patch("mcloop.main._worktree_status", return_value=""))
    return stack


def _dirty_plan_metadata(plan_md: Path) -> None:
    """Leave metadata-only residue in PLAN.md that stays canonical.

    Stamps a ``created_at`` on the first task — a real, git-detectable
    edit that ``_changed_files`` excludes (PLAN.md is metadata) but
    ``_has_uncommitted_changes`` sees. Unlike a raw ``+ "\\n"`` append it
    keeps PLAN.md constructed, so the later strict-canonical check-off
    save succeeds. Simulates residue without corrupting the plan.
    """
    plan_obj = _bt_load(plan_md)
    phase = plan_obj.phases[0]
    touched = dataclasses.replace(phase.tasks[0], created_at="2020-01-01T00:00:00Z")
    new_phase = dataclasses.replace(phase, tasks=(touched,) + phase.tasks[1:])
    # write_text (not save) so no PLAN.md.lock sidecar is created — that
    # sidecar would otherwise show up in _changed_files as real work.
    plan_md.write_text(
        _bt_render(dataclasses.replace(plan_obj, phases=(new_phase,) + plan_obj.phases[1:]))
    )


def _make_project(tmp_path, checklist_text):
    """Set up a minimal project dir with a checklist file.

    Under the split-plan design, run_loop operates on PLAN.md
    (the active phase); PLAN.md is the master roadmap. We pre-create
    PLAN.md with the same content so tests can observe
    check-offs and failure markers directly.
    """
    md = tmp_path / "PLAN.md"
    md.write_text(canonical_plan_text(checklist_text))
    (tmp_path / "PLAN.md").write_text(canonical_plan_text(checklist_text))
    (tmp_path / "logs").mkdir()
    return md


def _init_repo(root: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=root,
        check=True,
    )
    subprocess.run(["git", "config", "user.name", "Test"], cwd=root, check=True)
    # Constructed (magic-line) empty bugs section so the run-loop preflight
    # no-ops BUGS.md instead of migrating it — a migration would otherwise
    # leave BUGS.md uncommitted and pollute the real-git change detection
    # the metadata-only guard tests rely on.
    (root / "BUGS.md").write_text("<!-- bob-plan-format: 1 -->\n\n## Bugs\n")
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "baseline"], cwd=root, check=True)


def _ok_run_result(**overrides):
    defaults = dict(success=True, output="done", exit_code=0, log_path=Path("/dev/null"))
    defaults.update(overrides)
    return RunResult(**defaults)


def _fail_run_result(**overrides):
    defaults = dict(success=False, output="error", exit_code=1, log_path=Path("/dev/null"))
    defaults.update(overrides)
    return RunResult(**defaults)


_CHECKS_PASS = CheckResult(passed=True, output="ok", command="true")


def _notify_calls(mock_notify):
    """Extract (message, level) pairs from notify mock calls.

    Filters out the startup "Starting: ..." notification so tests
    only assert on meaningful operational notifications.
    """
    result = []
    for c in mock_notify.call_args_list:
        msg = c.args[0]
        level = c.kwargs.get("level", c.args[1] if len(c.args) > 1 else "info")
        if msg.startswith("Starting:"):
            continue
        result.append((msg, level))
    return result


@patch("mcloop.main.notify")
@patch("mcloop.main._checkpoint")
@patch("mcloop.main._commit", return_value="abc123")
@patch("mcloop.main._has_meaningful_changes", return_value=True)
@patch("mcloop.main.run_checks", return_value=_CHECKS_PASS)
@patch("mcloop.main.run_task")
def test_full_cycle_two_tasks(
    mock_run, mock_checks, mock_meaningful, mock_commit, mock_checkpoint, mock_notify, tmp_path
):
    """Two simple tasks both succeed on first attempt."""
    md = _make_project(tmp_path, "- [ ] Task one\n- [ ] Task two\n")
    mock_run.return_value = _ok_run_result()

    with _isolated_git_state():
        result = run_loop(md, no_audit=True)

    assert result.ok
    assert mock_run.call_count == 2
    assert mock_commit.call_count == 2

    content = md.read_text()
    assert "- [ ]" not in content
    assert content.count("- [x]") == 2

    # Only "All tasks completed" — no per-task notifications
    calls = _notify_calls(mock_notify)
    assert len(calls) == 1
    assert calls[0] == ("All tasks completed!", "info")


@patch("mcloop.main.notify")
@patch("mcloop.main._checkpoint")
@patch("mcloop.main._commit", return_value="abc123")
@patch("mcloop.main._has_meaningful_changes", return_value=True)
@patch("mcloop.main.run_checks", return_value=_CHECKS_PASS)
@patch("mcloop.main.run_task")
def test_stale_installed_hook_warns_at_startup(
    mock_run,
    mock_checks,
    mock_meaningful,
    mock_commit,
    mock_checkpoint,
    mock_notify,
    tmp_path,
    capsys,
):
    """A stale installed hook triggers a loud warning at run_loop startup."""
    md = _make_project(tmp_path, "- [ ] Task one\n")
    mock_run.return_value = _ok_run_result()

    with (
        _isolated_git_state(),
        patch(
            "mcloop.main.check_hook_drift",
            return_value=["telegram-permission-hook.py"],
        ),
    ):
        result = run_loop(md, no_audit=True)

    assert result.ok
    out = capsys.readouterr().out
    assert "telegram-permission-hook.py" in out
    assert "differ from this mcloop version" in out
    assert "mcloop install" in out


@patch("mcloop.main.notify")
@patch("mcloop.main._checkpoint")
@patch("mcloop.main._commit", return_value="abc123")
@patch("mcloop.main._has_meaningful_changes", return_value=True)
@patch("mcloop.main.run_checks", return_value=_CHECKS_PASS)
@patch("mcloop.main.run_task")
def test_no_warning_when_hooks_are_current(
    mock_run,
    mock_checks,
    mock_meaningful,
    mock_commit,
    mock_checkpoint,
    mock_notify,
    tmp_path,
    capsys,
):
    """No drift warning is printed when installed hooks match the repo."""
    md = _make_project(tmp_path, "- [ ] Task one\n")
    mock_run.return_value = _ok_run_result()

    with (
        _isolated_git_state(),
        patch("mcloop.main.check_hook_drift", return_value=[]),
    ):
        result = run_loop(md, no_audit=True)

    assert result.ok
    out = capsys.readouterr().out
    assert "differ from this mcloop version" not in out


@patch("mcloop.main.notify")
@patch("mcloop.main._checkpoint")
@patch("mcloop.main._commit", return_value="abc123")
@patch("mcloop.main._has_meaningful_changes", return_value=True)
@patch("mcloop.main.run_checks", return_value=_CHECKS_PASS)
@patch("mcloop.main.run_task")
def test_interrupt_summary_writer_registered_during_run(
    mock_run, mock_checks, mock_meaningful, mock_commit, mock_checkpoint, mock_notify, tmp_path
):
    """run_loop registers a SIGINT run-summary writer; invoking it (as the
    signal handler does before os._exit) lands an "interrupted" latest.json,
    and the normal terminal summary write clears the hook (T-000032)."""
    import json

    import mcloop.lifecycle as lifecycle_mod

    md = _make_project(tmp_path, "- [ ] Task one\n")
    captured = []

    def _capture_and_succeed(*args, **kwargs):
        captured.append(lifecycle_mod._interrupt_summary_writer)
        return _ok_run_result()

    mock_run.side_effect = _capture_and_succeed

    with _isolated_git_state():
        result = run_loop(md, no_audit=True)

    assert result.ok
    # The writer was registered while the task ran, and the run's terminal
    # summary write cleared it on the way out.
    assert captured and captured[0] is not None
    assert lifecycle_mod._interrupt_summary_writer is None

    captured[0]()
    latest = json.loads((tmp_path / ".mcloop" / "runs" / "latest.json").read_text())
    assert latest["terminal_status"] == "interrupted"
    assert latest["failure_detail"] == "Interrupted by signal"
    assert latest["mode"] == "plan"


@patch("mcloop.main.notify")
@patch("mcloop.main._checkpoint")
@patch("mcloop.main._commit", return_value="abc123")
@patch("mcloop.main._has_meaningful_changes", return_value=True)
@patch("mcloop.main.run_checks", return_value=_CHECKS_PASS)
@patch("mcloop.main.run_task")
def test_nested_subtasks(
    mock_run, mock_checks, mock_meaningful, mock_commit, mock_checkpoint, mock_notify, tmp_path
):
    """Subtasks complete first, then parent auto-checks. No notification for parent."""
    md = _make_project(
        tmp_path,
        "- [ ] Parent\n  - [ ] Child A\n  - [ ] Child B\n",
    )
    mock_run.return_value = _ok_run_result()

    with _isolated_git_state():
        result = run_loop(md, no_audit=True)

    assert result.ok
    assert mock_run.call_count == 2
    content = md.read_text()
    assert "- [ ]" not in content

    # Only "All tasks completed" — no per-task notifications
    calls = _notify_calls(mock_notify)
    assert len(calls) == 1
    assert calls[0] == ("All tasks completed!", "info")


@patch("mcloop.main.notify")
@patch("mcloop.main._checkpoint")
@patch("mcloop.main._commit", return_value="abc123")
@patch("mcloop.main._has_meaningful_changes", return_value=True)
@patch("mcloop.main.run_checks", return_value=_CHECKS_PASS)
@patch("mcloop.main.run_task")
def test_retry_then_succeed(
    mock_run, mock_checks, mock_meaningful, mock_commit, mock_checkpoint, mock_notify, tmp_path
):
    """Task fails once then succeeds on retry."""
    md = _make_project(tmp_path, "- [ ] Flaky task\n")
    mock_run.side_effect = [_fail_run_result(), _ok_run_result()]

    with _isolated_git_state():
        result = run_loop(md, max_retries=3, no_audit=True)

    assert result.ok
    assert mock_run.call_count == 2
    content = md.read_text()
    assert_canonical_checkbox(content, "x", "Flaky task")

    # No per-retry or per-task notifications — only "All tasks completed"
    calls = _notify_calls(mock_notify)
    assert len(calls) == 1
    assert calls[0] == ("All tasks completed!", "info")


@patch("mcloop.main.notify")
@patch("mcloop.main._checkpoint")
@patch("mcloop.main._commit", return_value="abc123")
@patch("mcloop.main._has_meaningful_changes", return_value=True)
@patch("mcloop.main.run_checks")
@patch("mcloop.main.run_task")
def test_checks_fail_then_pass(
    mock_run, mock_checks, mock_meaningful, mock_commit, mock_checkpoint, mock_notify, tmp_path
):
    """CLI succeeds but checks fail on first attempt, pass on second."""
    md = _make_project(tmp_path, "- [ ] Needs fixing\n")
    mock_run.return_value = _ok_run_result()
    mock_checks.side_effect = [
        CheckResult(passed=False, output="lint error", command="ruff check ."),
        CheckResult(passed=True, output="ok", command="ruff check ."),
        CheckResult(passed=True, output="ok", command="ruff check ."),  # end-of-run full suite
    ]

    with _isolated_git_state():
        result = run_loop(md, max_retries=3, no_audit=True)

    assert result.ok
    assert mock_run.call_count == 2
    assert mock_checks.call_count == 3

    # No per-retry or per-task notifications — only "All tasks completed"
    calls = _notify_calls(mock_notify)
    assert len(calls) == 1
    assert calls[0] == ("All tasks completed!", "info")


@patch("mcloop.runner.ensure_subscription_preflight")
@patch("mcloop.main.notify")
@patch("mcloop.main._checkpoint")
@patch("mcloop.main._commit", return_value="abc123")
@patch("mcloop.main._has_meaningful_changes", return_value=True)
@patch("mcloop.main.run_checks")
@patch("mcloop.main.run_task")
def test_circuit_breaker_stops_repeated_identical_check_failure(
    mock_run,
    mock_checks,
    mock_meaningful,
    mock_commit,
    mock_checkpoint,
    mock_notify,
    mock_preflight,
    tmp_path,
):
    """A task that keeps failing the SAME check stops via the circuit
    breaker after two tiers' worth of retries, instead of grinding every
    tier (and its limit-waits). Regression for the overnight thrash: a
    deterministic gate failure is model-independent, so trying more tiers
    is pure waste.
    """
    md = _make_project(tmp_path, "- [ ] Needs a gate no model can pass\n")
    mock_run.return_value = _ok_run_result()
    # The identical failing command every attempt = a deterministic gate.
    mock_checks.return_value = CheckResult(
        passed=False, output="unaccounted behavioral change", command="mypy ."
    )

    with _isolated_git_state():
        result = run_loop(
            md,
            max_retries=3,
            no_audit=True,
            chain=[
                ChainEntry(cli="claude", model="opus"),
                ChainEntry(cli="claude", model="kimi-k2.6"),
                ChainEntry(cli="claude", model="deepseek-v4-pro"),
                ChainEntry(cli="codex", model="gpt-5.5"),
            ],
        )

    assert not result.ok
    # Breaker trips at max_retries * 2 == 6, NOT all four tiers * 3 == 12.
    assert mock_checks.call_count == 6
    assert mock_run.call_count == 6
    assert any("Circuit breaker" in c.args[0] for c in mock_notify.call_args_list if c.args)


@patch("mcloop.runner.ensure_subscription_preflight")
@patch("mcloop.main.notify")
@patch("mcloop.main._checkpoint")
@patch("mcloop.main._commit", return_value="abc123")
@patch("mcloop.main._has_meaningful_changes", return_value=True)
@patch("mcloop.main.run_checks")
@patch("mcloop.main.run_task")
def test_circuit_breaker_trips_despite_path_churn_in_command(
    mock_run,
    mock_checks,
    mock_meaningful,
    mock_commit,
    mock_checkpoint,
    mock_notify,
    mock_preflight,
    tmp_path,
):
    """The breaker keys on failure CONTENT, not the raw command string.

    Regression: scoped commands embed per-attempt absolute file paths;
    raw string equality reset the counter on every attempt, so the
    breaker never fired on exactly the deterministic-gate thrash it was
    built for.
    """
    md = _make_project(tmp_path, "- [ ] Gate failure with churning paths\n")
    mock_run.return_value = _ok_run_result()
    counter = iter(range(100))
    mock_checks.side_effect = lambda *a, **k: CheckResult(
        passed=False,
        output="Gate failed: unaccounted behavioral change",
        # Same tool, same failure, different scoped file list each time.
        command=f"/abs/venv/bin/pytest /abs/tests/test_{next(counter)}.py",
    )

    with _isolated_git_state():
        result = run_loop(
            md,
            max_retries=3,
            no_audit=True,
            chain=[
                ChainEntry(cli="claude", model="opus"),
                ChainEntry(cli="claude", model="kimi-k2.6"),
                ChainEntry(cli="claude", model="deepseek-v4-pro"),
            ],
        )

    assert not result.ok
    assert mock_checks.call_count == 6
    assert any("Circuit breaker" in c.args[0] for c in mock_notify.call_args_list if c.args)


@patch("mcloop.runner.ensure_subscription_preflight")
@patch("mcloop.main.notify")
@patch("mcloop.main._checkpoint")
@patch("mcloop.main._commit", return_value="abc123")
@patch("mcloop.main._has_meaningful_changes", return_value=True)
@patch("mcloop.main.run_checks")
@patch("mcloop.main.run_task")
def test_circuit_breaker_does_not_trip_on_progressing_failures(
    mock_run,
    mock_checks,
    mock_meaningful,
    mock_commit,
    mock_checkpoint,
    mock_notify,
    mock_preflight,
    tmp_path,
):
    """Different failure content each attempt = progress; no breaker.

    A model shrinking a failure set (different failing tests each
    attempt, same command) must be allowed to exhaust the normal
    retry/tier budget rather than being killed by the breaker.
    """
    md = _make_project(tmp_path, "- [ ] Slowly converging task\n")
    mock_run.return_value = _ok_run_result()
    counter = iter(range(100))
    mock_checks.side_effect = lambda *a, **k: CheckResult(
        passed=False,
        # Same command, genuinely different failure content each time.
        output=f"FAILED tests/test_x.py::test_case_variant_{chr(97 + next(counter))}",
        command="pytest tests/",
    )

    with _isolated_git_state():
        result = run_loop(
            md,
            max_retries=3,
            no_audit=True,
            chain=[
                ChainEntry(cli="claude", model="opus"),
                ChainEntry(cli="claude", model="kimi-k2.6"),
            ],
        )

    assert not result.ok
    # Full budget consumed: 2 tiers x 3 retries, no early breaker kill.
    assert mock_checks.call_count == 6
    assert not any("Circuit breaker" in c.args[0] for c in mock_notify.call_args_list if c.args)


@patch("mcloop.main.notify")
@patch("mcloop.main._checkpoint")
@patch("mcloop.main._commit", return_value="abc123")
@patch("mcloop.main.run_checks", return_value=_CHECKS_PASS)
@patch("mcloop.main.run_task")
def test_max_retries_exhausted_stops_loop(
    mock_run, mock_checks, mock_commit, mock_checkpoint, mock_notify, tmp_path
):
    """Task fails all retries, marked [!] and loop stops."""
    md = _make_project(tmp_path, "- [ ] Hopeless task\n- [ ] Next task\n")
    mock_run.return_value = _fail_run_result()

    result = run_loop(md, max_retries=3)

    assert not result.ok
    assert mock_run.call_count == 3
    # Under split-plan, task marker is written to PLAN.md (the active file)
    content = (md.parent / "PLAN.md").read_text()
    assert_canonical_checkbox(content, "!", "Hopeless task")
    assert_canonical_checkbox(content, " ", "Next task")

    # Only "giving up" after all retries exhausted — no per-retry notifications
    calls = _notify_calls(mock_notify)
    assert len(calls) == 1
    # R4 = Option B: notify body surfaces [T-NNNNNN] alongside text.
    assert calls[0] == ("Giving up on: [T-000001] Hopeless task", "error")


@patch("mcloop.main.notify")
@patch("mcloop.main._checkpoint")
@patch("mcloop.main._commit", return_value="abc123")
@patch("mcloop.main._has_meaningful_changes", return_value=True)
@patch("mcloop.main.run_checks", return_value=_CHECKS_PASS)
@patch("mcloop.main.run_task")
def test_rate_limit_notifies(
    mock_run, mock_checks, mock_meaningful, mock_commit, mock_checkpoint, mock_notify, tmp_path
):
    """Rate limit detected, notifies warning, waits, then succeeds."""
    md = _make_project(tmp_path, "- [ ] Task\n")
    mock_run.side_effect = [
        _fail_run_result(output="rate limit exceeded", exit_code=1),
        _ok_run_result(),
    ]

    with patch("mcloop.main.wait_for_reset", return_value="claude"):
        with _isolated_git_state():
            result = run_loop(md, max_retries=3, no_audit=True)

    assert result.ok
    assert mock_run.call_count == 2

    # Rate-limit warning + all done (no per-task completion notification)
    calls = _notify_calls(mock_notify)
    assert len(calls) == 2
    assert calls[0][1] == "warning"
    assert "Rate-limited" in calls[0][0]
    assert calls[1] == ("All tasks completed!", "info")


@patch("mcloop.main.time.sleep")
@patch("mcloop.main.notify")
@patch("mcloop.main._checkpoint")
@patch("mcloop.main._commit", return_value="abc123")
@patch("mcloop.main._has_meaningful_changes", return_value=True)
@patch("mcloop.main.run_checks", return_value=_CHECKS_PASS)
@patch("mcloop.main.run_task")
def test_session_limit_polls_then_retries(
    mock_run,
    mock_checks,
    mock_meaningful,
    mock_commit,
    mock_checkpoint,
    mock_notify,
    mock_sleep,
    tmp_path,
):
    """Session limit triggers a 10-minute poll, then retries successfully."""
    md = _make_project(tmp_path, "- [ ] Task\n")
    mock_run.side_effect = [
        _fail_run_result(output="credit balance is too low", exit_code=1),
        _ok_run_result(),
    ]

    with _isolated_git_state():
        result = run_loop(md, max_retries=3, no_audit=True)

    assert result.ok
    assert mock_run.call_count == 2
    assert mock_sleep.call_args_list.count(call(600)) == 1

    calls = _notify_calls(mock_notify)
    assert any("Polling every 10m" in msg for msg, _ in calls)
    # No "retrying" notification — session limit was already reported
    assert not any("Retrying" in msg for msg, _ in calls)
    assert calls[-1] == ("All tasks completed!", "info")


@patch("mcloop.main.notify")
@patch("mcloop.main._checkpoint")
@patch("mcloop.main._commit", return_value="abc123")
@patch("mcloop.main._has_meaningful_changes", return_value=True)
@patch("mcloop.main.run_checks", return_value=_CHECKS_PASS)
@patch("mcloop.main.run_task")
def test_skips_already_checked_no_extra_notifications(
    mock_run, mock_checks, mock_meaningful, mock_commit, mock_checkpoint, mock_notify, tmp_path
):
    """Already-checked items are skipped. No notifications for them."""
    md = _make_project(tmp_path, "- [x] Done already\n- [ ] Still todo\n")
    mock_run.return_value = _ok_run_result()

    with _isolated_git_state():
        result = run_loop(md, no_audit=True)

    assert result.ok
    assert mock_run.call_count == 1

    # Only "All tasks completed" — no per-task notifications
    calls = _notify_calls(mock_notify)
    assert len(calls) == 1
    assert calls[0] == ("All tasks completed!", "info")


_CHECKS_FAIL = CheckResult(passed=False, output="FAILED", command="pytest")


@patch("mcloop.main.notify")
@patch("mcloop.main._checkpoint")
@patch("mcloop.main._commit", return_value="abc123")
@patch("mcloop.main._has_meaningful_changes", return_value=False)
@patch("mcloop.main.run_checks", return_value=_CHECKS_FAIL)
@patch("mcloop.main.run_task")
def test_noop_nonbug_task_fails_terminally_when_checks_fail(
    mock_run, mock_checks, mock_meaningful, mock_commit, mock_checkpoint, mock_notify, tmp_path
):
    """Non-bug zero-diff task fails terminally when the project checks fail.

    No diff plus a red suite means the required end-state is NOT present;
    the task is a terminal failure (no retry), with the check output
    surfaced. The fallthrough now runs the checks before deciding.
    """
    md = _make_project(tmp_path, "- [ ] Already done task\n")
    mock_run.return_value = _ok_run_result()

    result = run_loop(md, max_retries=3)

    assert not result.ok
    # No-op + checks fail is a terminal failure (no retry)
    assert mock_run.call_count == 1
    mock_commit.assert_not_called()
    # The fallthrough now runs the project checks (and they fail) before failing.
    assert mock_checks.call_count >= 1
    content = md.read_text()
    assert_canonical_checkbox(content, "!", "Already done task")
    assert "- [x] T-" not in content

    calls = _notify_calls(mock_notify)
    assert len(calls) == 1
    # R4 = Option B: notify body surfaces [T-NNNNNN] alongside text.
    assert calls[0] == ("Giving up on: [T-000001] Already done task", "error")


@patch("mcloop.main.notify")
@patch("mcloop.main._checkpoint")
@patch("mcloop.main._commit", return_value="abc123")
@patch("mcloop.main._has_meaningful_changes", return_value=False)
@patch("mcloop.main.run_checks", return_value=_CHECKS_PASS)
@patch("mcloop.main.run_task")
def test_noop_nonbug_task_accepted_when_checks_pass(
    mock_run, mock_checks, mock_meaningful, mock_commit, mock_checkpoint, mock_notify, tmp_path
):
    """Non-bug zero-diff task is accepted when the project checks pass.

    A task whose required end-state already exists on disk (produced and
    committed by a prior session, or a "verify the file matches this spec"
    task that correctly found nothing to change) makes no diff. A green
    check suite IS acceptance evidence the end-state exists, so the task is
    checked off rather than failed forever as a no-op.
    """
    md = _make_project(tmp_path, "- [ ] Already done task\n")
    mock_run.return_value = _ok_run_result()

    result = run_loop(md, max_retries=3, no_audit=True)

    assert result.ok
    assert mock_run.call_count == 1
    # The fallthrough runs the project checks before deciding.
    assert mock_checks.call_count >= 1
    content = md.read_text()
    assert_canonical_checkbox(content, "x", "Already done task")

    calls = _notify_calls(mock_notify)
    assert calls == [("All tasks completed!", "info")]


@patch("mcloop.runner.ensure_subscription_preflight")
@patch("mcloop.main.notify")
@patch("mcloop.main._run_audit_fix_cycle")
@patch("mcloop.main._checkpoint")
@patch("mcloop.main._commit", return_value="abc123")
@patch("mcloop.main._has_meaningful_changes", return_value=False)
@patch("mcloop.main.run_checks", return_value=_CHECKS_PASS)
@patch("mcloop.main.run_task")
def test_audit_phase_uses_chain_primary_model(
    mock_run,
    mock_checks,
    mock_meaningful,
    mock_commit,
    mock_checkpoint,
    mock_audit,
    mock_notify,
    mock_preflight,
    tmp_path,
):
    """The post-loop audit runs on the chain's primary model.

    Regression: run_loop's ``model`` param is ``None`` on the normal CLI
    path (callers pass ``chain=`` and leave ``model`` unset). Forwarding
    that ``None`` to ``_run_audit_fix_cycle`` silently ran the audit on the
    default model instead of the configured one. The audit must receive
    ``chain[0].model``.
    """
    md = _make_project(tmp_path, "- [ ] Already done task\n")
    mock_run.return_value = _ok_run_result()
    mock_audit.return_value = AuditResult.no_bugs

    run_loop(md, max_retries=3, chain=[ChainEntry(cli="claude", model="opus")])

    mock_audit.assert_called_once()
    assert mock_audit.call_args.kwargs["model"] == "opus"


@patch("mcloop.main.notify")
@patch("mcloop.main._checkpoint")
@patch("mcloop.main._commit", return_value="abc123")
@patch("mcloop.main._has_meaningful_changes", return_value=False)
@patch("mcloop.main.run_checks", return_value=_CHECKS_PASS)
@patch("mcloop.main.run_task")
def test_zero_diff_verification_task_accepts_on_real_checks_not_prose(
    mock_run,
    mock_checks,
    mock_meaningful,
    mock_commit,
    mock_checkpoint,
    mock_notify,
    tmp_path,
):
    """No file changes are valid when a verify task reports concrete evidence."""
    task_text = (
        "Verify Stage 13 gate: absent section, append, unchanged-TODO, "
        "reopen-DONE, reopen-FAILED, fix-key dedup, text-key dedup, "
        "id assignment, children preserved, field-stability rejection; "
        "ruff, ruff format, mypy strict, full pytest all green."
    )
    md = _make_project(tmp_path, f"- [ ] {task_text}\n")
    mock_run.return_value = _ok_run_result(output="Done.")

    result = run_loop(md, max_retries=3, no_audit=True, stop_after_one=True)

    assert result.ok
    mock_run.assert_called_once()
    mock_commit.assert_not_called()
    mock_checks.assert_called_once_with(tmp_path)
    content = md.read_text()
    assert_canonical_checkbox(content, "x", task_text)

    calls = _notify_calls(mock_notify)
    assert calls == [("Stopped after one task as requested", "info")]


@patch("mcloop.main.notify")
@patch("mcloop.main._checkpoint")
@patch("mcloop.main._commit", return_value="abc123")
@patch("mcloop.main._has_meaningful_changes", return_value=False)
@patch("mcloop.main.run_checks", return_value=_CHECKS_FAIL)
@patch("mcloop.main.run_task")
def test_zero_diff_verification_task_rejects_on_real_check_failure(
    mock_run,
    mock_checks,
    mock_meaningful,
    mock_commit,
    mock_checkpoint,
    mock_notify,
    tmp_path,
):
    task_text = "Run the full suite and confirm the phase closes."
    md = _make_project(tmp_path, f"- [ ] {task_text}\n")
    mock_run.return_value = _ok_run_result(
        output=("T-000001 complete: ruff and pytest passed with all checks green.")
    )

    result = run_loop(md, max_retries=3, no_audit=True)

    assert not result.ok
    mock_run.assert_called_once()
    mock_checks.assert_called_once_with(tmp_path)
    mock_commit.assert_not_called()
    content = md.read_text()
    assert_canonical_checkbox(content, "!", task_text)

    calls = _notify_calls(mock_notify)
    assert calls == [
        ("Giving up on: [T-000001] Run the full suite and confirm the phase closes.", "error")
    ]


@patch("mcloop.main.notify")
@patch("mcloop.main._checkpoint")
@patch("mcloop.main._commit", return_value="abc123")
@patch("mcloop.main._has_meaningful_changes", return_value=False)
@patch("mcloop.main.run_checks", return_value=_CHECKS_FAIL)
@patch("mcloop.main.run_task")
def test_zero_diff_verification_failure_does_not_advance_model_chain(
    mock_run,
    mock_checks,
    mock_meaningful,
    mock_commit,
    mock_checkpoint,
    mock_notify,
    tmp_path,
):
    task_text = "Run the full suite and confirm the phase closes."
    md = _make_project(tmp_path, f"- [ ] {task_text}\n")
    mock_run.return_value = _ok_run_result()

    result = run_loop(
        md,
        max_retries=3,
        no_audit=True,
        chain=[
            ChainEntry(cli="claude", model="opus"),
            ChainEntry(cli="codex", model="gpt-5-codex"),
        ],
    )

    assert not result.ok
    mock_run.assert_called_once()
    assert mock_run.call_args.args[1] == "claude"
    assert mock_run.call_args.kwargs["model"] == "opus"
    mock_checks.assert_called_once_with(tmp_path)
    mock_commit.assert_not_called()


def test_startup_chain_preflight_aborts_only_when_every_tier_fails(tmp_path, monkeypatch):
    """run_loop raises at startup only when no chain tier survives preflight."""
    md = _make_project(tmp_path, "- [ ] Do something\n")
    calls = []

    def fake_preflight(**kwargs):
        calls.append((kwargs["cli"], kwargs["model"]))
        raise SubscriptionPreflightError(
            f"{kwargs['cli']} subscription preflight failed before starting a task.\n"
            "Exit code: 1\n"
            "HTTP 400: model not supported with a ChatGPT account",
            "HTTP 400: model not supported with a ChatGPT account",
        )

    monkeypatch.setattr(
        "mcloop.runner.ensure_subscription_preflight",
        fake_preflight,
    )

    with pytest.raises(SubscriptionPreflightError) as excinfo:
        run_loop(
            md,
            no_audit=True,
            chain=[
                ChainEntry(cli="claude", model="opus"),
                ChainEntry(cli="codex", model="gpt-5-codex"),
            ],
        )

    # Every tier is probed before the hard stop.
    assert calls == [("claude", "opus"), ("codex", "gpt-5-codex")]
    message = str(excinfo.value)
    assert "No usable model chain tier" in message
    assert "tier 1 (claude/opus)" in message
    assert "tier 2 (codex/gpt-5-codex)" in message
    assert "model not supported with a ChatGPT account" in message


@patch("mcloop.main.notify")
@patch("mcloop.main._checkpoint")
@patch("mcloop.main._commit", return_value="abc123")
@patch("mcloop.main._has_meaningful_changes", return_value=False)
@patch("mcloop.main.run_checks", return_value=_CHECKS_PASS)
@patch("mcloop.main.run_task")
def test_bug_task_noop_is_failure_even_when_checks_pass(
    mock_run, mock_checks, mock_meaningful, mock_commit, mock_checkpoint, mock_notify, tmp_path
):
    """Bug task + no file changes: failure even if checks pass.

    A BUGS.md entry asserts the code is broken; a session that exits
    without editing anything has not fixed it, regardless of whether
    checks happen to pass on the unchanged tree.
    """
    md = _make_project(tmp_path, "- [x] Already done plan task\n")
    (tmp_path / "BUGS.md").write_text(canonical_plan_text("## Bugs\n\n- [ ] Fix the thing\n"))
    mock_run.return_value = _ok_run_result()

    result = run_loop(md, max_retries=3)

    assert not result.ok
    assert mock_run.call_count == 1
    mock_commit.assert_not_called()
    # Bug branch short-circuits before run_checks is called on the
    # no-change path. run_checks may still run elsewhere (e.g. not at
    # all here, since the loop exits on terminal failure), but must
    # never be invoked via the no-change code path for a bug task.
    assert mock_checks.call_count == 0

    bugs_content = (tmp_path / "BUGS.md").read_text()
    assert_canonical_checkbox(bugs_content, "!", "Fix the thing")

    calls = _notify_calls(mock_notify)
    assert len(calls) == 1
    # R4 = Option B: notify body surfaces [T-NNNNNN] alongside text.
    assert calls[0] == ("Giving up on: [T-000001] Fix the thing", "error")


@patch("mcloop.main.notify")
@patch("mcloop.main._checkpoint")
@patch("mcloop.main._commit", return_value="abc123")
@patch("mcloop.main._has_meaningful_changes", return_value=False)
@patch("mcloop.main.run_checks", return_value=_CHECKS_PASS)
@patch("mcloop.main.run_task")
def test_noop_nonbug_already_satisfied_accepts_without_new_commit(
    mock_run, mock_checks, mock_meaningful, mock_commit, mock_checkpoint, mock_notify, tmp_path
):
    """An already-satisfied plan task is accepted on green checks without a
    new commit. Zero diff means there is nothing to commit; the green suite
    alone evidences the end-state, so the task is checked off and the loop
    never calls _commit."""
    md = _make_project(tmp_path, "- [ ] Already done plan task\n")
    mock_run.return_value = _ok_run_result()

    result = run_loop(md, max_retries=3, no_audit=True)

    assert result.ok
    assert mock_run.call_count == 1
    # Zero diff => nothing to commit, yet the task is accepted on green checks.
    mock_commit.assert_not_called()
    assert mock_checks.call_count >= 1
    content = md.read_text()
    assert_canonical_checkbox(content, "x", "Already done plan task")


# --- T-000001: cumulative-commit verdict ---


@patch("mcloop.main.notify")
@patch("mcloop.main._checkpoint")
@patch("mcloop.main._commit", return_value="abc123")
@patch(
    "mcloop.main._committed_files_since",
    return_value=["src/feature.py"],
)
@patch("mcloop.main._has_meaningful_changes", return_value=False)
@patch("mcloop.main.run_checks", return_value=_CHECKS_PASS)
@patch("mcloop.main.run_task")
def test_noop_with_prior_commit_marks_task_successful(
    mock_run,
    mock_checks,
    mock_meaningful,
    mock_committed_since,
    mock_commit,
    mock_checkpoint,
    mock_notify,
    tmp_path,
):
    """T-000001: editor exits with no uncommitted diff, but earlier
    attempts of the same task already committed work; cumulative state
    passes the gate -> task is checked off, not flagged [!]."""
    md = _make_project(tmp_path, "- [ ] Already-landed task\n")
    mock_run.return_value = _ok_run_result(
        output="design.py already exists; task is complete; nothing to change"
    )

    result = run_loop(md, max_retries=3, no_audit=True)

    assert result.ok
    assert mock_run.call_count == 1
    # The cumulative-commit branch trusts the prior commit; it does
    # not call _commit (no new staged work) but does verify via run_checks.
    mock_commit.assert_not_called()
    # The first run_checks invocation is the cumulative-commit gate;
    # the phase-boundary suite (called with no changed_files kwarg)
    # may run afterward.
    first_call = mock_checks.call_args_list[0]
    assert first_call.kwargs.get("changed_files") == ["src/feature.py"]
    content = md.read_text()
    assert_canonical_checkbox(content, "x", "Already-landed task")

    calls = _notify_calls(mock_notify)
    assert calls == [("All tasks completed!", "info")]


@patch("mcloop.main.notify")
@patch("mcloop.main._checkpoint")
@patch("mcloop.main._commit", return_value="abc123")
@patch("mcloop.main.run_autofix")
@patch("mcloop.main._has_meaningful_changes", return_value=True)
@patch("mcloop.main.run_checks", return_value=_CHECKS_PASS)
@patch("mcloop.main.run_task")
def test_metadata_only_autofix_guard_accepts_committed_task_work(
    mock_run,
    mock_checks,
    mock_meaningful,
    mock_autofix,
    mock_commit,
    mock_checkpoint,
    mock_notify,
    tmp_path,
):
    """Committed task work since the task baseline must beat metadata-only
    residue in the working tree."""
    md = _make_project(tmp_path, "- [ ] Land work via checkpoint\n")
    _init_repo(tmp_path)

    def _commit_work_then_dirty_metadata(*args, **kwargs):
        project_dir = args[2]
        src_dir = project_dir / "src"
        src_dir.mkdir(exist_ok=True)
        (src_dir / "feature.py").write_text("VALUE = 1\n")
        subprocess.run(["git", "add", "src/feature.py"], cwd=project_dir, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "work"], cwd=project_dir, check=True)
        _dirty_plan_metadata(project_dir / "PLAN.md")
        return _ok_run_result()

    mock_run.side_effect = _commit_work_then_dirty_metadata

    result = run_loop(md, max_retries=3, no_audit=True)

    assert result.ok
    assert mock_run.call_count == 1
    mock_commit.assert_not_called()
    first_call = mock_checks.call_args_list[0]
    assert first_call.kwargs.get("changed_files") == ["src/feature.py"]
    content = md.read_text()
    assert_canonical_checkbox(content, "x", "Land work via checkpoint")

    calls = _notify_calls(mock_notify)
    assert calls == [("All tasks completed!", "info")]


@patch("mcloop.main.notify")
@patch("mcloop.main._checkpoint")
@patch("mcloop.main._commit", return_value="abc123")
@patch("mcloop.main.run_autofix")
@patch("mcloop.main._has_meaningful_changes", return_value=True)
@patch("mcloop.main.run_checks")
@patch("mcloop.main.run_task")
def test_metadata_only_autofix_guard_still_retries_without_committed_work(
    mock_run,
    mock_checks,
    mock_meaningful,
    mock_autofix,
    mock_commit,
    mock_checkpoint,
    mock_notify,
    tmp_path,
):
    """Metadata-only residue with no cumulative committed work still burns
    attempts under the original retry behavior."""
    md = _make_project(tmp_path, "- [ ] Only metadata changes\n")
    _init_repo(tmp_path)

    def _dirty_metadata_only(*args, **kwargs):
        project_dir = args[2]
        _dirty_plan_metadata(project_dir / "PLAN.md")
        return _ok_run_result()

    mock_run.side_effect = _dirty_metadata_only

    result = run_loop(md, max_retries=2, no_audit=True)

    assert not result.ok
    assert mock_run.call_count == 2
    mock_checks.assert_not_called()
    mock_commit.assert_not_called()
    assert mock_run.call_args_list[1].kwargs["prior_errors"] == (
        "Autofix modified metadata-only files"
    )
    content = md.read_text()
    assert_canonical_checkbox(content, "!", "Only metadata changes")


@patch("mcloop.main.notify")
@patch("mcloop.main._checkpoint")
@patch("mcloop.main._commit", return_value="abc123")
@patch(
    "mcloop.main._committed_files_since",
    return_value=["src/feature.py"],
)
@patch("mcloop.main._has_meaningful_changes", return_value=False)
@patch("mcloop.main.run_checks", return_value=_CHECKS_FAIL)
@patch("mcloop.main.run_task")
def test_noop_with_prior_commit_but_failing_gate_marks_failure(
    mock_run,
    mock_checks,
    mock_meaningful,
    mock_committed_since,
    mock_commit,
    mock_checkpoint,
    mock_notify,
    tmp_path,
):
    """T-000001: cumulative commits land but the gate is red -> the
    task must be marked [!], not [x]. The bug fix must not blanket-
    accept any prior commit."""
    md = _make_project(tmp_path, "- [ ] Half-finished task\n")
    mock_run.return_value = _ok_run_result()

    result = run_loop(md, max_retries=3, no_audit=True)

    assert not result.ok
    assert mock_run.call_count == 1
    mock_commit.assert_not_called()
    mock_checks.assert_called_once()
    content = md.read_text()
    assert_canonical_checkbox(content, "!", "Half-finished task")


@patch("mcloop.main.notify")
@patch("mcloop.main._checkpoint")
@patch("mcloop.main._commit", return_value="abc123")
@patch(
    "mcloop.main._committed_files_since",
    return_value=["src/fixed.py"],
)
@patch("mcloop.main._has_meaningful_changes", return_value=False)
@patch("mcloop.main.run_checks", return_value=_CHECKS_PASS)
@patch("mcloop.main.run_task")
def test_noop_bug_task_with_prior_commit_marks_successful(
    mock_run,
    mock_checks,
    mock_meaningful,
    mock_committed_since,
    mock_commit,
    mock_checkpoint,
    mock_notify,
    tmp_path,
):
    """T-000001: a bug task whose fix landed during an earlier attempt
    must not be flagged [!]; the cumulative-commit branch runs before
    the bug-task no-op short-circuit."""
    md = _make_project(tmp_path, "- [x] Already done plan task\n")
    (tmp_path / "BUGS.md").write_text(canonical_plan_text("## Bugs\n\n- [ ] Already-fixed bug\n"))
    mock_run.return_value = _ok_run_result(
        output="bug already fixed in earlier attempt; nothing further to do"
    )

    result = run_loop(md, max_retries=3, no_audit=True)

    assert result.ok
    bugs_content = (tmp_path / "BUGS.md").read_text()
    # Completed bugs are purged from BUGS.md; "[!]" would mean the
    # cumulative-commit branch was bypassed and the bug-task no-op
    # short-circuit fired instead.
    assert "[!]" not in bugs_content
    assert "Already-fixed bug" not in bugs_content


@patch("mcloop.main.notify")
@patch("mcloop.main._checkpoint")
@patch("mcloop.main._commit", return_value="abc123")
@patch("mcloop.main.run_task")
def test_noop_then_checks_fail_is_terminal(
    mock_run, mock_commit, mock_checkpoint, mock_notify, tmp_path
):
    """No file changes + checks fail is terminal — no retry, marked [!]."""
    md = _make_project(tmp_path, "- [ ] Retry task\n")
    mock_run.return_value = _ok_run_result()

    # No changes, checks fail → terminal failure (no retry)
    with (
        patch("mcloop.main._has_meaningful_changes", return_value=False),
        patch("mcloop.main.run_checks", return_value=_CHECKS_FAIL),
    ):
        result = run_loop(md, max_retries=3, no_audit=True)

    assert not result.ok
    assert mock_run.call_count == 1
    mock_commit.assert_not_called()
    content = (md.parent / "PLAN.md").read_text()
    assert_canonical_checkbox(content, "!", "Retry task")

    calls = _notify_calls(mock_notify)
    assert len(calls) == 1
    # R4 = Option B: notify body surfaces [T-NNNNNN] alongside text.
    assert calls[0] == ("Giving up on: [T-000001] Retry task", "error")


@patch("mcloop.main.notify")
@patch("mcloop.main._checkpoint")
@patch("mcloop.main._commit", return_value="abc123")
@patch("mcloop.main._has_meaningful_changes", return_value=False)
@patch("mcloop.main.run_checks", return_value=_CHECKS_FAIL)
@patch("mcloop.main.run_task")
def test_noop_with_max_retries_one(
    mock_run, mock_checks, mock_meaningful, mock_commit, mock_checkpoint, mock_notify, tmp_path
):
    """With max_retries=1, no changes + checks fail immediately marks task as failed."""
    md = _make_project(tmp_path, "- [ ] One-shot task\n")
    mock_run.return_value = _ok_run_result()

    result = run_loop(md, max_retries=1)

    assert not result.ok
    assert mock_run.call_count == 1
    mock_commit.assert_not_called()
    content = (md.parent / "PLAN.md").read_text()
    assert_canonical_checkbox(content, "!", "One-shot task")

    # Only "giving up" — no per-retry notifications
    calls = _notify_calls(mock_notify)
    assert len(calls) == 1
    # R4 = Option B: notify body surfaces [T-NNNNNN] alongside text.
    assert calls[0] == ("Giving up on: [T-000001] One-shot task", "error")


# --- _commit unit tests ---


def _commit_side_effect(*args, **kwargs):
    """Mock subprocess.run for _commit tests.

    Returns returncode=1 for 'git diff --cached --quiet' (staged changes exist),
    returncode=0 for everything else.
    """
    cmd = args[0] if args else kwargs.get("args", [])
    if cmd[:3] == ["git", "diff", "--cached"]:
        return MagicMock(returncode=1, stdout="", stderr="")
    return MagicMock(returncode=0, stdout="", stderr="")


@patch("mcloop.main.subprocess.run", side_effect=_commit_side_effect)
def test_commit_filters_sensitive_files(mock_run, tmp_path):
    """_commit skips sensitive files like _checkpoint does."""
    (tmp_path / ".git").mkdir()

    _commit(tmp_path, "some task")

    commands = [call_args.args[0] for call_args in mock_run.call_args_list]
    assert ["git", "add", "-u"] in commands
    assert ["git", "add", "-A"] not in commands


@patch("mcloop.main.subprocess.run", side_effect=_commit_side_effect)
def test_commit_commits_with_task_message(mock_run, tmp_path):
    """_commit creates a commit with the task text in the message."""
    (tmp_path / ".git").mkdir()

    _commit(tmp_path, "my task description")

    commit_calls = [c for c in mock_run.call_args_list if c.args[0][0:2] == ["git", "commit"]]
    assert len(commit_calls) == 1
    assert any("my task description" in arg for arg in commit_calls[0].args[0])


@patch("mcloop.main.subprocess.run")
def test_commit_pushes_after_commit(mock_run, tmp_path):
    """_commit calls git push after committing when a remote exists."""
    (tmp_path / ".git").mkdir()

    def side_effect(*args, **kwargs):
        cmd = args[0] if args else kwargs.get("args", [])
        if cmd[:3] == ["git", "diff", "--cached"]:
            return MagicMock(returncode=1, stdout="", stderr="")
        result = MagicMock(returncode=0, stderr="")
        result.stdout = "origin\n" if cmd == ["git", "remote"] else ""
        return result

    mock_run.side_effect = side_effect

    _commit(tmp_path, "some task")

    commands = [call_args.args[0] for call_args in mock_run.call_args_list]
    assert ["git", "push"] in commands
    # push must come after commit
    commit_idx = next(i for i, c in enumerate(commands) if c[0:2] == ["git", "commit"])
    push_idx = commands.index(["git", "push"])
    assert push_idx > commit_idx


@patch("mcloop.main.subprocess.run")
def test_commit_skips_push_when_no_remote(mock_run, tmp_path):
    """_commit skips push when no remote is configured."""
    (tmp_path / ".git").mkdir()

    def side_effect(*args, **kwargs):
        cmd = args[0] if args else kwargs.get("args", [])
        if cmd[:3] == ["git", "diff", "--cached"]:
            return MagicMock(returncode=1, stdout="", stderr="")
        return MagicMock(returncode=0, stdout="", stderr="")

    mock_run.side_effect = side_effect

    _commit(tmp_path, "some task")

    commands = [call_args.args[0] for call_args in mock_run.call_args_list]
    assert ["git", "push"] not in commands


@patch("mcloop.main.subprocess.run")
def test_commit_raises_on_nothing_staged(mock_run, tmp_path):
    """_commit raises RuntimeError when nothing is staged."""
    import pytest

    (tmp_path / ".git").mkdir()
    # git diff --cached --quiet returns 0 = nothing staged
    mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")

    with pytest.raises(RuntimeError, match="nothing to commit"):
        _commit(tmp_path, "task")


@patch("mcloop.main.subprocess.run")
def test_commit_raises_on_commit_failure(mock_run, tmp_path):
    """_commit raises RuntimeError when git commit fails."""
    import pytest

    (tmp_path / ".git").mkdir()

    def side_effect(*args, **kwargs):
        cmd = args[0] if args else kwargs.get("args", [])
        if cmd[:3] == ["git", "diff", "--cached"]:
            return MagicMock(returncode=1, stdout="", stderr="")
        if cmd[0:2] == ["git", "commit"]:
            return MagicMock(returncode=1, stdout="", stderr="commit failed")
        return MagicMock(returncode=0, stdout="", stderr="")

    mock_run.side_effect = side_effect

    with pytest.raises(RuntimeError, match="git commit failed"):
        _commit(tmp_path, "task")


@patch("mcloop.main.subprocess.run", side_effect=OSError("git not found"))
def test_commit_propagates_errors(mock_run, tmp_path):
    """_commit propagates exceptions from subprocess calls."""
    import pytest

    (tmp_path / ".git").mkdir()
    with pytest.raises(OSError):
        _commit(tmp_path, "task")


@patch("mcloop.main.notify")
@patch("mcloop.main._checkpoint")
@patch("mcloop.main._commit", return_value="abc123")
@patch("mcloop.main.run_checks", return_value=_CHECKS_PASS)
@patch("mcloop.main.run_task")
def test_all_done_noop(mock_run, mock_checks, mock_commit, mock_checkpoint, mock_notify, tmp_path):
    """All items already checked, loop exits immediately."""
    md = _make_project(tmp_path, "- [x] Done\n- [x] Also done\n")

    result = run_loop(md, no_audit=True)

    assert result.ok
    assert mock_run.call_count == 0

    # Only the final "all done" notification
    calls = _notify_calls(mock_notify)
    assert len(calls) == 1
    assert calls[0] == ("All phases already complete", "info")


# --- _checkpoint unit tests ---


@patch("mcloop.main.subprocess.run")
def test_checkpoint_commits_when_dirty(mock_run, tmp_path):
    """_checkpoint stages and commits when tracked files are modified."""
    (tmp_path / ".git").mkdir()
    dirty_result = MagicMock(returncode=0)
    dirty_result.stdout = "src/foo.py\0"
    dirty_result.stderr = ""
    mock_run.side_effect = lambda args, **kwargs: (
        MagicMock(returncode=1, stdout="", stderr="")
        if args[:3] == ["git", "diff", "--cached"]
        else dirty_result
    )

    _checkpoint(tmp_path)

    from mcloop.git_ops import _GIT_TIMEOUT_S

    assert mock_run.call_count == 6
    assert [c.args[0] for c in mock_run.call_args_list] == [
        ["git", "status", "--porcelain"],
        ["git", "add", "-u"],
        ["git", "ls-files", "--others", "--exclude-standard", "-z"],
        ["git", "--literal-pathspecs", "add", "--", "src/foo.py"],
        ["git", "diff", "--cached", "--quiet"],
        ["git", "commit", "-m", "mcloop: checkpoint"],
    ]
    # Every git call is bounded and non-interactive so a hung remote or a
    # credential prompt cannot wedge the loop.
    for c in mock_run.call_args_list:
        assert c.kwargs["cwd"] == tmp_path
        assert c.kwargs["capture_output"] is True
        assert c.kwargs["text"] is True
        assert c.kwargs["timeout"] == _GIT_TIMEOUT_S
        assert c.kwargs["env"]["GIT_TERMINAL_PROMPT"] == "0"


@patch("mcloop.main.subprocess.run")
def test_checkpoint_skips_when_clean(mock_run, tmp_path):
    """_checkpoint does nothing when there are no tracked modified files."""
    (tmp_path / ".git").mkdir()
    clean_result = MagicMock(returncode=0)
    clean_result.stdout = ""
    clean_result.stderr = ""
    mock_run.return_value = clean_result

    _checkpoint(tmp_path)

    assert mock_run.call_count == 1  # only the git status check


@patch("mcloop.main.subprocess.run", side_effect=OSError("git not found"))
def test_checkpoint_propagates_errors(mock_run, tmp_path):
    """_checkpoint propagates exceptions from subprocess calls."""
    import pytest

    (tmp_path / ".git").mkdir()
    with pytest.raises(OSError):
        _checkpoint(tmp_path)


@patch("mcloop.main.notify")
@patch("mcloop.main._checkpoint")
@patch("mcloop.main._commit", return_value="abc123")
@patch("mcloop.main._has_meaningful_changes", return_value=True)
@patch("mcloop.main.run_checks", return_value=_CHECKS_PASS)
@patch("mcloop.main.run_task")
def test_checkpoint_called_before_loop(
    mock_run, mock_checks, mock_meaningful, mock_commit, mock_checkpoint, mock_notify, tmp_path
):
    """run_loop calls _checkpoint at start and before each task."""
    md = _make_project(tmp_path, "- [ ] Task one\n")
    mock_run.return_value = _ok_run_result()

    run_loop(md, no_audit=True)

    # Called once at start (no next_task) and once before the task
    assert mock_checkpoint.call_count >= 1
    # First call is the initial checkpoint (with verbose=True at startup)
    assert mock_checkpoint.call_args_list[0] == call(tmp_path, verbose=True)


# --- Audit notification tests ---


@patch("mcloop.audit.notify")
@patch("mcloop.audit._save_audit_hash")
@patch("mcloop.audit._should_skip_audit", return_value=False)
@patch("mcloop.audit.run_audit")
def test_audit_notifies_no_bugs(mock_audit, mock_skip, mock_save, mock_notify, tmp_path):
    """Audit cycle sends failure notification when BUGS.md not produced."""
    mock_audit.return_value = _ok_run_result()
    # No BUGS.md written by audit session → treated as failed

    result = _run_audit_fix_cycle(tmp_path, tmp_path / "logs")

    assert result == AuditResult.failed
    calls = _notify_calls(mock_notify)
    assert len(calls) == 1
    assert "failed" in calls[0][0].lower()
    mock_save.assert_not_called()


@patch("mcloop.audit.notify")
@patch("mcloop.audit._save_audit_hash")
@patch("mcloop.audit._should_skip_audit", return_value=False)
@patch("mcloop.audit._commit")
@patch("mcloop.audit._has_meaningful_changes", return_value=True)
@patch("mcloop.audit.run_checks", return_value=_CHECKS_PASS)
@patch("mcloop.audit.run_post_fix_review")
@patch("mcloop.audit.run_bug_fix")
@patch("mcloop.audit.run_bug_verify")
@patch("mcloop.audit.run_audit")
def test_audit_notifies_bugs_fixed(
    mock_audit,
    mock_verify,
    mock_fix,
    mock_review,
    mock_checks,
    mock_meaningful,
    mock_commit,
    mock_save,
    mock_skip,
    mock_notify,
    tmp_path,
):
    """Audit cycle notifies when bugs are found and fixed."""
    # Audit output file moved from BUGS.md to .mcloop/audit-report.md so it
    # does not collide with the standalone BUGS.md bug-backlog checklist.
    bugs_path = tmp_path / ".mcloop" / "audit-report.md"

    def write_bugs(*args, **kwargs):
        bugs_path.parent.mkdir(parents=True, exist_ok=True)
        bugs_path.write_text("# Bugs\n\n## Bug 1\nSomething wrong\n")
        return _ok_run_result()

    mock_audit.side_effect = write_bugs
    mock_verify.return_value = _ok_run_result(output="CONFIRMED: Bug 1")
    mock_fix.return_value = _ok_run_result()
    mock_review.return_value = _ok_run_result(output="LGTM no problems")

    _run_audit_fix_cycle(tmp_path, tmp_path / "logs")

    calls = _notify_calls(mock_notify)
    assert any("Audit complete" in msg for msg, _ in calls)


@patch("mcloop.runner.ensure_subscription_preflight")
@patch("mcloop.main.notify")
@patch("mcloop.main._checkpoint")
@patch("mcloop.main._commit", return_value="abc123")
@patch("mcloop.main._has_meaningful_changes", return_value=False)
@patch("mcloop.main.run_checks", return_value=_CHECKS_PASS)
@patch("mcloop.main.run_task")
def test_single_chain_stall_with_limit_vocabulary_is_not_limit_polled(
    mock_run,
    mock_checks,
    mock_meaningful,
    mock_commit,
    mock_checkpoint,
    mock_notify,
    mock_preflight,
    tmp_path,
):
    """A killed session whose transcript merely CONTAINS limit vocabulary
    must not enter the single-chain limit-poll loop.

    Regression: the non-batch path scanned the FULL transcript with no
    kill-sentinel exclusion, so a single-chain task editing rate-limit
    code that then stalled (exit STALL_EXIT_CODE) was classified as
    session-limited -- attempt refunded, 10-minute sleep, retry,
    forever. The exact unbounded loop already fixed for batches.
    """
    from mcloop.runner import STALL_EXIT_CODE

    md = _make_project(tmp_path, "- [ ] Fix the session limit detector\n")
    mock_run.return_value = _fail_run_result(
        output="working on is_session_limited...\nsession limit reached\nusage cap\n"
        + "unrelated tail line\n" * 20,
        exit_code=STALL_EXIT_CODE,
    )

    with _isolated_git_state():
        result = run_loop(
            md,
            max_retries=2,
            no_audit=True,
            chain=[ChainEntry(cli="claude", model="opus")],
        )

    assert not result.ok
    # A killed editor stops without another attempt or a rate-limit wait.
    assert mock_run.call_count == 1
    assert not any("Polling every" in c.args[0] for c in mock_notify.call_args_list if c.args)


@patch("mcloop.runner.ensure_subscription_preflight")
@patch("mcloop.main.notify")
@patch("mcloop.main._checkpoint")
@patch("mcloop.main.run_task")
def test_sole_tier_persistent_rate_limit_is_bounded(
    mock_run,
    mock_checkpoint,
    mock_notify,
    mock_preflight,
    tmp_path,
):
    """A persistently limit-classified sole tier must not loop forever.

    Regression: the last chain tier is never exhausted on a limit hit
    (real quotas reset), so a session that ALWAYS classified as
    rate-limited cycled indefinitely at one session per cooldown. The
    per-task backstop now exhausts the tier after _MAX_LIMITED_CYCLES
    hits and the task fails normally.
    """
    from mcloop.main import _MAX_LIMITED_CYCLES

    md = _make_project(tmp_path, "- [ ] Some task\n")
    mock_run.return_value = _fail_run_result(
        output="Rate limit exceeded. Please try again later.\n", exit_code=1
    )

    released = []

    def fake_wait(rate_state, notify_fn, enabled_clis=None):
        released.append(1)
        return "claude"

    with (
        _isolated_git_state(),
        patch("mcloop.main.wait_for_reset", side_effect=fake_wait),
        patch("mcloop.main.SESSION_LIMIT_POLL", 0),
    ):
        result = run_loop(
            md,
            max_retries=2,
            no_audit=True,
            chain=[ChainEntry(cli="claude", model="opus")],
        )

    assert not result.ok
    # Bounded: no more sessions than the backstop allows (+ slack).
    assert mock_run.call_count <= _MAX_LIMITED_CYCLES + 2
    assert any(
        "runaway-misclassification backstop" in c.args[0]
        for c in mock_notify.call_args_list
        if c.args
    )


@pytest.mark.parametrize("exit_code", [-102, -103, -104, -200])
@patch("mcloop.main.notify")
@patch("mcloop.main._checkpoint")
@patch("mcloop.main._commit", return_value="abc123")
@patch("mcloop.main._has_meaningful_changes", return_value=True)
@patch("mcloop.main.run_checks", return_value=_CHECKS_PASS)
@patch("mcloop.main.run_task")
def test_killed_editor_is_not_restarted(
    mock_run,
    mock_checks,
    mock_meaningful,
    mock_commit,
    mock_checkpoint,
    mock_notify,
    tmp_path,
    exit_code,
):
    md = _make_project(tmp_path, "- [ ] Blocked editor\n")
    mock_run.return_value = _fail_run_result(exit_code=exit_code)
    with _isolated_git_state():
        result = run_loop(md, max_retries=3, no_audit=True)
    assert not result.ok
    assert mock_run.call_count == 1
    mock_checks.assert_not_called()
