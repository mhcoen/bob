"""No live client, login, user config or key is required."""

import json
import os
import subprocess
import sys
from unittest.mock import Mock

import pytest

from orchestra import billing
from orchestra.adapters import _subprocess as sp


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(sp, "_MCLOOP_CONFIG_PATH", tmp_path / "config.json")
    for name in (
        "OPENAI_API_KEY",
        "CODEX_API_KEY",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "CODEX_ACCESS_TOKEN",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "OPENAI_BASE_URL",
        "ANTHROPIC_BASE_URL",
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_VERTEX",
        "OPENROUTER_API_KEY",
        "BOB_BILLING",
        "CODEX_HOME",
        "CLAUDE_CONFIG_DIR",
    ):
        monkeypatch.setenv(name, "dummy-" + name)


@pytest.mark.parametrize("cli", ["codex", "claude"])
def test_shell_and_project_cannot_grant_access(cli, monkeypatch, tmp_path):
    project = tmp_path / "project"
    (project / ".mcloop").mkdir(parents=True)
    (project / ".mcloop/config.json").write_text('{"billing":"api"}')
    monkeypatch.chdir(project)
    env = sp.build_session_env(cli=cli)
    assert set(env) <= sp.PASSTHROUGH_VARS
    subprocess.run(
        [
            sys.executable,
            "-IB",
            "-c",
            'import os; assert not any(v.startswith("dummy-") for v in os.environ.values())',
        ],
        env=env,
        check=True,
    )


@pytest.mark.parametrize(
    "provider,cli,key",
    [("openai", "codex", "CODEX_API_KEY"), ("anthropic", "claude", "ANTHROPIC_API_KEY")],
)
def test_saved_choice_and_one_run_are_provider_scoped(provider, cli, key, tmp_path):
    path = tmp_path / "config.json"
    other = "claude" if cli == "codex" else "codex"
    with pytest.raises(KeyboardInterrupt):
        with billing.billing_args(["--api-for-run", provider, "task"]) as args:
            assert args == ["task"]
            for _ in range(2):
                env = sp.build_session_env(cli=cli)
                assert env[key] == "dummy-" + key
                assert set(env) - sp.PASSTHROUGH_VARS == {key}
                assert set(sp.build_session_env(cli=other)) <= sp.PASSTHROUGH_VARS
            raise KeyboardInterrupt
    with pytest.raises(billing.BillingError, match="changed"):
        billing.verify_login(cli, env)
    assert not path.exists()
    assert key not in sp.build_session_env(cli=cli)
    path.write_text(json.dumps({"billing": {provider: "api"}}))
    assert sp.build_session_env(cli=cli)[key] == os.environ[key]
    assert set(sp.build_session_env(cli=other)) <= sp.PASSTHROUGH_VARS


def test_flag_in_prompt_has_no_authority(monkeypatch):
    args = ["duplo", "fix", "--api-for-run", "openai"]
    monkeypatch.setattr(sys, "argv", args)
    with billing.cli_billing():
        assert "CODEX_API_KEY" not in sp.build_session_env(cli="codex")
    assert sys.argv is args
    with pytest.raises(SystemExit), billing.billing_args(["--api-for-run", "all"]):
        pytest.fail()


def test_missing_api_key_cannot_fall_back(monkeypatch):
    monkeypatch.delenv("CODEX_API_KEY")
    monkeypatch.setenv("OPENAI_API_KEY", " ")
    with billing.billing_args(["--api-for-run", "openai"]):
        with pytest.raises(billing.BillingError, match="Missing"):
            sp.build_session_env(cli="codex")


@pytest.mark.parametrize(
    "key",
    [
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "OPENAI_API_KEY",
        "CLAUDE_CODE_USE_BEDROCK",
        "ANTHROPIC_BASE_URL",
        "PATH",
    ],
)
def test_overrides_cannot_enable_billing(key):
    with pytest.raises(billing.BillingError):
        sp.build_session_env(model="sonnet", executor_config={"env_overrides": {key: "dummy"}})
    with pytest.raises(billing.BillingError):
        sp.build_session_env(
            model="kimi-k2.6", executor_config={"auth_token_env": "OPENAI_API_KEY"}
        )


def test_direct_kimi_does_not_require_or_receive_native_key(monkeypatch):
    monkeypatch.setenv("MOONSHOT_API_KEY", "dummy-kimi")
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    with billing.billing_args(["--api-for-run", "anthropic"]):
        env = sp.build_session_env(
            model="kimi-k2.6",
            executor_config={
                "base_url": "https://api.moonshot.ai/anthropic/",
                "auth_token_env": "MOONSHOT_API_KEY",
            },
        )
    assert env["ANTHROPIC_AUTH_TOKEN"] == "dummy-kimi"
    assert not env["ANTHROPIC_API_KEY"]
    assert "OPENAI_API_KEY" not in env


