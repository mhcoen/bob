"""Local Git only. Exercise the publication boundary independently of Home."""

from pathlib import Path
from types import SimpleNamespace

import pytest
from bob_tools.json_state import read_json_object
from plan_fixtures import canonical_plan_text

from mcloop import completion, delivery, display, managed
from mcloop._planfile_compat import find_next, parse
from mcloop.desktop import destination, fingerprint, fix_options
from mcloop.display import PublicationPaused
from mcloop.managed import Candidate, command, publish


@pytest.fixture
def history(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    root = tmp_path / "checkout"
    remote = tmp_path / "remote.git"
    root.mkdir()
    command(root, "init", "-q", "-b", "main")
    command(root, "config", "user.name", "Offline")
    command(root, "config", "user.email", "offline@example.invalid")
    command(root, "init", "-q", "--bare", str(remote))
    command(root, "remote", "add", "origin", str(remote))
    (root / "task").write_text("before")
    command(root, "add", "task")
    command(root, "commit", "-qm", "Before")
    command(root, "push", "-qu", "origin", "main")
    state = dict(target=destination(root))
    (root / "task").write_text("after")
    command(root, "commit", "-qam", "Verified task")
    revision = command(root, "rev-parse", "HEAD").decode().strip()
    return root, remote, revision, SimpleNamespace(run=state, publish=state.update)


def reject(remote: Path):
    hook = remote / "hooks/pre-receive"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o700)
    return hook


def test_delivery_releases_only_the_approved_plan(history):
    root, _, revision, session = history
    session.folder = root.parent
    session.run.update(id="test", before=revision, branch="main", documents=["PLAN.md"])
    plan = root / "PLAN.md"
    plan.write_text(canonical_plan_text("# Plan\n\n- [ ] First\n- [ ] Second\n"))
    (root / "task").write_text("personal edit")
    with Candidate(session, root) as work:
        # Even if the user cleans up an unrelated edit, the original exclusion
        # must survive the first delivery. A full refresh would forget it.
        command(root, "restore", "--", "task")
        checklist = work.path / "PLAN.md"
        for label in ("First", "Second"):
            task = find_next(parse(checklist))
            assert task and task.text == label
            work.complete(label, [task], checklist)
            with pytest.raises(RuntimeError, match="Preserved task"):
                work.guard_paths({"task"})
        assert plan.read_text().count("[x]") == 2
        assert command(root, "rev-parse", "HEAD~2").decode().strip() == revision


@pytest.mark.parametrize("save", ["atomic", "in-place", "new", "delete", "plan", "staged"])
def test_personal_save_after_last_guard_stops_delivery(history, save):
    root, remote, base, session = history
    session.folder = root.parent
    session.run.update(id="race", before=base, branch="main", documents=["PLAN.md"], push=True)
    plan = root / "PLAN.md"
    plan.write_text(canonical_plan_text("# Plan\n\n- [ ] Edit task\n"))
    approved = plan.read_bytes()
    name = {"new": "new.txt", "plan": "PLAN.md"}.get(save, "task")
    personal = b"my last-second save\n"
    saved = []

    def save_at_delivery(**fields):
        session.run.update(fields)
        if fields.get("install"):
            target = root / name
            if save == "atomic":
                draft = root / "draft"
                draft.write_bytes(personal)
                draft.replace(target)
            else:
                target.write_bytes(personal)
            if save == "staged":
                command(root, "add", name)
            saved.append(command(root, "ls-files", "--stage", "-z"))

    session.publish = save_at_delivery
    with Candidate(session, root) as work:
        checklist = work.path / "PLAN.md"
        if save == "delete":
            (work.path / name).unlink()
        else:
            (work.path / name).write_text("assistant change\n")
        with pytest.raises(RuntimeError, match="Preserved"):
            work.complete("Edit task", parse(checklist), checklist)
        assert (root / name).read_bytes() == personal
        assert saved == [command(root, "ls-files", "--stage", "-z")]
        assert plan.read_bytes() == (personal if name == "PLAN.md" else approved)
        assert command(root, "rev-parse", "HEAD").decode().strip() == base
        assert (
            command(remote, "rev-parse", "main").decode().strip() == session.run["target"]["tip"]
        )
        assert not session.run.get("install")
        assert not session.run.get("delivery")


