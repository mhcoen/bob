"""A background review held by a provider switch runs once, later."""

import json
import subprocess
from unittest.mock import MagicMock

import pytest
from bob_tools import provider_policy

from mcloop import review_integration, reviewer, skipped_reviews
from mcloop.review_integration import _resume_skipped_review, _spawn_reviewer

CONFIG = dict(backend="claude_code", model="opus", enabled=True)


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = tmp_path / "project"
    root.mkdir()

    def git(*args):
        command = ["git", "-c", "user.name=T", "-c", "user.email=t@example.com", *args]
        done = subprocess.run(command, cwd=root, capture_output=True, text=True, check=True)
        return done.stdout.strip()

    git("init", "-q")
    for text in ("one\n", "two\n"):
        (root / "main.py").write_text(text)
        git("add", "main.py")
        git("commit", "-qm", "Edit")
    (root / ".mcloop").mkdir()
    (root / ".mcloop/config.json").write_text(json.dumps(dict(reviewer=CONFIG)))
    root_git = MagicMock(root=root, git=git, head=git("rev-parse", "HEAD"))
    path = tmp_path / "policy.json"
    monkeypatch.setenv(provider_policy.VARIABLE, str(path))
    monkeypatch.setattr(review_integration, "_resumed", [])
    monkeypatch.setattr(review_integration, "_reviewer_procs", [])

    def switch(*providers):
        rows = [dict(provider=p, model=None, reason=p + " is off.") for p in providers]
        path.write_text(json.dumps(dict(version=1, revision=1, rules=rows)))

    root_git.switch = switch
    switch()
    return root_git


@pytest.fixture
def spawned(monkeypatch):
    calls = []

    def popen(command, **options):
        calls.append(command[2:])
        return MagicMock(poll=lambda: 0)

    # Replace the name in this module only. Git still runs.
    monkeypatch.setattr(review_integration, "subprocess", MagicMock(Popen=popen))
    return calls


def states(project):
    return [(r["commit"], r["state"]) for r in skipped_reviews.listing(project.root)]


def result(project):
    path = project.root / ".mcloop/reviews" / (project.head + ".json")
    return path.exists()


def test_a_held_review_is_recorded_then_started_once_allowed(project, spawned, capsys):
    project.switch("anthropic")
    _spawn_reviewer(project.root, CONFIG)
    _resume_skipped_review(project.root, CONFIG)
    assert not spawned
    assert states(project) == [(project.head, "waiting")]
    assert "skipped. anthropic is off." in capsys.readouterr().out
    project.switch()
    _resume_skipped_review(project.root, CONFIG)
    assert spawned == [["mcloop.reviewer", project.head, str(project.root), "--resume"]]


def test_an_available_reviewer_starts_as_before(project, spawned):
    project.switch("openai")
    _spawn_reviewer(project.root, CONFIG)
    assert spawned == [["mcloop.reviewer", project.head, str(project.root)]]
    assert not states(project)


def test_a_resumed_review_runs_exactly_once(project, monkeypatch):
    sent = []

    def review(request, config):
        assert states(project) == [(project.head, "started")]
        sent.append(request.commit_hash)
        # A second process cannot take the same review.
        reviewer.run_review_cli(project.head, str(project.root), resume=True)
        return []

    monkeypatch.setattr(reviewer, "run_review", review)
    skipped_reviews.record(project.root, project.head, "Off.")
    for _ in range(3):
        reviewer.run_review_cli(project.head, str(project.root), resume=True)
    assert sent == [project.head]
    assert result(project) and not states(project)


def test_a_restart_after_an_interrupted_attempt_never_repeats_it(project, spawned, monkeypatch):
    def killed(request, config):
        raise KeyboardInterrupt

    monkeypatch.setattr(reviewer, "run_review", killed)
    skipped_reviews.record(project.root, project.head, "Off.")
    with pytest.raises(KeyboardInterrupt):
        reviewer.run_review_cli(project.head, str(project.root), resume=True)
    assert states(project) == [(project.head, "started")]
    _resume_skipped_review(project.root, CONFIG)
    assert not spawned
    review_integration._cleanup_stale_reviews(project.root)
    assert states(project)  # Still shown for a day.


@pytest.mark.parametrize("resume", [False, True])
def test_a_switch_between_the_start_and_the_request_sends_nothing(project, monkeypatch, resume):
    """The real adapter and its own check run. Only the client process is watched."""
    from orchestra.adapters import claude_code_text

    sent = []
    monkeypatch.setattr(claude_code_text, "run_session", lambda *a, **k: sent.append(a))

    def prepare(self, request):
        from orchestra import billing

        billing.check_policy(["claude", "--model", "opus"], {})
        raise AssertionError("The check allowed a disabled provider")

    monkeypatch.setattr(claude_code_text.ClaudeCodeTextAdapter, "prepare", prepare)
    if resume:
        skipped_reviews.record(project.root, project.head, "Off.")
    project.switch("anthropic")
    reviewer.run_review_cli(project.head, str(project.root), resume=resume)
    assert not sent and not result(project)
    assert states(project) == [(project.head, "waiting")]
    assert provider_policy.pause is None


def test_a_later_commit_does_not_replace_the_review_but_a_lost_one_is_dropped(
    project, monkeypatch
):
    seen = []
    monkeypatch.setattr(reviewer, "run_review", lambda r, c: seen.append(r.diff_text) or [])
    skipped_reviews.record(project.root, project.head, "Off.")
    (project.root / "main.py").write_text("three\n")
    project.git("commit", "-qam", "Later")
    reviewer.run_review_cli(project.head, str(project.root), resume=True)
    assert "+two" in seen[0] and "three" not in seen[0]
    skipped_reviews.record(project.root, "a" * 40, "Off.")
    reviewer.run_review_cli("a" * 40, str(project.root), resume=True)
    assert len(seen) == 1 and not states(project)


def test_one_at_a_time_and_oldest_first(project, spawned, monkeypatch):
    clock = iter([1.0, 2.0])
    monkeypatch.setattr(skipped_reviews, "time", MagicMock(time=lambda: next(clock)))
    skipped_reviews.record(project.root, "b" * 40, "Off.")
    skipped_reviews.record(project.root, "a" * 40, "Off.")
    monkeypatch.setattr(review_integration, "_resumed", [MagicMock(poll=lambda: None)])
    _resume_skipped_review(project.root, CONFIG)
    assert not spawned
    review_integration._resumed.clear()
    _resume_skipped_review(project.root, CONFIG)
    assert spawned[0][1] == "b" * 40


def test_turning_the_reviewer_off_drops_its_queue(project):
    skipped_reviews.record(project.root, project.head, "Off.")
    review_integration._purge_all_reviews(project.root)
    assert not states(project)


def test_a_planted_record_cannot_name_an_option(project, spawned):
    skipped_reviews.record(project.root, "--output=x", "Off.")
    _resume_skipped_review(project.root, CONFIG)
    assert not spawned and not states(project)
