"""Bootstrap the worker before importing either application package."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

PROTOCOL = 2
PACKAGES = ("bob_tools", "duplo", "orchestra", "mcloop")
OPERATIONS = ("run", "recover", "design", "plan", "apply", "revise")


def source(base):
    h = hashlib.sha256()
    for name in PACKAGES:
        root = base / "packages" / name.replace("_", "-") / name
        if not (root / "__init__.py").is_file():
            raise ValueError("Missing engine package: " + name)
        for item in sorted(root.rglob("*")):
            if item.suffix in (".py", ".orc", ".txt", ".json", ".md") and item.is_file():
                h.update(str(item.relative_to(base)).encode() + b"\0")
                h.update(hashlib.sha256(item.read_bytes()).digest())
    return h.hexdigest()


def describe(base):
    def git(*args):
        try:
            return subprocess.check_output(
                ["git", "-C", str(base), *args], timeout=4, stderr=subprocess.DEVNULL, text=True
            ).strip()
        except (OSError, subprocess.SubprocessError):
            return None

    changes = git("status", "--porcelain", "--", "packages")
    return dict(
        protocol=PROTOCOL,
        revision=git("rev-parse", "HEAD"),
        modified=None if changes is None else bool(changes),
        digest=source(base),
        operations=list(OPERATIONS),
    )


def expected():
    bundled = Path(__file__).with_name("engine.json")
    if bundled.exists():
        return json.loads(bundled.read_text())
    return describe(Path(__file__).resolve().parents[3])


def verify(expected, operation):
    base = Path(sys.prefix).resolve().parent
    paths = {}
    for name in PACKAGES:
        spec = importlib.util.find_spec(name)
        if not spec or not spec.origin:
            raise ValueError("Missing installed package: " + name)
        path = Path(spec.origin).resolve().parent
        if path != base / "packages" / name.replace("_", "-") / name:
            raise ValueError("Unexpected engine location for " + name)
        paths[name] = str(path)
    if (
        expected.get("protocol") != PROTOCOL
        or operation not in OPERATIONS
        or operation not in expected.get("operations", [])
        or expected.get("digest") != source(base)
    ):
        raise ValueError("Engine changed. Rebuild Bob with the matching engine before continuing.")
    return dict(
        python=sys.executable,
        paths=paths,
        protocol=PROTOCOL,
        digest=expected["digest"],
        operations=list(OPERATIONS),
    )


# Same argument layout as python -m. Only a restricted error category is retained.
BOOTSTRAP = """
import json,sys,runpy,pathlib,re
folder=pathlib.Path(sys.argv[1])
run_id=sys.argv[2]
try:
    runpy.run_module('mcloop.desktop',run_name='__main__',alter_sys=True)
except Exception as error:
    detail='Worker did not start. Check the installed engine and its dependencies.'
    if isinstance(error,ModuleNotFoundError) and re.fullmatch(
            '[A-Za-z0-9_.]{1,90}',error.name or ''):
        detail='Worker did not start. Missing module: '+error.name
    elif isinstance(error,ImportError):
        detail='Engine import failed. Reinstall matching dependencies and rebuild Bob.'
    elif isinstance(error,SyntaxError):
        detail='Engine syntax error. Check the Python version and rebuild Bob.'
    elif isinstance(error,ValueError) and str(error).startswith((
            'Engine changed.', 'Unexpected engine location',
            'Wrong McLoop worker','Missing installed package')):
        detail='Worker did not start. '+str(error)[:160]
    (folder/('startup-'+run_id)).write_text(detail)
    sys.exit(1)
"""
