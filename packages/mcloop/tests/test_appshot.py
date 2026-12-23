"""The actual appshot script with disposable identity and capture tools."""

import subprocess
from pathlib import Path

import pytest


@pytest.mark.parametrize("fault", ["none", "no-window", "changed", "failed", "empty"])
def test_isolated_capture_only(tmp_path, fault):
    script = Path(__file__).resolve().parents[1] / "bin" / "appshot"

    def tool(name, body):
        path = tmp_path / name
        path.write_text("#!/bin/sh\nset -eu\n" + body + "\n")
        path.chmod(0o700)

    tool("swiftc", 'cp "$PWD/identity" "$3"')
    tool(
        "identity",
        """
test "$1" = "--identity" && test "$2" = "Fixture" || exit 2
test "$3" -gt 0
test "$4" = "$PWD/Fixture"
test "$FAULT" != no-window || exit 1
if test "$FAULT" = changed && test -f attempted; then
    echo "$3:89"
else
    echo "$3:88"
fi""",
    )
    tool("Fixture", "exit 0")
    tool(
        "screencapture",
        """
echo "$1 $2" >> attempted
test "$FAULT" != failed || exit 1
if test "$FAULT" = empty; then
    touch "$4"
else
    echo fresh > "$4"
fi""",
    )
    dest = tmp_path / "out.png"
    dest.write_text("old")
    proc = subprocess.run(
        [
            "/bin/bash",
            str(script),
            "Fixture",
            str(dest),
            "--launch",
            str(tmp_path / "Fixture"),
            "--timeout",
            "0",
            "--wait",
            "0",
        ],
        cwd=tmp_path,
        env={"PATH": f"{tmp_path}:/bin:/usr/bin", "FAULT": fault, "TMPDIR": str(tmp_path)},
        capture_output=True,
        timeout=5,
    )
    assert (proc.returncode == 0) == (fault == "none"), proc.stderr
    assert dest.read_text().strip() == ("fresh" if fault == "none" else "old")
    if fault == "no-window":
        assert not (tmp_path / "attempted").exists()
    else:
        assert (tmp_path / "attempted").read_text().splitlines() == ["-l 88"]
