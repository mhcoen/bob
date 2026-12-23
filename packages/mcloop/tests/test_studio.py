"""Real task boundary and progress source, scripted human and no model or remote."""

from __future__ import annotations

import json
import os
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from orchestra.progress import ProgressEvent
from plan_fixtures import canonical_plan_text
from test_args import _run_loop_with_patches

from mcloop import display, studio
from mcloop._planfile_compat import parse


@contextmanager
def folder(root):
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        yield fd
    finally:
        os.close(fd)


def test_callback_report_and_stop_at_boundary(tmp_path):
    plan = tmp_path / "PLAN.md"
    plan.write_text(canonical_plan_text("- [ ] [USER] Inspect result\n- [ ] Another edit\n"))
    (tmp_path / ".git").mkdir()
    recorded = []

    def actor(*args):
        options = display.orchestra_options(
            SimpleNamespace(workflow=lambda name: SimpleNamespace(pattern="review")), "code_edit"
        )
        options["progress_callback"](
            ProgressEvent("state_enter", "inspect", "critic", "scripted", "test", 2, 4, None)
        )
        with folder(tmp_path) as fd:
            view = studio.inspect_run(fd)
            assert view["active"] and view["canStop"]
            assert view["steps"][-1]["actor"] == "critic"
            assert view["steps"][-1]["index"] == "2"
            identity = view["execution"]["id"]
            with pytest.raises(ValueError):
                studio.request_stop(fd, "0" * 32)
            studio.request_stop(fd, identity)
            studio.request_stop(fd, identity)
            assert studio.inspect_run(fd)["requested"]
            recorded.append(identity)
        return "One insertion"

    def unexpected(*args, **kwargs):
        pytest.fail("A stop must prevent the next edit")

    with patch("builtins.input", return_value="yes"):
        result, _ = _run_loop_with_patches(
            plan, {"mcloop.main._handle_user_task": actor, "mcloop.main.run_task": unexpected}
        )
    assert "task boundary" in result.detail
    assert [t.checked for t in parse(plan)] == [True, False]
    assert len(recorded) == 1
    with folder(tmp_path) as fd:
        assert not studio.inspect_run(fd)["active"]
        assert not studio.inspect_run(fd)["pending"]
        with pytest.raises(ValueError):
            studio.request_stop(fd, recorded[0])
    assert display.current.get() is None
    assert not display.boundary_stop_requested()


def test_one_task_applies_to_user_check(tmp_path):
    plan = tmp_path / "PLAN.md"
    plan.write_text(canonical_plan_text("- [ ] [USER] Inspect result\n- [ ] Another edit\n"))
    (tmp_path / ".git").mkdir()
    with patch("builtins.input", return_value="yes"):
        _run_loop_with_patches(
            plan,
            {
                "mcloop.main._handle_user_task": "Observed once",
                "mcloop.main.run_task": AssertionError("Unexpected edit"),
            },
            stop_after_one=True,
        )
    assert [t.checked for t in parse(plan)] == [True, False]


def test_no_next_task_when_a_failure_blocks_the_run():
    rows = studio.plan_rows(
        "## Phase 1: Proof\n- [!] Failed\n- [ ] Other\n", "## Bugs\n- [ ] Pending\n"
    )["tasks"]
    assert len(rows) == 3
    assert not any(t["next"] for t in rows)


def test_notes_are_visible_without_selecting_a_different_task():
    rows = studio.plan_rows(
        "## Phase 1: Proof\n- [ ] Inspect\n  Check the first insertion.\n  - [ ] Nested\n"
    )["tasks"]
    assert rows[0]["body"] == "Check the first insertion."
    assert rows[1]["next"]


def test_display_is_bounded_and_keeps_untrusted_text_out(tmp_path):
    source = display.Display(tmp_path / "example.json")
    for i in range(60):
        source.emit("heartbeat", index=i)
    assert len(json.loads((tmp_path / "display").read_text())["events"]) == 48
    assert not (tmp_path / "example.json").exists()


@pytest.mark.parametrize(("author", "reader"), [("claude", "codex"), ("codex", "claude")])
def test_desktop_requirement_review_uses_an_independent_adapter(
    tmp_path, monkeypatch, author, reader
):
    from pathlib import Path

    from mcloop import task_review
    from mcloop.reviewer import _build_adapter

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(display, "operator", SimpleNamespace(run={"client": author}))
    for doc in ("SPEC.md", "SOFTWARE_DESIGN.md"):
        (tmp_path / doc).write_text("# Documents")
    policy = task_review.load_policy(tmp_path)
    assert policy.base_url == "subscription://" + reader
    adapter = type(_build_adapter("claude_code" if reader == "claude" else reader, ""))
    with patch.object(
        adapter, "invoke", return_value={"output": "checked", "fields": {"exit_code": 0}}
    ) as invoke:
        assert task_review._request_review(policy, {"task": "review this"}) == "checked"
        request = invoke.call_args.args[0].request
        assert "review this" in request.prompt_artifact
        assert not Path(request.external_inputs["project_dir"]).exists()
        invoke.return_value = {"output": "partial", "fields": {"exit_code": 1}}
        with pytest.raises(ValueError, match="incomplete|complete"):
            task_review._request_review(policy, {})
    (tmp_path / ".mcloop").mkdir(exist_ok=True)
    (tmp_path / ".mcloop/config.json").write_text(json.dumps({"task_review": {"model": "custom"}}))
    with pytest.raises(ValueError, match="specifies a reviewer"):
        task_review.load_policy(tmp_path)
