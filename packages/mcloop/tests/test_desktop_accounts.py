"""A run started from the desktop keeps the account its caller chose."""

import pytest

from mcloop import desktop


def test_environment_carries_only_account_folders(monkeypatch):
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/accounts/claude/first")
    env = desktop.environment({"CODEX_HOME": "/accounts/codex/second"})
    assert env["CODEX_HOME"] == "/accounts/codex/second"
    assert env["CLAUDE_CONFIG_DIR"] == "/accounts/claude/first"
    assert "CODEX_HOME" not in desktop.environment()


@pytest.mark.parametrize(
    "accounts",
    [{"OPENAI_API_KEY": "/x"}, {"CODEX_HOME": "relative/folder"}, {"CODEX_HOME": 3}],
)
def test_environment_refuses_anything_else(accounts):
    with pytest.raises(ValueError):
        desktop.environment(accounts)
