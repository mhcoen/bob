import json
import time

import pytest

from bob_tools import provider_policy as policy


@pytest.fixture
def switch(tmp_path, monkeypatch):
    path = tmp_path / "policy.json"
    monkeypatch.setenv(policy.VARIABLE, str(path))

    def write(*rules):
        rows = [
            dict(dict(model=None, start=None, until=None, reason="Off."), **r)
            for r in rules
        ]
        path.write_text(json.dumps(dict(version=1, revision=1, rules=rows)))

    write()
    write.path = path
    return write


def test_no_policy_changes_nothing(monkeypatch):
    monkeypatch.delenv(policy.VARIABLE, raising=False)
    policy.check("openai", "")
    policy.check_client("codex", {}, "")


def test_provider_times_and_missing_file(switch):
    now = time.time()
    switch(dict(provider="openai", start=now + 50, until=now + 100))
    assert not policy.restriction("openai", "x", now)
    assert policy.restriction("openai", "x", now + 60) == "Off."
    assert not policy.restriction("openai", "x", now + 100)
    # An unidentified provider waits only while a provider rule is in effect.
    assert "Cannot confirm" in policy.restriction("unknown", "x", now + 60)
    assert not policy.restriction("unknown", "x", now)
    assert not policy.restriction("unknown", "x", now + 100)
    switch.path.unlink()
    with pytest.raises(policy.ProviderPaused, match="No model request sent"):
        policy.check("anthropic", "opus")


def test_model_rules_and_unnamed_models(switch):
    switch(dict(provider="anthropic", model="claude-fable-5-2"))
    assert policy.restriction("anthropic", "claude-fable-5-2[1m]")
    assert policy.restriction("anthropic", "fable")
    assert not policy.restriction("anthropic", "claude-opus-5-6")
    assert "exact model" in policy.restriction("anthropic", "")
    assert not policy.restriction("anthropic", None)


def test_routed_client_uses_the_actual_provider(switch):
    env = {
        "ANTHROPIC_BASE_URL": "https://api.deepseek.com/anthropic",
        "ANTHROPIC_MODEL": "deepseek-flash",
    }
    switch(dict(provider="anthropic"))
    policy.check_client("/usr/bin/claude", env, "")
    with pytest.raises(policy.ProviderPaused):
        policy.check_client("/usr/bin/claude", {}, "opus")
    switch(dict(provider="deepseek"))
    with pytest.raises(policy.ProviderPaused):
        policy.check_client("claude", env, "")
    routed = {
        "ANTHROPIC_BASE_URL": "https://openrouter.ai/api",
        "ANTHROPIC_MODEL": "moonshotai/kimi-k3",
    }
    policy.check_client("claude", routed, "")
    switch(dict(provider="moonshot"))
    with pytest.raises(policy.ProviderPaused):
        policy.check_client("claude", routed, "")
    routed["ANTHROPIC_MODEL"] = "mystery"
    with pytest.raises(policy.ProviderPaused, match="Cannot confirm"):
        policy.check_client("claude", routed, "")


def test_supervised_process_waits_and_continues(switch, monkeypatch):
    switch(dict(provider="openai"))
    held = []

    def pause(reason, restricted):
        held.append((reason, restricted()))
        switch()

    monkeypatch.setattr(policy, "pause", pause)
    policy.check("openai", "gpt")
    assert held == [("Off.", "Off.")]


def test_supervised_process_waits_for_an_unreadable_file(switch, monkeypatch):
    switch.path.write_text("damaged")
    held = []

    def pause(reason, restricted):
        held.append((reason, restricted()))
        switch()

    monkeypatch.setattr(policy, "pause", pause)
    policy.check("openai", "gpt")
    assert held == [(policy.UNREADABLE, policy.UNREADABLE)]


def test_a_family_rule_covers_each_version_only(switch):
    switch(dict(provider="anthropic", model="Fable", family=True))
    for held in ("claude-fable-5-2", "fable", "anthropic/claude-fable-6[1m]"):
        assert policy.restriction("anthropic", held) == "Off."
    for free in ("claude-opus-5-6", "opus", "claude-notfable-1"):
        assert not policy.restriction("anthropic", free)
    assert "exact model" in policy.restriction("anthropic", "")


def test_a_watched_policy_asks_for_a_reading_before_a_request(switch, monkeypatch):
    calls = []

    def run(command, **options):
        calls.append(command)
        switch(dict(provider="anthropic", reason="Suspended."))  # The app updates it.

    monkeypatch.setattr(policy.subprocess, "run", run)
    monkeypatch.setattr(policy, "_asked", [])
    monkeypatch.setenv(policy.USAGE, '["app", "usage"]')
    policy.check("anthropic", "opus")
    assert calls == []  # No rule needs a reading.
    data = json.loads(switch.path.read_text())
    switch.path.write_text(json.dumps(dict(data, watch=True)))
    with pytest.raises(policy.ProviderPaused, match="Suspended"):
        policy.check("anthropic", "opus")
    switch.path.write_text(json.dumps(dict(data, watch=True)))
    policy.check("anthropic", "opus")
    assert calls == [["app", "usage"]]  # Not again within five minutes.


def test_a_failed_reading_never_stops_or_frees_a_request(switch, monkeypatch):
    monkeypatch.setattr(policy, "_asked", [])
    for command in ("not json", '["/no/such/program"]', "[]"):
        policy._asked.clear()
        monkeypatch.setenv(policy.USAGE, command)
        data = json.loads(switch.path.read_text())
        switch.path.write_text(json.dumps(dict(data, watch=True)))
        policy.check("anthropic", "opus")
