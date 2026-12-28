"""Notifications via Telegram and iMessage."""

from __future__ import annotations

import os
import re
import socket
import subprocess
import urllib.parse
import urllib.request
from contextvars import ContextVar
from pathlib import Path

collect_errors = ContextVar("collect_errors", default=False)

ENV_FILE = Path.home() / ".claude" / "telegram-hook.env"


def _load_env() -> dict[str, str]:
    vals = {}
    try:
        for line in ENV_FILE.read_text().splitlines():
            line = line.strip()
            if line and "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                vals[k.strip()] = v.strip()
    except OSError:
        pass
    return vals


def _get_config() -> tuple[str, str, str]:
    """Load notification config from env vars and env file at call time."""
    env = _load_env()
    bot_token = os.environ.get("TELEGRAM_BOT_TOKEN") or env.get("TELEGRAM_BOT_TOKEN", "")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID") or env.get("TELEGRAM_CHAT_ID", "")
    imessage_id = os.environ.get("IMESSAGE_ID") or env.get("IMESSAGE_ID", "")
    return bot_token, chat_id, imessage_id


def _send_telegram(text: str, *, plain: bool = False) -> None:
    if "PYTEST_CURRENT_TEST" in os.environ:
        return
    bot_token, chat_id, _ = _get_config()
    if not bot_token or not chat_id:
        return
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    fields = {"chat_id": chat_id, "text": text}
    if not plain:
        fields["parse_mode"] = "Markdown"
    data = urllib.parse.urlencode(fields).encode()
    req = urllib.request.Request(url, data=data)
    try:
        with urllib.request.urlopen(req, timeout=10):
            pass
    except Exception:
        pass


def _send_imessage(text: str) -> None:
    if "PYTEST_CURRENT_TEST" in os.environ:
        return
    _, _, imessage_id = _get_config()
    if not imessage_id:
        return
    chat_id = f"any;-;{imessage_id}"
    script = (
        'tell application "Messages"\n'
        f'  send "{_escape_applescript(text)}" to chat id "{_escape_applescript(chat_id)}"\n'
        "end tell"
    )
    try:
        subprocess.run(["osascript", "-e", script], capture_output=True, timeout=10)
    except Exception:
        pass


def _escape_applescript(s: str) -> str:
    return s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "").replace("\r", "")


def notify(message: str, level: str = "info") -> None:
    """Send a notification. Default: Telegram. Set MCLOOP_IMESSAGE=1 for iMessage.

    Set MCLOOP_NOTIFY=0 to disable all notifications.
    """
    if os.environ.get("MCLOOP_NOTIFY") == "0":
        return
    if level == "error" and collect_errors.get():
        return
    prefix = {"info": "", "warning": "Warning: ", "error": "ERROR: "}.get(level, "")
    if os.environ.get("MCLOOP_IMESSAGE"):
        _send_imessage(f"McLoop: {prefix}{message}")
    else:
        _send_telegram(f"*McLoop* {prefix}{message}")


def stop_reason(state: str, detail: str) -> str:
    """Use fixed descriptions. Exceptions and review output can contain private data."""
    if state == "lost":
        return "Worker exited unexpectedly"
    if state == "publication":
        return "Could not confirm the push"
    if state != "failed" or detail.startswith(
        ("User observation and ", "User observation recorded;")
    ):
        return ""
    text = detail.lower()
    for match, reason in (
        ("claude subscription login unverified", "Claude subscription login unverified"),
        ("codex subscription login unverified", "Codex subscription login unverified"),
        ("requirement review rejected", "Requirement review rejected"),
        ("requirement review blocked", "Requirement review blocked"),
        ("checks failed", "Checks failed"),
        ("test failed", "Tests failed"),
        ("commit failed", "Commit failed"),
        ("audit failed", "Audit failed"),
        ("worker did not start", "Worker failed to start"),
        ("could not launch", "Worker failed to start"),
        ("task failed", "Task failed"),
    ):
        if match in text:
            return reason
    return "Run failed"


def send_stop(root: str, task: str, reason: str, *, desktop: bool) -> None:
    """A delivery failure must never change a run's result."""
    if not reason or os.environ.get("MCLOOP_NOTIFY") == "0":
        return
    try:
        host = socket.gethostname().split(".")[0]
        project = " ".join(Path(root).name.split())[:100]
        lines = [f"🔴 McLoop stopped — {host}", f"Project: {project}"]
        if re.fullmatch(r"[A-Za-z]+-[0-9]{1,16}", task or ""):
            lines.append(f"Task: {task}")
        lines.append(f"Error: {reason}")
        lines.append(
            "Open McLoop in Bob to review and resume."
            if desktop
            else "Check the run log before restarting McLoop."
        )
        _send_telegram("\n".join(lines), plain=True)
    except Exception:
        pass
