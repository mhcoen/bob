"""Exercise the real plan parser, scheduler, phase transitions and check-off path."""

from unittest.mock import patch

import pytest
from plan_fixtures import canonical_plan_text
from test_declared_acceptance import _loop_patches

from mcloop._planfile_compat import parse
from mcloop.checks import CheckResult
from mcloop.main import ChainEntry, run_loop


@pytest.fixture
def run(tmp_path):
    (tmp_path / "logs").mkdir()
    plan = tmp_path / "PLAN.md"

    def execute(text=None, *, command="pytest", one=False):
        if text is not None:
            plan.write_text(canonical_plan_text(text))
        with (
            _loop_patches(tmp_path),
            patch("mcloop.main.run_checks", return_value=CheckResult(True, "", command)),
            patch("mcloop.main._checkpoint"),
            patch("mcloop.main._run_build") as build,
        ):
            build.return_value.passed = True
            status = run_loop(
                plan,
                max_retries=1,
                no_audit=True,
                stop_after_one=one,
                chain=[ChainEntry(cli="test-cli", model=None)],
            )
        return status, parse(plan), build.call_count

    return execute


@pytest.mark.parametrize(
    "count,expected,passed",
    [
        ("1", "present", True),
        ("0", "present", False),
        ("0", "absent", True),
        ("1", "absent", False),
        ("bad", "absent", False),
        (RuntimeError("inspection denied"), "absent", False),
        ("1", "unknown", False),
    ],
)
def test_window_requires_matching_observation(run, count, expected, passed):
    with patch("mcloop.app_interact._run_osascript", side_effect=[count]):
        status, tasks, builds = run(f"- [ ] [AUTO:window_exists] Recorder [expect: {expected}]\n")
    assert status.ok == passed
    assert tasks[0].checked == passed
    assert builds == int(passed)


@pytest.mark.parametrize("prior", ["[USER] Inspect", "[AUTO:run_cli] true"])
def test_old_checkbox_cannot_close_another_phase_or_survive_resume(run, prior):
    text = (
        f"## Phase 1: Previous\n\n- [x] {prior}\n\n"
        "## Phase 2: Current\n\n- [ ] Capture baseline without modifying files.\n"
    )
    for plan in (text, None):
        result, tasks, builds = run(plan)
        assert not result.ok
        assert not tasks[-1].checked
        assert builds == 0


def test_prechecked_observation_is_not_evidence_even_in_this_phase(run):
    result, tasks, builds = run(
        "- [x] [AUTO:screenshot] Recorder\n- [ ] Capture baseline without modifying files.\n",
        one=True,
    )
    assert not result.ok and not tasks[-1].checked and builds == 0


def test_unasserted_screenshot_does_not_close_phase(run):
    with patch("mcloop.app_interact.screenshot_window"):
        result, tasks, builds = run("- [ ] [AUTO:screenshot] Recorder\n")
    assert not result.ok and not tasks[0].checked and builds == 0


def test_readonly_setup_followed_by_executed_proof(run):
    result, tasks, builds = run(
        "- [ ] Capture baseline without modifying files.\n- [ ] [AUTO:run_cli] true\n"
    )
    assert result.ok and all(t.checked for t in tasks) and builds == 1


def test_no_check_commands_cannot_satisfy_declared_pytest(run):
    result, tasks, builds = run("- [ ] Verify [accept: pytest]\n", command="(none)")
    assert not result.ok and not tasks[0].checked and builds == 0


def test_each_phase_needs_fresh_evidence(run):
    result, tasks, builds = run(
        "## Phase 1: Previous\n\n- [ ] [AUTO:run_cli] true\n\n"
        "## Phase 2: Current\n\n- [ ] Capture baseline without modifying files.\n"
    )
    assert not result.ok and tasks[0].checked and not tasks[1].checked and builds == 1


def test_no_expectation_stays_pending(run):
    with patch("mcloop.app_interact.window_exists", return_value=True):
        status, tasks, builds = run("- [ ] [AUTO:window_exists] Recorder\n")
    assert not status.ok and not tasks[0].checked and builds == 0
    assert "expect: present" in status.detail


