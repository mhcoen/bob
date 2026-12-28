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


def test_export_visible_only_in_candidate(tmp_path):
    import hashlib
    from types import SimpleNamespace
    from mcloop.managed import Candidate, command, dirty

    root = tmp_path / "project"
    refs = root / "ref/website"
    refs.mkdir(parents=True)
    (refs / "README.md").write_text("# Reference pictures\n- picture-01.jpg: Picture\n")
    (refs / "picture-01.jpg").write_bytes(b"\xff\xd8image")
    (refs / "other.txt").write_text("private")
    inputs = desktop.website_inputs(root)
    run = dict(id="test", documents=[], website={
        name: hashlib.sha256(data).hexdigest() for name, data in inputs.items()
    })
    candidate = Candidate(SimpleNamespace(folder=tmp_path, run=run), root)
    candidate.path.mkdir()
    command(candidate.path, "init", "-q")
    candidate.copy_website()
    assert desktop.website_inputs(candidate.path) == inputs
    assert not (candidate.path / "ref/website/other.txt").exists()
    assert not dirty(candidate.path)
    (refs / "picture-01.jpg").write_bytes(b"\xff\xd8changed")
    with pytest.raises(ValueError, match="changed after preview"):
        candidate.copy_website()