@pytest.mark.parametrize(
    "save", ["before-move", "replace", "open-file", "stage-only", "during-rollback"]
)
def test_save_while_transferring_files(history, monkeypatch, save):
    root, _, base, session = history
    session.folder = root.parent
    session.run.update(id="transfer", before=base, branch="main", documents=["PLAN.md"])
    plan = root / "PLAN.md"
    approved = canonical_plan_text("# Plan\n\n- [ ] Edit task\n").encode()
    plan.write_bytes(approved)
    source = root / "task"
    personal = b"saved at handoff\n"
    move = delivery._move
    fired = False

    def race(incoming, fd, leaf):
        nonlocal fired
        if incoming == "task" and save == "before-move" and not fired:
            # The destination was just stat'ed. Replace it at the syscall boundary.
            fired = True
            draft = root / "draft"
            draft.write_bytes(personal)
            draft.replace(source)
        if leaf == "task" and not fired:
            fired = True
            assert not source.exists()
            assert b"[x]" in plan.read_bytes()
            assert plan.stat().st_nlink == 1
            if save == "open-file":
                stream.write(personal)
                stream.truncate()
                stream.flush()
            elif save == "stage-only":
                source.write_bytes(personal)
                command(root, "add", "task")
                source.unlink()
            else:
                source.write_bytes(personal)
                if save == "during-rollback":
                    plan.write_bytes(b"personal plan\n")
        move(incoming, fd, leaf)

    monkeypatch.setattr(delivery, "_move", race)
    with Candidate(session, root) as work, source.open("r+b") as stream:
        checklist = work.path / "PLAN.md"
        (work.path / "task").write_text("assistant change\n")
        with pytest.raises(RuntimeError, match="Preserved|Git read-tree failed"):
            work.complete("Edit task", parse(checklist), checklist)
        assert fired
        assert command(root, "rev-parse", "HEAD").decode().strip() == base
        assert command(root, "show", ":task") == (personal if save == "stage-only" else b"after")
        assert source.read_bytes() == (b"after" if save == "stage-only" else personal)
        assert plan.read_bytes() == (b"personal plan\n" if save == "during-rollback" else approved)
        assert not session.run.get("install")


def test_failed_work_does_not_replace_personal_save(history, monkeypatch):
    root, _, base, session = history
    session.folder = root.parent
    session.run.update(id="failed", before=base, branch="main", documents=[])
    with Candidate(session, root) as work:
        work.record.touch()
        (work.path / "task").write_text("failed edit")
        guard = work.guard_paths

        def save(names):
            guard(names)
            (root / "task").write_bytes(b"personal")

        monkeypatch.setattr(work, "guard_paths", save)
        work.preserve()
        assert not session.run["availableInCode"]
        assert (root / "task").read_bytes() == b"personal"
        assert (work.path / "task").read_text() == "failed edit"
        assert not command(root, "diff", "--cached")


@pytest.mark.parametrize("case", ["replacement", "two-saves", "manual", "stage-interrupted"])
def test_recover_interrupted_handoff(history, monkeypatch, case):
    root, _, base, session = history
    session.folder = root.parent
    session.run.update(id="handoff", before=base, branch="main", documents=["PLAN.md"], push=False)
    plan = root / "PLAN.md"
    plan.write_text(canonical_plan_text("# Plan\n\n- [ ] First\n"))
    source = root / "task"
    if case == "manual":
        source.write_text("selected change\n")
        session.run["selected"] = [o["id"] for o in fix_options(root) if o["path"] == "task"]

    class Stopped(BaseException):
        pass

    def stop(*args, **kwargs):
        raise Stopped

    move = delivery._move

    def interrupt(leaf, fd, target):
        if leaf == "task" and case == "two-saves":
            source.write_text("first save")
        move(leaf, fd, target)
        if leaf == ("PLAN.md" if case == "manual" else "task"):
            stop()

    with completion.project_owner(root):
        with (
            pytest.raises(Stopped),
            Candidate(session, root) as work,
            monkeypatch.context() as patch,
        ):
            session.candidate = work
            patch.setattr(display, "operator", session)
            patch.setattr(delivery, "_move", interrupt)
            patch.setattr(delivery, "_undo", stop)
            if case == "manual":
                work.prepare_manual()
            else:
                (work.path / "task").write_text("verified change")
            checklist = work.path / "PLAN.md"
            tasks = parse(checklist)
            completion.Completion.begin(
                work.path, checklist, tasks, command="test", output="ok", baseline=base
            )
            work.complete("First", tasks, checklist)
        scratch = root / ".git" / session.run["handoff"]["directory"]
        revision = session.run["install"]["revision"]
        if case == "replacement":
            replacement = scratch / "after/task"
            replacement.write_text("unexpected change")
            with pytest.raises(ValueError, match="replacement changed"):
                managed.finish_delivery(root, session.folder, session.run)
            assert (scratch / "old/task").read_text() == "after"
            replacement.write_text("verified change")
        if case == "two-saves":
            source.write_text("second save")
            with pytest.raises(ValueError, match="Two saved versions"):
                managed.finish_delivery(root, session.folder, session.run)
            assert source.read_text() == "second save"
            assert (scratch / "old/task").read_text() == "first save"
            assert command(root, "rev-parse", "HEAD").decode().strip() == base
            assert not command(root, "diff", "--cached")
            return
        if case == "manual":
            source.write_text("later save")
        if case == "stage-interrupted":
            with monkeypatch.context() as patch:
                patch.setattr(managed, "store", stop)
                with pytest.raises(Stopped):
                    managed.finish_delivery(root, session.folder, session.run.copy())
            assert command(root, "show", ":task") == b"verified change"
            source.write_text("later save")
        managed.finish_delivery(root, session.folder, session.run)
        assert command(root, "rev-parse", "HEAD").decode().strip() == revision
        assert not command(root, "diff", "--cached")
        assert not scratch.exists()
        assert not session.run.get("handoff")
        assert plan.read_text().count("[x]") == 1
        if case in ("manual", "stage-interrupted"):
            assert source.read_text() == "later save"
        if case == "manual":
            assert command(root, "show", "HEAD:task") == b"selected change\n"
        completion.require_reconciled(root)


