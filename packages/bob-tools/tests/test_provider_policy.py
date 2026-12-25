import json
import sys
import threading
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


def test_one_run_can_pass_only_a_soft_rule(switch, monkeypatch):
    def allow(*rows):
        data = json.loads(switch.path.read_text())
        switch.path.write_text(json.dumps(dict(data, allowed=list(rows))))

    monkeypatch.setenv(policy.RUN, "a")
    soft = dict(provider="anthropic", soft=True, reason="Conserve.")
    switch(soft)
    for rows in (
        [],
        [dict(run="b", provider="anthropic")],
        [dict(run="a", provider="openai")],
    ):
        allow(*rows)
        assert policy.restriction("anthropic", "opus") == "Conserve."
    switch(soft)
    allow("damaged", dict(run="a", provider="anthropic"))
    assert not policy.restriction("anthropic", "opus")
    # An unidentified provider is not the one the person chose.
    assert "Cannot confirm" in policy.restriction("unknown", "x")
    monkeypatch.setenv(policy.RUN, "b")
    assert policy.restriction("anthropic", "opus") == "Conserve."
    monkeypatch.delenv(policy.RUN)
    assert policy.restriction("anthropic", "opus") == "Conserve."
    # A switch, a suspension or any other rule still holds the same run.
    monkeypatch.setenv(policy.RUN, "a")
    switch(soft, dict(provider="anthropic", model="claude-opus-5-6"))
    allow(dict(run="a", provider="anthropic"))
    assert policy.restriction("anthropic", "opus") == "Off."
    assert not policy.restriction("anthropic", "claude-sonnet-5-6")
    switch(soft, dict(provider="anthropic", soft=False))
    allow(dict(run="a", provider="anthropic"))
    assert policy.restriction("anthropic", "claude-sonnet-5-6") == "Off."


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


@pytest.fixture
def usage(switch, monkeypatch, tmp_path):
    """Run a real command as the application's usage check."""
    monkeypatch.setattr(policy, "_asked", [])
    monkeypatch.setattr(policy, "_reading", [])

    def use(code):
        monkeypatch.setenv(policy.USAGE, json.dumps([sys.executable, "-c", code]))
        data = json.loads(switch.path.read_text())
        switch.path.write_text(json.dumps(dict(data, watch=True)))

    yield use
    for process in policy._reading:
        process.kill()
        process.wait()


HANG = "import time; time.sleep(60)"


def test_a_watched_policy_asks_for_a_reading_before_a_request(switch, usage, tmp_path):
    # The application's check writes the new rule. The request already sees it.
    rule = dict(provider="anthropic", model=None, reason="Suspended.")
    held = json.dumps(dict(version=1, revision=2, watch=True, rules=[rule]))
    code = (
        f"open({str(tmp_path / 'ran')!r}, 'a').write('x');"
        f"open({str(switch.path)!r}, 'w').write({held!r})"
    )
    usage(code)
    with pytest.raises(policy.ProviderPaused, match="Suspended"):
        policy.check("anthropic", "opus")
    with pytest.raises(policy.ProviderPaused):
        policy.check("anthropic", "opus")
    assert (tmp_path / "ran").read_text() == "x"  # Not again within five minutes.


def test_no_reading_is_taken_unless_a_rule_needs_one(switch, usage, tmp_path):
    usage(f"open({str(tmp_path / 'ran')!r}, 'w')")
    switch()
    policy.check("anthropic", "opus")
    assert not policy._reading


def test_a_hanging_reading_never_blocks_stop(switch, usage, monkeypatch):
    class Stopped(Exception):
        pass

    began = time.monotonic()

    def stopping():
        if time.monotonic() - began > 0.3:
            raise Stopped

    monkeypatch.setattr(policy, "stopping", stopping)
    usage(HANG)
    with pytest.raises(Stopped):
        policy.check("anthropic", "opus")
    assert time.monotonic() - began < 2


def test_a_held_run_never_waits_for_a_reading(switch, usage, monkeypatch):
    monkeypatch.setattr(policy, "USAGE_WAIT", 0.2)
    looks = []

    def pause(reason, restricted):
        for _ in range(3):
            policy._asked[:] = [-1e9]  # Another reading is due at each look.
            began = time.monotonic()
            restricted()
            looks.append(time.monotonic() - began)
        switch()

    monkeypatch.setattr(policy, "pause", pause)
    switch(dict(provider="anthropic"))
    usage(HANG)
    policy.check("anthropic", "opus")
    assert len(looks) == 3 and max(looks) < 0.15


def test_a_switch_made_during_the_wait_is_obeyed(switch, usage, monkeypatch):
    monkeypatch.setattr(policy, "USAGE_WAIT", 1.0)
    usage(HANG)
    timer = threading.Timer(0.3, lambda: switch(dict(provider="anthropic")))
    timer.start()
    with pytest.raises(policy.ProviderPaused, match="Off"):
        policy.check("anthropic", "opus")
    timer.join()


def test_a_failed_reading_never_stops_or_frees_a_request(switch, usage, monkeypatch):
    for command in ("not json", '["/no/such/program"]', "[]"):
        policy._asked.clear()
        usage("")
        monkeypatch.setenv(policy.USAGE, command)
        policy.check("anthropic", "opus")
