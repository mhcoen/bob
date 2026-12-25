"""A provider switch pauses a supervised run at the next request boundary."""

import json
import threading
import time
import urllib.request

import pytest
from bob_tools import provider_policy

from mcloop import claude_md_check, desktop, review_http


@pytest.fixture
def policy(tmp_path, monkeypatch):
    path = tmp_path / "policy.json"
    monkeypatch.setenv(provider_policy.VARIABLE, str(path))

    def write(*providers):
        rows = [dict(provider=p, model=None, reason=p + " is off.") for p in providers]
        path.write_text(json.dumps(dict(version=1, revision=1, rules=rows)))

    write("anthropic")
    return write


def held(tmp_path, monkeypatch, act):
    session = desktop.Session(tmp_path, dict(id="run"))
    monkeypatch.setattr(provider_policy, "pause", session.hold)
    outcome = []

    def call():
        try:
            provider_policy.check("anthropic", "opus")
            outcome.append("sent")
        except provider_policy.ProviderPaused as exc:
            outcome.append(str(exc))

    thread = threading.Thread(target=call, daemon=True)
    thread.start()
    deadline = time.monotonic() + 5
    while not session.run.get("question") and time.monotonic() < deadline:
        time.sleep(0.02)
    assert session.run["state"] == "waiting" and not outcome
    act(session)
    thread.join(5)
    return session, outcome


def test_restoring_the_provider_continues(tmp_path, monkeypatch, policy):
    session, outcome = held(tmp_path, monkeypatch, lambda s: policy())
    assert outcome == ["sent"]
    assert session.run["state"] == "running" and session.run["question"] is None


def test_the_question_names_the_rule_that_holds_now(tmp_path, monkeypatch, policy):
    def act(session):
        first = session.run["question"]
        path = tmp_path / "policy.json"
        data = json.loads(path.read_text())
        data["rules"][0]["reason"] = "Suspended."
        path.write_text(json.dumps(data))
        deadline = time.monotonic() + 5
        while "Suspended." not in session.run["question"]["title"] and time.monotonic() < deadline:
            time.sleep(0.02)
        assert session.run["question"]["title"].startswith("Suspended.")
        assert session.run["question"]["id"] == first["id"]
        policy()

    _, outcome = held(tmp_path, monkeypatch, act)
    assert outcome == ["sent"]


def test_stop_ends_without_a_request(tmp_path, monkeypatch, policy):
    def stop(session):
        question = session.run["question"]
        desktop.control(
            tmp_path,
            dict(op="answer_run", run="run", question=question["id"], choice="stop"),
            session.run,
        )

    _, outcome = held(tmp_path, monkeypatch, stop)
    assert outcome == ["Stopped by you. No model request sent."]


def test_optional_and_direct_requests_send_nothing(monkeypatch, policy):
    monkeypatch.setattr(provider_policy, "pause", None)
    calls = []
    monkeypatch.setattr(claude_md_check.subprocess, "run", lambda *a, **k: calls.append(a))
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: calls.append(a))
    assert claude_md_check._call_sonnet_fallback("diff") is None
    policy("deepseek")
    config = dict(base_url="https://api.deepseek.com", model="deepseek-flash", api_key="x")
    assert claude_md_check._call_deepseek(config, "diff") is None
    request = urllib.request.Request(
        "https://api.deepseek.com/chat/completions", data=b'{"model":"deepseek-flash"}'
    )
    with pytest.raises(provider_policy.ProviderPaused):
        review_http.exchange(request, 10)
    assert not calls