def test_recovery_interrupted_after_ref_and_first_receipt_write(history, monkeypatch):
    root, _, base, session = history
    session.folder = root.parent
    session.run.update(id="test", before=base, branch="main", documents=["PLAN.md"], push=False)
    plan = root / "PLAN.md"
    plan.write_text(canonical_plan_text("# Plan\n\n- [ ] First\n"))

    def stop_before_ref(directory, *args, **kwargs):
        if args[0] == "update-ref":
            raise RuntimeError("interrupted")
        return command(directory, *args, **kwargs)

    with completion.project_owner(root):
        with (
            pytest.raises(RuntimeError, match="interrupted"),
            Candidate(session, root) as work,
            monkeypatch.context() as patch,
        ):
            session.candidate = work
            patch.setattr(display, "operator", session)
            patch.setattr(managed, "command", stop_before_ref)
            checklist = work.path / "PLAN.md"
            tasks = parse(checklist)
            receipt = completion.Completion.begin(
                work.path, checklist, tasks, command="test", output="ok", baseline=base
            )
            work.complete("First", tasks, checklist)
        revision = session.run["install"]["revision"]
        # Simulate losing the recovery process after the first receipt transition.
        command(root, "update-ref", "refs/heads/main", revision, base)
        receipt.advance("commit_returned", commit_hash=revision)
        history_before = command(root, "reflog", "show", "main")
        managed.finish_delivery(root, session.folder, session.run)
        assert command(root, "reflog", "show", "main") == history_before
        assert not session.run["install"] and not session.run["delivery"]
        completion.require_reconciled(root)
        events = read_json_object(receipt.path)["observations"]
        assert [event["stage"] for event in events] == [
            "verified",
            "commit_returned",
            "plan_updated",
            "settled",
        ]
        assert events[2]["plan_after"] == plan.read_text()


def test_retry_exact_local_commit(history):
    root, remote, revision, session = history
    hook = reject(remote)
    with pytest.raises(PublicationPaused):
        publish(session, root, revision)
    intent = session.run["delivery"]
    assert intent["revision"] == revision
    assert intent["target"] == session.run["target"]
    hook.unlink()
    publish(session, root, revision)
    assert session.run["delivery"] is None
    assert command(remote, "rev-parse", "main").decode().strip() == revision
    assert command(root, "rev-list", "--count", "HEAD").strip() == b"2"


def test_remote_move_during_pause_is_not_overwritten(history):
    root, remote, revision, session = history
    original = session.run["target"]["tip"]
    # Simulate a different Mac pushing from the same starting revision.
    other = root.parent / "other"
    command(root, "clone", "-q", "--branch", "main", str(remote), str(other))
    (other / "task").write_text("from another Mac")
    command(
        other,
        "-c",
        "user.name=Offline",
        "-c",
        "user.email=offline@example.invalid",
        "commit",
        "-qam",
        "Other work",
    )
    command(other, "push", "-q", "origin", "main")
    moved = command(remote, "rev-parse", "main")
    assert moved.decode().strip() != original
    with pytest.raises(PublicationPaused, match="history changed"):
        publish(session, root, revision)
    assert command(remote, "rev-parse", "main") == moved
    assert session.run["delivery"]["revision"] == revision


