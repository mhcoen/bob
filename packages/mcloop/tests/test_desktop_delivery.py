"""Local Git only. Exercise the publication boundary independently of Home."""

from pathlib import Path
from types import SimpleNamespace

import pytest
from plan_fixtures import canonical_plan_text

from mcloop._planfile_compat import find_next, parse
from mcloop.desktop import destination, fingerprint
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
