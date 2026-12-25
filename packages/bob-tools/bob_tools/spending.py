"""Ask the application to record a metered request before it is sent.

Set BOB_SPENDING to a JSON list with the command to run. It reads one JSON object
and prints one. Without it, nothing changes.

  {"op": "reserve", "provider", "model", "bytes", "reason", "job"}
      -> {"id": "...", "limit": {"max_tokens": 65536}} or {"refused": "why"}
  {"op": "finish", "id", "provider", "status", "body": {"usage": {...}}} -> {}
  {"op": "release" | "uncertain", "id"} -> {}

The application owns prices, limits and the ledger. No prompt text is passed.
"""

from __future__ import annotations

import json
import os
import subprocess

VARIABLE = "BOB_SPENDING"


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


def reserve(provider: str, model: str, size: int, reason: str, job: str = "") -> dict:
    """Return the reservation, or an empty one when no application records spending."""
    if not os.environ.get(VARIABLE):
        return {}
    try:
        reply = _ask(
            dict(
                op="reserve",
                provider=provider,
                model=model,
                bytes=size,
                reason=reason,
                job=job,
            )
        )
        if "refused" not in reply:
            return dict(id=reply["id"], limit=dict(reply["limit"]))
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        raise SpendingRefused(
            "Cannot record this cost. No model request sent."
        ) from None
    raise SpendingRefused(str(reply["refused"]))


def settle(held: dict, op: str, **details) -> None:
    """Report the outcome. If this fails, the application keeps the whole reservation."""
    if not held:
        return
    try:
        _ask(dict(op=op, id=held["id"], **details))
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        pass