def test_preview_tracks_index_even_with_same_status(history):
    root, _, revision, _ = history
    path = root / "task"
    path.write_text("mine")
    command(root, "add", "task")
    path.write_text("unstaged")
    first = fingerprint(root, "")
    assert first["outgoing"] == [revision + " Verified task"]
    command(root, "restore", "--staged", "--source=HEAD~", "--", "task")
    second = fingerprint(root, "")
    assert first["dirty"] == second["dirty"]
    assert first["token"] != second["token"]


@pytest.fixture
def reviewed(history):
    import json

    from duplo.review_policy import render_design

    root, remote, base, session = history
    fixture = Path(__file__).parents[2] / "duplo/tests/fixtures/review_v1.json"
    example = json.loads(fixture.read_text())["accepted"]
    (root / ".duplo").mkdir()
    (root / ".duplo/software-design.json").write_text(
        json.dumps(dict(schema_version=1, attempts=[example["design"]]))
    )
    (root / ".duplo/design-plan.json").write_text(json.dumps(example["plan"]))
    (root / "SPEC.md").write_text(example["spec"])
    (root / "SOFTWARE_DESIGN.md").write_text(render_design(example["design"]))
    (root / "PLAN.md").write_text(example["plan"]["candidate"])
    session.folder = root.parent
    preview = fingerprint(root, "")
    session.run.update(
        id="reviewed",
        before=base,
        branch="main",
        push=False,
        documents=preview["documents"],
        review=preview["review"],
    )
    return root, remote, base, session


def test_reviewed_completion_and_automatic_check_across_restart(reviewed, monkeypatch):
    root, remote, base, session = reviewed
    monkeypatch.setattr(display, "operator", session)
    with Candidate(session, root) as work:
        session.candidate = work
        checklist = work.path / "PLAN.md"
        task = find_next(parse(checklist))
        receipt = completion.Completion.begin(
            work.path, checklist, [task], command="check", output="pass", baseline=base
        )
        revision = work.complete("first", [task], checklist)
        receipt.advance("commit_returned", commit_hash=revision)
        receipt.advance("plan_updated", plan_after=checklist.read_text())
        receipt.advance("settled", ledger="verified")
    assert fingerprint(root, "")["review"] == session.run["review"]
    session.run.update(before=revision, documents=[], id="second")
    with Candidate(session, root) as work:
        session.candidate = work
        checklist = work.path / "PLAN.md"
        task = find_next(parse(checklist))
        assert task.task_id == "T-000002"
        work.complete("second", [task], checklist, reason="AUTO run_cli passed")
        work.deliver()
    assert fingerprint(root, "")["review"] == session.run["review"]
    assert (root / "PLAN.md").read_text().count("[x]") == 2
    command(root, "restore", "--source", "HEAD^", "--", "PLAN.md")
    assert "reconciliation" in fingerprint(root, "")["review"]["blocked"]


def test_reviewed_change_before_local_delivery(reviewed):
    root, remote, base, session = reviewed
    with pytest.raises(ValueError, match="SPEC.md changed"):
        with Candidate(session, root) as work:
            checklist = work.path / "PLAN.md"
            (root / "SPEC.md").write_text("New requirement")
            work.complete("first", [find_next(parse(checklist))], checklist)
    assert work.path.exists()
    assert command(root, "rev-parse", "HEAD").decode().strip() == base
    assert "[x]" not in (root / "PLAN.md").read_text()


def test_reviewed_change_after_local_delivery_holds_retry(reviewed):
    root, remote, base, session = reviewed
    with Candidate(session, root) as work:
        checklist = work.path / "PLAN.md"
        revision = work.complete(
            "one", [find_next(parse(checklist))], checklist, reason="Confirmed"
        )
        spec = root / "SPEC.md"
        original = spec.read_text()
        spec.write_text("Changed")
        with pytest.raises(PublicationPaused, match="SPEC.md changed"):
            publish(session, root, revision)
        spec.write_text(original)
        with pytest.raises(PublicationPaused, match="renewed verification"):
            publish(session, root, revision)
    assert session.run["held"]
    assert command(remote, "rev-parse", "main").decode().strip() == session.run["target"]["tip"]


