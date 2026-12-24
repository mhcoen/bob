import json
import subprocess
import sys

import pytest

from mcloop import desktop, worker_identity


def test_wrong_worker_refused():
    with pytest.raises(ValueError):
        worker_identity.verify({"protocol": 0}, "run")


def test_startup_report_without_private_traceback(tmp_path):
    (tmp_path / "lease").touch()
    desktop.store(tmp_path / "state", dict(id="task", version=desktop.VERSION, state="starting"))
    program = worker_identity.BOOTSTRAP.replace(
        "runpy.run_module('mcloop.desktop',run_name='__main__',alter_sys=True)",
        "raise ModuleNotFoundError('private data', name='example_dependency')",
    )
    subprocess.run([sys.executable, "-c", program, str(tmp_path), "task"], check=False)
    state = desktop.status(tmp_path)
    assert "example_dependency" in state["detail"]
    assert "private data" not in json.dumps(state)
    assert state["state"] == "failed"


def test_matching_install_and_post_preview_change(tmp_path, monkeypatch):
    from types import SimpleNamespace

    env = tmp_path / ".venv"
    monkeypatch.setattr(worker_identity.sys, "prefix", str(env))
    packages = {}
    for name in worker_identity.PACKAGES:
        path = tmp_path / "packages" / name.replace("_", "-") / name / "__init__.py"
        path.parent.mkdir(parents=True)
        path.touch()
        packages[name] = SimpleNamespace(origin=str(path))
    monkeypatch.setattr(worker_identity.importlib.util, "find_spec", packages.get)
    preview = worker_identity.describe(tmp_path)
    assert worker_identity.verify(preview, "run")["digest"] == preview["digest"]
    path.write_text("# modified after preview")
    with pytest.raises(ValueError, match="Engine changed"):
        worker_identity.verify(preview, "run")


def test_engine_description_uses_noninteractive_git(tmp_path, monkeypatch):
    calls = []

    def inspect(args, **options):
        calls.append((args, options))
        return subprocess.CompletedProcess(
            args, 0, b"revision\n" if "rev-parse" in args else b"", b""
        )

    monkeypatch.setattr(subprocess, "run", inspect)
    monkeypatch.setattr(worker_identity, "source", lambda base: "digest")
    description = worker_identity.describe(tmp_path)
    assert len(calls) == 2
    for _, options in calls:
        assert options["env"]["GIT_TERMINAL_PROMPT"] == "0"
        assert options["stdin"] == subprocess.DEVNULL
        assert options["timeout"] == 4
    assert description["modified"] is False
    assert description["revision"] == "revision"
