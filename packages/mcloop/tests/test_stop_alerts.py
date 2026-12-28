"""No real Telegram connections, even in the worker-exit tests."""

import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import parse_qs

import pytest

from mcloop import desktop, main, notify


@pytest.fixture
def sent(monkeypatch):
    monkeypatch.delenv("MCLOOP_NOTIFY", raising=False)
    monkeypatch.setattr(notify.socket, "gethostname", lambda: "test-mac.local")
    sender = Mock()
    monkeypatch.setattr(notify, "_send_telegram", sender)
    return sender


@pytest.fixture
def run():
    return dict(
        id="a" * 32,
        root="/private/example_project",
        stopAlerts=True,
        state="failed",
        activeTask="T-000123",
        ready=True,
        detail="Requirement review blocked: claude subscription login unverified. SECRET",
    )


def test_claim_once_and_omit_raw_details(tmp_path, run, sent):
    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(lambda _: desktop._alert_stop(tmp_path, run), range(12)))
    sent.assert_called_once_with(
        "🔴 McLoop stopped — test-mac\nProject: example_project\nTask: T-000123\n"
        "Error: Claude subscription login unverified\nOpen McLoop in Bob to review and resume.",
        plain=True,
    )
    desktop._alert_stop(tmp_path, dict(run, id="b" * 32))
    assert sent.call_count == 2


@pytest.mark.parametrize(
    "state", ["paused", "returned", "waiting", "adopted", "verified", "running"]
)
def test_no_error_stop(tmp_path, run, sent, state):
    desktop._alert_stop(tmp_path, dict(run, state=state))
    sent.assert_not_called()


def test_user_stops_and_disabled_runs(tmp_path, run, sent):
    desktop._alert_stop(tmp_path, dict(run, userStopped=True))
    desktop._alert_stop(tmp_path, dict(run, stopAlerts=False))
    desktop._alert_stop(
        tmp_path, dict(run, detail="User observation and explicit approval are still required.")
    )
    (tmp_path / ("interrupt-" + run["id"])).touch()
    desktop._alert_stop(tmp_path, dict(run, state="lost"))
    sent.assert_not_called()


def test_killed_worker_and_repeated_recovery(tmp_path, run, sent):
    done = threading.Event()
    sent.side_effect = lambda *a, **kw: done.set()
    (tmp_path / "lease").touch()
    desktop.store(tmp_path / "state", dict(run, state="running"))
    desktop._reap(Mock(), tmp_path, run["id"])
    assert done.wait(2)
    assert desktop.status(tmp_path)["state"] == "lost"
    assert "Worker exited unexpectedly" in sent.call_args.args[0]
    sent.assert_called_once()


@pytest.mark.parametrize("status", ["success", "failure", "interrupted"])
def test_cli_only_sends_on_terminal_failure(tmp_path, sent, monkeypatch, status):
    def attempt(*args):
        notify.notify("retry", level="error")
        return main.RunStatus(status, detail="Checks failed: private output")

    monkeypatch.setattr(main, "run_loop", attempt)
    main._run_cli_loop(tmp_path / "PLAN.md")
    assert not notify.collect_errors.get()
    assert sent.call_count == int(status == "failure")
    if status == "failure":
        assert "Checks failed" in sent.call_args.args[0]
        assert "private output" not in sent.call_args.args[0]


def test_cli_exception_and_delivery_failure(tmp_path, sent, monkeypatch):
    sent.side_effect = OSError("offline")
    monkeypatch.setattr(main, "run_loop", Mock(side_effect=ValueError("original")))
    with pytest.raises(ValueError, match="original"):
        main._run_cli_loop(tmp_path / "PLAN.md")
    sent.assert_called_once()


def test_telegram_payload_and_disable(monkeypatch):
    request = Mock()
    monkeypatch.setattr(notify.urllib.request, "urlopen", request)
    monkeypatch.setattr(notify, "_get_config", lambda: ("fake", "123", ""))
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setenv("MCLOOP_NOTIFY", "0")
    notify.send_stop("/tmp/test_[x]", "", "Checks failed", desktop=True)
    request.assert_not_called()
    monkeypatch.delenv("MCLOOP_NOTIFY")
    notify.send_stop("/tmp/test_[x]", "", "Checks failed", desktop=True)
    fields = parse_qs(request.call_args.args[0].data.decode())
    assert "parse_mode" not in fields
    assert fields["chat_id"] == ["123"]
    assert "test_[x]" in fields["text"][0]


@pytest.mark.parametrize(
    ("detail", "reason"),
    [
        (
            "Task failed: [T-123] ...\nRequirement review rejected: SECRET",
            "Requirement review rejected",
        ),
        ("Checks failed: SECRET", "Checks failed"),
        ("Requirement review blocked; task remains pending.", "Requirement review blocked"),
    ],
)
def test_worker_reports_failure_after_publishing(tmp_path, run, sent, monkeypatch, detail, reason):
    run.update(version=desktop.VERSION, build={}, state="starting")
    desktop.store(tmp_path / "state", run)
    monkeypatch.setattr(
        desktop, "sys", SimpleNamespace(argv=["worker", str(tmp_path), run["id"], "123"])
    )
    monkeypatch.setattr(desktop.os, "set_inheritable", Mock())
    monkeypatch.setattr(desktop.worker_identity, "verify", Mock(return_value={}))
    monkeypatch.setattr(desktop.Session, "watch", lambda self: None)
    from bob_tools import provider_policy

    monkeypatch.setattr(provider_policy, "pause", None)
    monkeypatch.setenv(provider_policy.RUN, "")

    def execute(session):
        notify.notify("giving up", level="error")
        return "failed", detail

    monkeypatch.setattr(desktop, "execute", execute)
    desktop.worker()
    assert desktop.status(tmp_path)["state"] == "failed"
    sent.assert_called_once()
    assert reason in sent.call_args.args[0]
    assert "SECRET" not in sent.call_args.args[0]