def test_held_range_requires_passing_checks_and_independent_review(reviewed, monkeypatch):
    from mcloop import checks, task_review

    root, _, _, session = reviewed
    session.run.update(client="claude")
    with Candidate(session, root) as work:
        plan = work.path / "PLAN.md"
        revision = work.complete("one", [find_next(parse(plan))], plan, reason="Confirmed")
    session.run.update(
        id="next", mode="reverify", before=revision, documents=[], heldRevision=revision
    )
    monkeypatch.setattr(display, "operator", session)
    with Candidate(session, root) as work:
        session.candidate = work
        monkeypatch.setattr(
            checks, "run_checks", lambda *a, **k: checks.CheckResult(True, "", "(none)")
        )
        with pytest.raises(ValueError, match="failed verification"):
            work.reverify_held()
        monkeypatch.setattr(
            checks, "run_checks", lambda *a, **k: checks.CheckResult(True, "OK", "test")
        )

        def review(path, policy, *args, **kwargs):
            assert policy.model == "codex/subscription"
            return task_review.TaskReview(True, "passed")

        monkeypatch.setattr(task_review, "review_task", review)
        work.reverify_held()
        assert session.run["reverified"] == revision


def test_orphan_needs_explicit_standalone(reviewed):
    from mcloop import review_guard

    root, _, _, _ = reviewed
    (root / ".duplo/design-plan.json").unlink()
    assert review_guard.snapshot(root)["standaloneAvailable"]
    (root / ".duplo/reviewed-plan").touch()
    assert "standaloneAvailable" not in review_guard.snapshot(root)
    assert "blocked" in review_guard.snapshot(root)


PRIVATE_SETTINGS = (".duplo/duplo.json", ".mcloop/config.json")


@pytest.mark.parametrize("name", PRIVATE_SETTINGS)
def test_held_private_settings_must_be_untracked_or_clean(history, name):
    from mcloop import desktop

    root, _, held, session = history
    target = session.run["target"]
    path = root / name
    path.parent.mkdir(exist_ok=True)
    path.write_text("{}")
    command(root, "add", name)
    with pytest.raises(ValueError, match="staged") as error:
        desktop.held_tip(root, held, target, destination(root))
    assert name in str(error.value)
    command(root, "commit", "-qm", "Track project settings")
    path.write_text('{"changed":true}')
    with pytest.raises(ValueError, match="reviewed documents") as error:
        desktop.held_tip(root, held, target, destination(root))
    assert name in str(error.value)


