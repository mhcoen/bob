"""Separate task execution from phase evidence. Checkboxes alone are never proof."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum, auto

from mcloop._planfile_compat import Task
from mcloop.checks import CheckResult


class Verdict(Enum):
    PASSED = auto()
    FAILED = auto()
    UNAVAILABLE = auto()
    OBSERVED = auto()


def execution_failed(response: str) -> bool:
    """Read the monitor header, never status-like text printed by the program."""
    lines = response.splitlines()
    if not lines or not lines[0].strip() or lines[0].startswith("ERROR:"):
        return True
    if lines[0].startswith("exit_code:"):
        return lines[:2] != ["exit_code: 0", "STATUS: OK"]
    if lines[0].startswith("STATUS:"):
        return lines[0] != "STATUS: OK"
    return False


def evaluate_auto(task: Task, action: str, args: str, response: str) -> tuple[Verdict, str]:
    """Evaluate only the action's own result, never an assertion in its output."""
    if not response.strip() or response.startswith("ERROR:"):
        return Verdict.UNAVAILABLE, response or "No observation returned"
    expected = [value for key, value in task.annotations if key == "expect"]
    if action == "window_exists":
        if expected not in (["present"], ["absent"]):
            return Verdict.UNAVAILABLE, "Specify [expect: present] or [expect: absent]"
        prefix = f"window_exists({args.strip()}): "
        if response not in (prefix + "True", prefix + "False"):
            return Verdict.UNAVAILABLE, "Could not determine whether the window exists"
        actual = "present" if response == prefix + "True" else "absent"
        if expected[0] != actual:
            return Verdict.FAILED, f"Expected {expected[0]}, observed {actual}"
        return Verdict.PASSED, response
    if expected:
        return Verdict.UNAVAILABLE, f"Unsupported expectation for {action}"
    if execution_failed(response):
        return Verdict.FAILED, response
    if action == "run_cli":
        if not response.startswith("exit_code:"):
            return Verdict.UNAVAILABLE, "Missing command exit status"
        return Verdict.PASSED, response
    # A click, image, navigation, launch or text dump proves only execution.
    return Verdict.OBSERVED, response


def require_executed(check: CheckResult) -> CheckResult:
    """A neutral scoped check result cannot stand in for executed acceptance."""
    if check.passed and (not check.command.strip() or check.command.strip() == "(none)"):
        return CheckResult(False, "No check ran. Specify a check or a USER verdict.", "(none)")
    return check


def _key(task: Task) -> tuple[str, str | None, str, str]:
    # The adapter includes action, flags and annotations in text.
    return task.stage, task.task_id, task.text, task.body


@dataclass
class PhaseEvidence:
    """Keep only checks actually passed in this invocation and still in the plan."""

    passed: set[tuple[str, str | None, str, str]] = field(default_factory=set)

    def record(self, task: Task) -> None:
        self.passed.add(_key(task))

    def verified(self, stage: str, tasks: list[Task]) -> bool:
        return any(t.stage == stage and t.checked and _key(t) in self.passed for t in tasks)

    def needs_proof(self, task: Task, tasks: list[Task]) -> bool:
        """Leave a final unverified task pending, even with --stop-after-one."""
        return not self.verified(task.stage, tasks) and not any(
            t is not task and t.stage == task.stage and not t.checked and not t.children
            for t in tasks
        )
