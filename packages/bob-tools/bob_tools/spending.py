"""Ask the application to record a metered request before it is sent.

Set BOB_SPENDING to a JSON list with the command to run. It reads one JSON object
and prints one. Without it, nothing changes.

  {"op": "reserve", "provider", "model", "bytes", "reason", "job"}
      -> {"id": "...", "limit": {"max_tokens": 65536}}
         or {"refused": "why", "wait": true}
  {"op": "check", ...the same fields} -> {} or a refusal. This records nothing.
  {"op": "finish", "id", "provider", "status", "body": {"usage": {...}}} -> {}
  {"op": "release" | "uncertain", "id"} -> {}

The application owns prices, limits and the ledger. No prompt text is passed.
"""

from __future__ import annotations

import json
import os
import subprocess
import time

from bob_tools import provider_policy

VARIABLE = "BOB_SPENDING"
EVERY = 5.0


class SpendingRefused(ValueError):
    """No request was sent."""


def _ask(packet: dict) -> dict:
    command = json.loads(os.environ[VARIABLE])
    done = subprocess.run(
        command,
        input=json.dumps(packet),
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    reply = json.loads(done.stdout)
    if not isinstance(reply, dict):
        raise ValueError("Unexpected reply")
    return reply


def _request(
    op: str, provider: str, model: str, size: int, reason: str, job: str
) -> dict:
    packet = dict(
        op=op, provider=provider, model=model, bytes=size, reason=reason, job=job
    )
    try:
        reply = _ask(packet)
        if op == "reserve" and "refused" not in reply:
            return dict(id=reply["id"], limit=dict(reply["limit"]))
        return reply
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return dict(refused="Cannot record this cost. No model request sent.")


def wait(provider: str, model: str, size: int, reason: str = "", job: str = "") -> None:
    """Hold a supervised run until its spending limit has room. Nothing is reserved."""
    if not os.environ.get(VARIABLE):
        return
    asked = [0.0, ""]

    def current() -> str:
        # The caller polls often. Each check starts a program, so space them out.
        if not asked[0] or time.monotonic() - asked[0] >= EVERY:
            reply = _request("check", provider, model, size, reason, job)
            if reply.get("refused") and not reply.get("wait"):
                raise SpendingRefused(str(reply["refused"]))
            asked[:] = [time.monotonic(), str(reply.get("refused", ""))]
        return asked[1]

    while reason_now := current():
        if provider_policy.pause is None:
            raise SpendingRefused(reason_now)
        provider_policy.pause(reason_now, current)


def reserve(provider: str, model: str, size: int, reason: str, job: str = "") -> dict:
    """Return the reservation, or an empty one when no application records spending."""
    if not os.environ.get(VARIABLE):
        return {}
    while True:
        wait(provider, model, size, reason, job)
        reply = _request("reserve", provider, model, size, reason, job)
        if "refused" not in reply:
            return reply
        if not reply.get("wait") or provider_policy.pause is None:
            raise SpendingRefused(str(reply["refused"]))
        # Another request took the remaining budget first.
        time.sleep(0.5)


def settle(held: dict, op: str, **details) -> None:
    """Report the outcome. If this fails, the application keeps the whole reservation."""
    if not held:
        return
    try:
        _ask(dict(op=op, id=held["id"], **details))
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        pass
