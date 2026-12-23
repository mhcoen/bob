"""Bounded, best-effort status for observers. Never used for recovery."""

from __future__ import annotations

import json
import os
import tempfile
import threading
from collections import deque
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# Set once in an isolated desktop worker. Terminal callers retain stdin.
operator: Any | None = None


class PublicationPaused(RuntimeError):
    """Task effects are settled. Only the approved Git push remains."""

    status = "publication"


def candidate():
    return getattr(operator, "candidate", None)


def publish_enabled() -> bool:
    return operator is None or bool(operator.run["push"])


class Display:
    def __init__(self, receipt: Path):
        self.receipt = receipt
        self.checkpoint = ""
        self.can_stop = False
        self.events: deque[dict] = deque(maxlen=48)
        self.lock = threading.Lock()

    def emit(self, kind: str, **fields: Any) -> None:
        with self.lock:
            self.events.append(
                dict(timestamp=datetime.now(timezone.utc).isoformat(), kind=kind, **fields)
            )
            try:
                with tempfile.NamedTemporaryFile(
                    mode="w", dir=self.receipt.parent, delete=False
                ) as stream:
                    json.dump(
                        dict(id=self.receipt.stem, events=list(self.events), stop=self.can_stop),
                        stream,
                    )
                os.replace(stream.name, self.receipt.parent / "display")
            except (OSError, ValueError, TypeError):
                # Optional telemetry must never change execution or retry behavior.
                pass


current: ContextVar[Display | None] = ContextVar("display", default=None)


def report(kind: str, **fields: Any) -> None:
    display = current.get()
    if display is not None:
        display.emit(kind, **fields)


def enable_boundary_stop() -> None:
    display = current.get()
    if display:
        display.can_stop = True
        display.emit("preparing")


def boundary_stop_requested() -> bool:
    display = current.get()
    if not display or not display.can_stop:
        return False
    marker = display.receipt.with_name("stop-" + display.receipt.stem)
    if not marker.exists():
        return False
    display.can_stop = False
    display.emit("stopping")
    return True


def orchestra_options(cfg: Any, workflow: str) -> dict:
    display = current.get()
    if display is None:
        return {}
    from orchestra.adapters._subprocess import get_activity_with_age
    from orchestra.progress import stderr_reporter

    terminal = stderr_reporter(activity_getter=get_activity_with_age)
    pattern = str(cfg.workflow(workflow).pattern)[:100]

    def forward(event: Any) -> None:
        terminal(event)
        actors = ", ".join(c.role or c.state_name for c in event.children or ())
        display.emit(
            event.kind,
            pattern=pattern,
            index=event.index,
            total=event.total,
            model=(event.model or event.adapter or "")[:100],
            actor=(actors or event.role or event.state_name)[:200],
        )

    return {"progress_callback": forward}
