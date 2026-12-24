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