def test_waiver_does_not_prove_phase(run):
    result, tasks, builds = run(
        "## Phase 1: Current\n\n"
        "- [x] T-000001: Evidence from earlier run\n"
        "- [ ] T-000002: Skip [accept: waived: reason; covered-by=T-000001]\n"
    )
    assert not result.ok and not tasks[1].checked and builds == 0


def test_fresh_nested_evidence_counts(run):
    result, tasks, builds = run("- [ ] Group\n  - [ ] [AUTO:run_cli] true\n")
    assert result.ok and tasks[0].checked and builds == 1


def test_user_can_supply_actual_evidence(run):
    with patch("builtins.input", side_effect=["Reopened document contains data", "", "yes"]):
        result, tasks, builds = run("- [ ] [USER] Inspect the reopened document\n")
    assert result.ok and tasks[0].checked and builds == 1


@pytest.mark.parametrize(
    "response", ["", "STATUS: OK", "exit_code: 1\nSTATUS: OK", "exit_code: 0\nSTATUS: TIMEOUT"]
)
def test_no_inferred_cli_success(run, response):
    with patch("mcloop.main._handle_auto_task", return_value=response):
        result, tasks, builds = run("- [ ] [AUTO:run_cli] true\n")
    assert not result.ok and not tasks[0].checked and builds == 0


def test_existing_app_neither_replayed_nor_killed(tmp_path):
    from mcloop.investigate_cmd import _launch_app_verification

    with (
        patch("mcloop.investigate_cmd.detect_run", return_value="open Recorder.app"),
        patch("mcloop.investigate_cmd.detect_app_type", return_value="gui"),
        patch("mcloop.process_monitor") as monitor,
    ):
        monitor.pgrep.return_value = [10]
        assert "already running" in _launch_app_verification(tmp_path)
        monitor.run_gui.assert_not_called()
        monitor.kill.assert_not_called()


def test_replacement_is_not_accepted_or_killed(tmp_path):
    from mcloop.investigate_cmd import _launch_app_verification
    from mcloop.process_monitor import GUIResult

    with (
        patch("mcloop.investigate_cmd.detect_run", return_value="open Recorder.app"),
        patch("mcloop.investigate_cmd.detect_app_type", return_value="gui"),
        patch("mcloop.process_monitor") as monitor,
    ):
        monitor.pgrep.side_effect = [[], [22], [22]]
        monitor.run_gui.return_value = GUIResult(False, False, 1.0, pid=11)
        assert "no longer uniquely identified" in _launch_app_verification(tmp_path)
        monitor.kill.assert_not_called()


@pytest.mark.parametrize("checks", [[], [{"status": "skipped"}], [{"status": "failed"}]])
def test_zero_exit_cannot_override_negative_check_report(run, checks):
    import json

    from mcloop.process_monitor import CLIResult

    reply = CLIResult(0, json.dumps({"checks": checks}), False, 1.0)
    with patch("mcloop.process_monitor.run_cli", return_value=reply):
        status, tasks, builds = run("- [ ] [AUTO:run_cli] verify\n")
    assert not status.ok and not tasks[0].checked and builds == 0


def test_missing_page_target_is_not_an_observation():
    from mcloop.investigate_cmd import _dispatch_auto_action

    assert _dispatch_auto_action("page_text", "").startswith("ERROR:")


def test_replay_rejects_window_mismatch():
    from mcloop.investigate_cmd import _replay_repro_steps

    step = {"action": "window_exists", "args": "Recorder", "expect": "present"}
    with patch("mcloop.app_interact.window_exists", return_value=False):
        assert _replay_repro_steps([step])[0].startswith("ERROR:")


def test_checked_children_do_not_approve_a_required_parent_verdict(run):
    with patch("builtins.input", side_effect=[""]):
        result, tasks, builds = run("- [ ] [USER] Inspect document\n  - [ ] [AUTO:run_cli] true\n")
    assert not result.ok and not tasks[0].children[0].checked
    assert "own child task" in result.detail
    assert not tasks[0].checked and builds == 0


def test_batch_cannot_bypass_child_expectations(run):
    with patch("mcloop.main._run_batch") as batch:
        result, tasks, builds = run(
            "- [ ] [BATCH] Group\n"
            "  - [ ] Child A [accept: command-exit: false]\n"
            "  - [ ] Child B [accept: command-exit: true]\n"
        )
    batch.assert_not_called()
    assert not result.ok and not tasks[0].children[0].checked and builds == 0
