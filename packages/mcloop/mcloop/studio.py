"""Dependency-light project inspection shared by McLoop and Bob Desktop.

No providers, shell commands or migrations. Inspection never writes. All paths are relative
to a caller-validated directory descriptor. Reports are diagnostic, never proof.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import stat
from contextlib import ExitStack, contextmanager
from pathlib import Path

from . import _planfile_compat as checklist

VERSION = 1
_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


def plan_rows(plan: str, bugs: str = "") -> dict:
    rows = []
    selected = None
    for name, text in (("BUGS.md", bugs), ("PLAN.md", plan)):
        if not text.strip():
            continue
        tasks = checklist.parse_text(text, Path(name))
        if selected is None:
            selected = checklist.find_next(tasks)
        _flatten(rows, name, tasks, selected, 0, text.splitlines())
    if any(row["failed"] for row in rows):
        for row in rows:
            row["next"] = False
    return {"tasks": rows, "version": VERSION}


def _flatten(rows, name, tasks, selected, depth, lines):
    for task in tasks:
        body = []
        for offset in range(task.line_number + 1, min(len(lines), task.line_number + 32)):
            line = lines[offset]
            if line.strip() and (not line[0].isspace() or line.lstrip().startswith("- [")):
                break
            body.append(line.strip())
        rows.append(
            dict(
                file=name,
                line=task.line_number,
                label=task.text[:1200],
                id=task.task_id,
                phase=task.stage[:180],
                body=(task.body or "\n".join(body).strip())[:1400],
                depth=depth,
                done=task.checked,
                failed=task.failed,
                next=task is selected,
                parent=bool(task.children),
            )
        )
        _flatten(rows, name, task.children, selected, depth + 1, lines)


@contextmanager
def _child(parent, name):
    fd = os.open(name, _FLAGS | os.O_DIRECTORY, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _file(parent, name):
    with os.fdopen(os.open(name, _FLAGS, dir_fd=parent), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Unsafe McLoop record")
        yield stream


def _read(fd, name, budget):
    with _file(fd, name) as stream:
        raw = stream.read(min(budget[0], 8 << 20) + 1)
        budget[0] -= len(raw)
        if budget[0] < 0 or len(raw) > 8 << 20:
            raise ValueError("McLoop history exceeds the inspection limit")
        record = json.loads(raw)
        if not isinstance(record, dict):
            raise ValueError("Malformed McLoop record")
        return record


def _owned(fd):
    try:
        with _file(fd, "owner.lock") as stream:
            try:
                fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            return False
    except FileNotFoundError:
        return False


def _fields(obj, keys):
    if not isinstance(obj, dict):
        raise ValueError("Malformed McLoop observation")
    return {k: str(obj[k])[:300] for k in keys.split() if isinstance(obj.get(k), (int, str))}


def _receipts(directory, result, budget):
    result["owned"] = _owned(directory)
    latest = {}
    for name in os.listdir(directory):
        if not name.endswith(".json"):
            continue
        receipt = _read(directory, name, budget)
        kind = receipt.get("schema_version")
        states = {
            1: ("verified", "commit_returned", "plan_updated", "settled", "acknowledged"),
            2: ("active", "returned", "acknowledged"),
        }
        stage = receipt.get("stage")
        events = receipt.get("observations")
        if (
            kind not in states
            or stage not in states[kind]
            or name != f"{receipt.get('id')}.json"
            or not isinstance(receipt.get("created_at"), str)
            or not isinstance(events, list)
            or not events
        ):
            raise ValueError("Unrecognized completion receipt")
        if stage not in ("settled", "acknowledged", "returned"):
            result["pending"] += 1
        rank = (stage == "active", receipt["created_at"])
        if kind not in latest or rank > latest[kind][0]:
            latest[kind] = rank, receipt
    for kind, (_, record) in latest.items():
        item = _fields(record, "stage created_at id")
        item["plan"] = Path(str(record.get("plan_path", ""))).name
        item["events"] = [
            _fields(e, "stage timestamp task_id task_text model attempt outcome")
            for e in record["observations"][-32:]
        ]
        if kind == 2:
            latest_task = next(
                (
                    e
                    for e in reversed(record["observations"])
                    if isinstance(e, dict) and e.get("stage") == "task_selected"
                ),
                None,
            )
            if latest_task:
                item["task"] = _fields(latest_task, "task_id task_text timestamp")
            result["execution"] = item
            result["active"] = item["stage"] == "active" and result["owned"]
        else:
            result["completion"] = item
    if "execution" in result:
        try:
            live = _read(directory, "display", budget)
        except FileNotFoundError:
            return
        if live.get("id") == result["execution"]["id"] and isinstance(live.get("events"), list):
            identity = result["execution"]["id"]
            if (
                result["active"]
                and live.get("stop") is True
                and re.fullmatch("[a-f0-9]{32}", identity)
            ):
                result["canStop"] = True
                try:
                    os.stat("stop-" + identity, dir_fd=directory, follow_symlinks=False)
                    result["requested"] = True
                except FileNotFoundError:
                    pass
            result["steps"] = [
                _fields(e, "timestamp pattern kind index total actor model revision output_age")
                for e in live["events"][-48:]
            ]


def inspect_crashes(fd: int) -> dict:
    """Summaries only. Keep stack traces and application state out of the UI feed."""
    try:
        with _child(fd, ".mcloop") as folder, _file(folder, "errors.json") as stream:
            raw = stream.read((4 << 20) + 1)
        if len(raw) > 4 << 20:
            raise ValueError("Crash log too large")
        entries = json.loads(raw)
        if not isinstance(entries, list) or not all(isinstance(e, dict) for e in entries):
            raise ValueError("Invalid crash log")
        items = []
        for e in entries[-12:]:
            item = _fields(e, "timestamp exception_type description line fix_attempts")
            item["source"] = Path(str(e.get("source_file", ""))).name[:100]
            items.append(item)
        return dict(count=len(entries), items=items)
    except FileNotFoundError:
        return dict(count=0)
    except (OSError, ValueError, TypeError, RecursionError):
        return dict(error="Cannot read the crash log safely. Check .mcloop/errors.json.")


def inspect_run(fd: int) -> dict:
    result = dict(owned=False, active=False, pending=0)
    budget = [32 << 20]
    try:
        with _child(fd, ".mcloop") as folder:
            try:
                with _child(folder, "completions") as directory:
                    _receipts(directory, result, budget)
            except FileNotFoundError:
                pass
            try:
                with _child(folder, "review-resume") as reviews:
                    result["savedReviews"] = sum(
                        name.endswith(".json") for name in os.listdir(reviews)
                    )
            except FileNotFoundError:
                pass
            try:
                with _child(folder, "runs") as runs:
                    summary = _read(runs, "latest.json", budget)
                    result["summary"] = _fields(
                        summary, "run_start run_end terminal_status stop_reason"
                    )
                    for field in ("full_suite_passed", "build_passed"):
                        if type(summary.get(field)) is bool:
                            result["summary"][field] = summary[field]
                    result["lastTasks"] = [
                        _fields(task, "task_id text outcome model commit_hash attempts")
                        for task in (summary.get("tasks") or [])[-12:]
                    ]
                    result["commits"] = [
                        _fields({"id": sha}, "id").get("id", "")[:12]
                        for sha in (summary.get("commit_hashes") or [])[-8:]
                    ]
            except FileNotFoundError:
                pass
    except FileNotFoundError:
        pass
    except (OSError, ValueError, TypeError, RecursionError):
        return dict(
            owned=False,
            active=False,
            pending=0,
            error="Unable to inspect all McLoop records safely. Check recovery in Terminal.",
        )
    return result


def request_stop(fd: int, identity: str) -> None:
    """Only post a stop for the exact currently owned execution. Repeats are harmless."""
    if not isinstance(identity, str) or not re.fullmatch("[a-f0-9]{32}", identity):
        raise ValueError("Invalid run identifier.")
    with _child(fd, ".mcloop") as folder, _child(folder, "completions") as directory:
        state = dict(pending=0)
        _receipts(directory, state, [32 << 20])
        if not state.get("canStop") or state["execution"]["id"] != identity:
            raise ValueError("This McLoop run is no longer accepting stop requests.")
        try:
            marker = os.open(
                "stop-" + identity,
                os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                0o600,
                dir_fd=directory,
            )
        except FileExistsError:
            return
        os.close(marker)


@contextmanager
def existing_owners(fd):
    """Keep existing McLoop and Duplo ownership locks through replacement."""
    with ExitStack() as locks:
        for parent, child in ((".mcloop", "completions"), (".duplo", "operations")):
            try:
                top = locks.enter_context(_child(fd, parent))
                sub = locks.enter_context(_child(top, child))
                if parent == ".duplo":
                    for entry in os.listdir(sub):
                        if entry.endswith(".json"):
                            state = _read(sub, entry, [1 << 20])
                            if state.get("stage") not in ("done", "acknowledged"):
                                raise ValueError("Reconcile pending Duplo file operations first.")
                owner = locks.enter_context(_file(sub, "owner.lock"))
                fcntl.flock(owner, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except FileNotFoundError:
                continue
            except BlockingIOError as exc:
                raise ValueError("Wait for McLoop or Duplo to release the folder.") from exc
        yield
