"""Background reviews that a provider switch held back.

One file per commit in .mcloop/skipped-reviews. "waiting" means that nothing was sent.
The reviewer renames it to "started" just before its request, so only one process can run
it and a restart never repeats it. A finished review removes the file.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

from bob_tools import provider_policy

STATES = ("waiting", "started")
_PROVIDERS = {"claude_code": "anthropic", "codex": "openai"}


def folder(project_dir: Path) -> Path:
    return project_dir / ".mcloop" / "skipped-reviews"


def hold_reason(config: dict) -> str:
    """Why this reviewer cannot be used now, or an empty string. Never waits."""
    model = str(config.get("model") or "")
    provider = _PROVIDERS.get(config.get("backend", "rest"))
    if provider is None:
        provider = provider_policy.destination(config.get("base_url", ""), model)
    try:
        return provider_policy.restriction(provider, model)
    except provider_policy.ProviderPaused as exc:
        return str(exc)


def record(project_dir: Path, commit: str, reason: str) -> None:
    where = folder(project_dir)
    where.mkdir(parents=True, exist_ok=True)
    data = json.dumps(dict(commit=commit, reason=reason, at=time.time()))
    draft = where / (commit + ".draft")
    draft.write_text(data)
    draft.replace(where / (commit + ".waiting"))


def claim(project_dir: Path, commit: str) -> bool:
    """Take this review for one attempt. Exactly one caller can succeed."""
    path = folder(project_dir) / commit
    try:
        path.with_suffix(".waiting").rename(path.with_suffix(".started"))
        path.with_suffix(".started").touch()  # An interrupted attempt ages from here.
    except OSError:
        return False
    return True


def finish(project_dir: Path, commit: str) -> None:
    (folder(project_dir) / (commit + ".started")).unlink(missing_ok=True)


def listing(project_dir: Path) -> list[dict]:
    rows = []
    for state in STATES:
        for path in folder(project_dir).glob("*." + state):
            if not re.fullmatch(r"[0-9a-f]{6,64}", path.stem):
                continue
            try:
                data = json.loads(path.read_text())
                rows.append(
                    dict(
                        commit=path.stem,
                        state=state,
                        reason=str(data["reason"])[:300],
                        at=float(data["at"]),
                    )
                )
            except (OSError, ValueError, KeyError, TypeError):
                continue
    return sorted(rows, key=lambda row: row["at"])


def clear(project_dir: Path, state: str = "", before: float | None = None) -> None:
    for name in (state,) if state else STATES:
        for path in folder(project_dir).glob("*." + name):
            try:
                if before is None or path.stat().st_mtime < before:
                    path.unlink()
            except OSError:
                pass