@pytest.mark.parametrize("advanced", [False, True])
def test_publish_held_without_dispatch(reviewed, monkeypatch, advanced):
    from mcloop import checks, desktop, main, task_review

    root, remote, _, session = reviewed
    session.run.update(client="claude")
    with Candidate(session, root) as work:
        plan = work.path / "PLAN.md"
        revision = work.complete("last", [find_next(parse(plan))], plan, reason="Confirmed")
    for name in (
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "CODEX_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "OPENROUTER_API_KEY",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(root)
    spec = root / "SPEC.md"
    before = spec.read_text()
    spec.write_text("Changed")
    with pytest.raises(PublicationPaused, match="SPEC.md changed"):
        publish(session, root, revision)
    assert session.run["heldRevision"] == revision
    if not advanced:
        spec.write_text(before)
    else:
        import json

        from duplo.review_policy import digest, render_design
        from duplo.review_status import sha

        # Represent a second approval with revised documents and a fresh binding.
        spec.write_text(before + "\nUpdated requirement.\n")
        folder = root / ".duplo"
        state_path = folder / "software-design.json"
        state = json.loads(state_path.read_text())
        record = state["attempts"][-1]
        old = record["design_digest"]
        record["inputs"]["files"]["SPEC.md"] = sha(spec.read_bytes())
        record["inputs"]["specification"] = spec.read_text()
        record["input_digest"] = digest(record["inputs"])
        record["design"]["purpose"] += " Updated."
        record["design_digest"] = digest(record["design"])
        record["id"] = "second-approval"
        state_path.write_text(json.dumps(state))
        (root / "SOFTWARE_DESIGN.md").write_text(render_design(record))
        path = root / "PLAN.md"
        path.write_text(path.read_text().replace(old, record["design_digest"]))
        receipt = folder / "design-plan.json"
        evidence = json.loads(receipt.read_text())
        evidence.update(
            design_digest=record["design_digest"],
            candidate=path.read_text(),
            candidate_digest=digest(path.read_text()),
        )
        receipt.write_text(json.dumps(evidence))
        with pytest.raises(ValueError, match="reviewed documents"):
            desktop.held_tip(root, revision, session.run["target"], destination(root))
        (root / "task").write_text("subsequent local change")
        command(root, "commit", "-qam", "Subsequent local change")
    # Neither an unrelated change to a tracked file nor untracked notes
    # should land in the candidate, the index, or the published revision.
    committed = command(root, "show", "HEAD:task")
    (root / "task").write_text("personal edit")
    (root / "notes").write_text("private notes")
    command(root, "add", "task")
    with pytest.raises(ValueError, match="staged.*task"):
        desktop.held_tip(root, revision, session.run["target"], destination(root))
    command(root, "restore", "--staged", "--", "task")
    config = root / "mcloop.json"
    config.write_text("{}")
    with pytest.raises(ValueError, match="reviewed documents.*mcloop.json"):
        desktop.held_tip(root, revision, session.run["target"], destination(root))
    config.unlink()
    for name in PRIVATE_SETTINGS:
        path = root / name
        path.parent.mkdir(exist_ok=True)
        path.write_text("{}")
        assert (
            command(root, "status", "--porcelain", "-uall", "--", name).strip()
            == f"?? {name}".encode()
        )
    tip = desktop.held_tip(root, revision, session.run["target"], destination(root))
    preview = fingerprint(root, "old")
    assert preview["review"]["baseline"]
    desktop.store(
        session.folder / "state",
        dict(
            session.run, root=str(root), id="old", heldClient="claude", delivery=None, held=False
        ),
    )
    # Exercise launch approval, then run the worker here with scripted checks.
    spawn = desktop.subprocess.Popen

    def launch(args, **kwargs):
        if args[1:2] == ["-IBu"]:
            return SimpleNamespace(wait=lambda: 0)
        return spawn(args, **kwargs)

    with monkeypatch.context() as context:
        context.setattr(desktop.subprocess, "Popen", launch)
        run = desktop.start(
            session.folder,
            root,
            "python",
            preview,
            dict(
                confirm=True,
                mode="reverify",
                client="claude",
                token=preview["token"],
                previous="old",
                push=True,
                includeEarlier=True,
                reverify=revision,
                reverifyTip=tip,
            ),
        )
    assert run["publishTip"] == tip
    session.run.clear()
    session.run.update(run)
    monkeypatch.setattr(display, "operator", session)
    monkeypatch.setattr(
        checks, "run_checks", lambda *a, **k: checks.CheckResult(True, "OK", "test")
    )
    monkeypatch.setattr(
        task_review, "review_task", lambda *a, **k: task_review.TaskReview(True, "passed")
    )
    monkeypatch.setattr(main, "run_loop", lambda *a, **k: pytest.fail("dispatched editor"))
    assert desktop.execute(session)[0] == "published"
    assert command(remote, "rev-parse", "main").decode().strip() == tip
    assert (root / "task").read_text() == "personal edit"
    assert (root / "notes").read_text() == "private notes"
    assert command(root, "show", ":task") == committed
    assert command(remote, "show", "main:task") == committed
    assert not command(remote, "ls-tree", "main", "--", "notes", *PRIVATE_SETTINGS)
    assert not command(root, "ls-files", "--", *PRIVATE_SETTINGS)
    for name in PRIVATE_SETTINGS:
        assert (root / name).read_text() == "{}"
    assert session.run["heldRevision"] is None


def test_binding_only_does_not_lose_stopped_task(reviewed):
    import re

    from mcloop.review_guard import checklist

    root, _, _, _ = reviewed
    path = root / "PLAN.md"
    original = checklist(path)
    before = path.read_text()
    updated = re.sub(r"sha256:[0-9a-f]{64}", "sha256:" + "f" * 64, before)
    assert updated != before
    path.write_text(updated)
    assert checklist(path) == original
    path.write_text(updated.replace("[ ]", "[x]", 1))
    assert checklist(path) != original


def test_advanced_head_requires_full_range_consent(history, tmp_path):
    from mcloop import desktop

    root, remote, held, session = history
    command(root, "commit", "--allow-empty", "-qm", "Advanced tip")
    folder = tmp_path / "control"
    folder.mkdir()
    desktop.store(
        folder / "state",
        dict(
            id="held",
            root=str(root),
            heldRevision=held,
            heldClient="claude",
            heldTarget=session.run["target"],
        ),
    )
    preview = fingerprint(root, "held")
    with pytest.raises(ValueError, match="entire held range"):
        desktop.start(
            folder,
            root,
            None,
            preview,
            dict(
                confirm=True,
                token=preview["token"],
                mode="reverify",
                push=True,
                includeEarlier=True,
                reverify=held,
                client="claude",
                previous="held",
            ),
        )
    assert command(remote, "rev-parse", "main").decode().strip() != held


def test_observe_external_push_before_clearing_held(history, tmp_path):
    from mcloop import desktop

    root, _, held, session = history
    run = dict(root=str(root), heldRevision=held, heldTarget=session.run["target"], id="test")
    desktop.store(tmp_path / "state", run)
    assert not desktop.reconcile_held(tmp_path, root, run)
    command(root, "commit", "--allow-empty", "-qm", "Subsequent commit")
    command(root, "push", "origin", "main")
    assert desktop.reconcile_held(tmp_path, root, run)
    assert desktop.load(tmp_path / "state")["heldRevision"] is None


def test_tick_requires_exact_committed_next_task(history):
    from mcloop.review_guard import tick_task

    root, *_ = history
    before = canonical_plan_text("# Plan\n\n- [ ] First\n- [ ] Second\n")
    path = root / "PLAN.md"
    path.write_text(before)
    one = before.replace("[ ]", "[x]", 1).encode()
    assert not tick_task(root, before, one)
    command(root, "add", "PLAN.md")
    command(root, "commit", "-qm", "Reviewed checklist")
    assert tick_task(root, before, one)["label"] == "First"
    assert not tick_task(root, before, one.replace(b"First", b"Changed"))
    assert not tick_task(root, before, one.replace(b"[ ]", b"[x]"))
    assert not tick_task(root, before, before.replace("[ ] T-000002", "[x] T-000002").encode())
    assert path.read_text() == before


def test_publication_waits_for_worker_exit(tmp_path):
    import fcntl

    from mcloop import desktop

    run = dict(id="f" * 32, state="publication", ended=123, delivery={"revision": "abc"})
    with (tmp_path / "lease").open("a") as owner:
        fcntl.flock(owner, fcntl.LOCK_EX)
        desktop.store(tmp_path / "state", run)
        assert desktop.status(tmp_path)["state"] in desktop.ACTIVE
        assert desktop.load(tmp_path / "state") == run
    assert desktop.status(tmp_path)["state"] == "publication"


@pytest.mark.parametrize(
    "case",
    [
        "ok",
        "push",
        "failed checks",
        "no checks",
        "failed review",
        "incomplete review",
        "changed",
        "plan",
    ],
)
def test_desktop_audit_delivery(history, monkeypatch, case):
    from mcloop import audit

    root, remote, _, session = history
    session.folder = root.parent
    plan = root / "PLAN.md"
    plan.write_text(canonical_plan_text("# Plan\n\n- [x] Done\n"))
    original = plan.read_bytes()
    if case != "no checks":
        (root / "mcloop.json").write_text('{"checks":["grep -qx fixed task"]}')
        command(root, "add", "mcloop.json")
    command(root, "add", "PLAN.md")
    command(root, "commit", "-qm", "Finished plan")
    base = managed.git(root, "rev-parse", "HEAD")
    upstream = managed.git(remote, "rev-parse", "main")
    session.run.update(id="audit", before=base, branch="main", documents=[], push=case == "push")
    with Candidate(session, root) as work:
        session.candidate = work
        monkeypatch.setattr(display, "operator", session)
        report = work.path / audit.AUDIT_REPORT_FILE
        report.write_text("Bug report")
        monkeypatch.setattr(audit, "bugs_md_has_bugs", lambda _: True)
        monkeypatch.setattr(audit, "parse_bugs_md", lambda _: [])
        monkeypatch.setattr(audit, "run_autofix", lambda _: None)

        def review(project, logs, report_text, diff, **kwargs):
            assert "regression.py" in diff and "+fixed" in diff

        monkeypatch.setattr(audit, "run_post_fix_review", review)

        def session_result(fn, *, context, **kwargs):
            if context == "bug-fix":
                (work.path / "task").write_text("broken" if case == "failed checks" else "fixed")
                (work.path / "regression.py").write_text("assert True")
                if case == "plan":
                    (work.path / "PLAN.md").write_text("changed")
            else:
                assert context == "post-fix-review"
                fn("codex")
                if case == "changed":
                    (work.path / "task").write_text("unverified")
            output = "--- REVIEW RESULT ---\nNO_PROBLEMS\n--- END REVIEW ---"
            result = SimpleNamespace(
                success=context == "bug-fix" or case != "failed review",
                output="" if case == "incomplete review" else output,
            )
            return SimpleNamespace(status="ok", result=result)

        monkeypatch.setattr(audit, "run_session_with_fallover", session_result)
        outcome = audit._run_single_audit_round(work.path, work.path / "logs")
        assert plan.read_bytes() == original
        expected = managed.git(root, "rev-parse", "HEAD") if case == "push" else upstream
        assert managed.git(remote, "rev-parse", "main") == expected
        assert not session.run.get("install")
        if case not in ("ok", "push"):
            assert outcome is None and report.exists()
            assert managed.git(root, "rev-parse", "HEAD") == base
            return
        assert outcome is True and not report.exists()
        assert (root / "task").read_text() == "fixed"
        assert (root / "regression.py").exists()
        (receipt,) = (root / ".mcloop/completions").glob("*.json")
        data = read_json_object(receipt)
        assert data["stage"] == "settled" and data["baseline"] == base
        assert data["check_command"] == "grep -qx fixed task"
        assert data["observations"][1]["verified_tree"] == managed.git(
            root, "rev-parse", "HEAD^{tree}"
        )
        assert data["observations"][1]["commit_hash"] == managed.git(root, "rev-parse", "HEAD")


def test_resume_only_uses_unchanged_saved_review_work(history):
    from mcloop.desktop import repair_preview

    root, _, _, session = history
    session.folder = root.parent
    plan = root / "PLAN.md"
    plan.write_text(canonical_plan_text("# Plan\n\n- [ ] Format values\n"))
    command(root, "add", "PLAN.md")
    command(root, "commit", "-qm", "Plan")
    base = managed.git(root, "rev-parse", "HEAD")
    session.run.update(
        id="first",
        root=str(root),
        before=base,
        branch="main",
        documents=[],
        push=False,
        client="codex",
    )
    task = find_next(parse(plan))
    label = f"[{task.task_id}] {task.text}"
    with Candidate(session, root) as work:
        work.remember_task(work.path / "PLAN.md", task, base)
        (work.path / "task").write_text("saved")
        (work.path / "new").mkdir()
        (work.path / "new/test").write_text("test")
        work.preserve()
    session.run.update(
        state="failed",
        detail="Task failed: " + label,
        output=f"\nFailed: 1) {label} [3s]\n  Requirement review rejected: rounding\n",
    )
    (root / "personal").write_text("private")
    repair = repair_preview(session.folder, root, session.run)
    assert set(repair["files"]) == {"task", "new/test"}
    (root / "task").write_text("personal")
    assert not repair_preview(session.folder, root, session.run)
    (root / "task").write_text("saved")
    session.run.update(id="again", repair=repair)
    with Candidate(session, root) as work:
        assert (work.path / "task").read_text() == "saved"
        assert (work.path / "new/test").read_text() == "test"
        assert not (work.path / "personal").exists()
        (work.path / "task").write_text("repaired")
        work.complete("Repair", [task], work.path / "PLAN.md")
    assert (root / "task").read_text() == "repaired"
    assert (root / "personal").read_text() == "private"


def test_blocked_review_restores_checkpoint_across_desktop_checkouts(history, monkeypatch):
    from mcloop import review_resume, task_review
    from mcloop.desktop import repair_preview
    from mcloop.runner import RunResult

    root, _, _, session = history
    session.folder = root.parent
    plan = root / "PLAN.md"
    plan.write_text(canonical_plan_text("# Plan\n\n- [ ] Format values\n"))
    for name in ("SPEC.md", "SOFTWARE_DESIGN.md"):
        (root / name).write_text("Format values.")
    command(root, "add", "PLAN.md", "SPEC.md", "SOFTWARE_DESIGN.md")
    command(root, "commit", "-qm", "Plan")
    base = managed.git(root, "rev-parse", "HEAD")
    session.run.update(
        id="first",
        root=str(root),
        before=base,
        branch="main",
        documents=[],
        push=False,
        client="codex",
    )
    task = find_next(parse(plan))
    key = task.task_id + "\n" + task.text
    monkeypatch.setattr(display, "operator", session)
    with Candidate(session, root) as work:
        session.candidate = work
        work.remember_task(work.path / "PLAN.md", task, base)
        (work.path / "screen.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        policy = task_review.load_policy(work.path)
        review_resume.save(
            work.path, policy, key, base, "editor", RunResult(True, "done", 0, work.path / "log")
        )
        work.preserve()
    session.run.update(
        state="failed",
        detail="Requirement review blocked; task remains pending.",
        output="\nFailed: task\n  Requirement review blocked: decoding\n",
    )
    repair = repair_preview(session.folder, root, session.run)
    assert repair["resumeReview"]
    session.run.update(id="again", repair=repair)
    with Candidate(session, root) as work:
        session.candidate = work
        policy = task_review.load_policy(work.path)
        assert review_resume.load(work.path, policy, key)[0] == base
        (work.path / "screen.png").write_bytes(b"changed")
        assert review_resume.load(work.path, policy, key) is None