def test_intermediary_requires_actual_provider_consent():
    with pytest.raises(billing.BillingError):
        sp.build_session_env(model="openai/gpt-test")
    with billing.billing_args(["--api-for-run", "openai"]):
        env = sp.build_session_env(model="openai/gpt-test")
        assert env["ANTHROPIC_AUTH_TOKEN"] == "dummy-OPENROUTER_API_KEY"
        assert "CODEX_API_KEY" not in env
        with pytest.raises(billing.BillingError):
            sp.build_session_env(model="anthropic/claude-test")
        with pytest.raises(billing.BillingError):
            billing.check_routed_model({}, "model", "https://example.invalid", "OPENAI_API_KEY")
    with pytest.raises(billing.BillingError):
        billing.check_routed_model({}, "model", "https://api.openai.com/v1")


@pytest.mark.parametrize("cli", ["codex", "claude"])
def test_no_dispatch_after_unverified_login(cli, monkeypatch, tmp_path):
    good = {
        "loggedIn": True,
        "authMethod": "claude.ai",
        "apiProvider": "firstParty",
        "subscriptionType": "max",
    }
    status = "Logged in using ChatGPT" if cli == "codex" else json.dumps(good)
    bad = (
        "Logged in using API key" if cli == "codex" else json.dumps(dict(good, apiKeySource="user"))
    )
    run = Mock(side_effect=[subprocess.CompletedProcess([], 0, v, "") for v in (status, bad)])
    monkeypatch.setattr(subprocess, "run", run)
    launch = Mock(side_effect=AssertionError("unexpected dispatch"))
    monkeypatch.setattr(subprocess, "Popen", launch)
    env = sp.build_session_env(cli=cli)
    billing.verify_login(cli, env, tmp_path)
    with pytest.raises(billing.BillingError, match="unverified"):
        sp.run_session([cli, "unused"], tmp_path, env=env)
    assert run.call_count == 2
    assert run.call_args.kwargs["env"] == env
    launch.assert_not_called()


def test_orchestra_cli_grants_only_the_selected_run(monkeypatch):
    from orchestra import cli

    captured = []

    def fake_main(args):
        captured.append((args, sp.build_session_env(cli="codex")))
        return 0

    monkeypatch.setattr(cli, "_cli_main", fake_main)
    assert cli.main(["--api-for-run", "openai", "review"]) == 0
    assert cli.main(["review"]) == 0
    assert captured[0][0] == captured[1][0] == ["review"]
    assert captured[0][1]["CODEX_API_KEY"] == "dummy-CODEX_API_KEY"
    assert "CODEX_API_KEY" not in captured[1][1]


def test_codex_login_with_path_warning():
    from bob_tools.models import subscription

    note = "WARNING: proceeding, even though we could not update PATH: Operation not permitted (os error 1)"
    success = "Logged in using ChatGPT"
    assert subscription("codex", note, success)
    assert subscription("codex", note.replace("update PATH", "create PATH aliases"), success)
    assert subscription("codex", "", note + "\n" + success)
    for extra in ("Logged in using API key", "not signed in", success, note + " API key"):
        assert not subscription("codex", success, extra)
    assert not subscription("codex", success, note, 1)


def test_paused_provider_starts_no_client(monkeypatch, tmp_path):
    """The CLI must not start, not even its login check."""
    policy = tmp_path / "policy.json"
    rule = {"provider": "openai", "model": None, "reason": "OpenAI is off."}
    policy.write_text(json.dumps({"version": 1, "revision": 1, "rules": [rule]}))
    monkeypatch.setenv("BOB_PROVIDER_POLICY", str(policy))
    started = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: started.append(a))
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: started.append(a))
    with pytest.raises(billing.BillingError, match="OpenAI is off. No model request sent"):
        billing.verify_login("codex", {}, tmp_path)
    with pytest.raises(billing.BillingError):
        billing.check_policy(["codex", "exec", "-m", "gpt-6"], {})
    billing.check_policy(["claude", "-p", "--model", "opus"], {})
    with pytest.raises(billing.BillingError):
        billing.check_endpoint("https://openrouter.ai/api/v1", "openai/gpt-6")
    assert not started


def test_desktop_review_checks_same_login_and_keeps_codex_native(monkeypatch, tmp_path):
    monkeypatch.setattr(billing, "_desktop_launcher", None)
    script = tmp_path / "launcher.py"
    script.touch()
    billing.use_desktop_launcher(str(script))
    checked = Mock(return_value=subprocess.CompletedProcess([], 0, json.dumps(dict(
        loggedIn=True, authMethod="claude.ai", apiProvider="firstParty", subscriptionType="max"
    )), ""))
    monkeypatch.setattr(subprocess, "run", checked)
    billing.verify_login("claude", {})
    prefix = [sys.executable, "-IB", str(script), "--review"]
    assert checked.call_args.args[0] == prefix + ["auth", "status", "--json"]
    assert billing.client_command(["claude", "-p"], {}) == prefix + ["-p"]
    assert billing.client_command(["codex", "exec"], {})[0] == "codex"
    with pytest.raises(billing.BillingError):
        billing.client_command(["claude", "-p"], {"ANTHROPIC_API_KEY": "dummy"})
