"""Local Bob run protocol. The controller side depends only on the standard library.

One private directory per Bob project, outside the checkout. One writer (the
worker) publishes state after launch. The app posts single-use, addressed
decisions. Closing the window never closes the worker's lease.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from uuid import uuid4

from . import notify, review_guard, skipped_reviews, worker_identity

VERSION = 2
ACTIVE = ("starting", "running", "waiting")
MODES = ("one", "stage", "all", "verify", "adopt", "reverify")
CLIENTS = ("claude", "codex")


def store(path: Path, data: dict) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as out:
        json.dump(data, out)
        out.flush()
        os.fsync(out.fileno())
    os.replace(out.name, path)


def load(path: Path) -> dict:
    try:
        value = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    if not isinstance(value, dict):
        raise ValueError("Invalid Bob run state.")
    return value


def note_path(folder: Path, run: dict) -> Path:
    return folder / f"note-{run['id']}-{run.get('notes', 0)}"


def instruction(value: str) -> str:
    if not isinstance(value, str) or len(value) > 8000 or "\0" in value:
        raise ValueError("Use up to 8,000 characters for the next edit.")
    return value.strip()


def rejection(data):
    """Read the final failed task only, including workers predating structured detail."""
    detail = data.get("detail", "")
    if data.get("state") != "failed" or not detail.startswith("Task failed: "):
        return ""
    summary = data.get("output", "").rpartition("\nFailed: ")[2]
    if not summary or detail.splitlines()[0][13:] not in summary.splitlines()[0]:
        return ""
    reason = summary.partition("\n")[2].strip().splitlines()
    return (
        reason[0][:4000] if reason and reason[0].startswith("Requirement review rejected:") else ""
    )


def blocked_review(data):
    if data.get("reviewBlocked"):
        return data["reviewFinding"]
    if data.get("state") != "failed" or not data.get("detail", "").startswith(
        "Requirement review blocked"
    ):
        return ""
    summary = data.get("output", "").rpartition("\nFailed: ")[2]
    for line in summary.splitlines()[1:]:
        if line.strip().startswith("Requirement review blocked:"):
            return line.strip()[:4000]
    return ""


def repair_preview(folder, root, previous):
    """Only reuse exact files that the previous worker exposed to Code."""
    blocked = blocked_review(previous)
    reason = blocked or rejection(previous)
    if not reason or not previous.get("availableInCode") or previous.get("root") != str(root):
        return {}
    task = load(folder / "manual-task")
    saved = folder / ("candidate-" + previous["id"])
    plan = root / "PLAN.md"
    if blocked and task:
        key = task["taskID"] + "\n" + task["label"]
        checkpoint = (
            root / ".mcloop/review-resume" / (hashlib.sha256(key.encode()).hexdigest() + ".json")
        )
        saved_review = load(checkpoint)
        if (
            saved_review.get("task") != key
            or saved_review.get("baseline") != task["base"]
            or task["client"] != previous["client"]
        ):
            return {}
    if (
        not task.get("taskID")
        or task.get("root") != str(root)
        or task.get("file") != "PLAN.md"
        or (
            not blocked
            and previous["detail"].splitlines()[0]
            != f"Task failed: [{task['taskID']}] {task['label']}"
        )
        or not saved.is_dir()
        or saved.is_symlink()
        or str(saved) != previous.get("candidate")
        or task["base"] != git(root, "rev-parse", "HEAD")
        or task["base"] != git(saved, "rev-parse", "HEAD")
        or task["branch"] != git(root, "symbolic-ref", "HEAD")
        or not plan.is_file()
        or hashlib.sha256(plan.read_bytes()).hexdigest() != task["digest"]
    ):
        return {}
    names = set(git(saved, "diff", "--cached", "--no-renames", "--name-only", "-z").split("\0"))
    names -= {"", "PLAN.md", "BUGS.md", *previous.get("documents", [])}
    dirty = {
        line[3:]: line[:2]
        for line in git(root, "status", "--porcelain=v1", "--no-renames", "-zuall").split("\0")
        if line
    }
    hashes = {}
    for name in sorted(names):
        path = root / name
        if (
            dirty.get(name) not in (" M", "??")
            or not path.is_file()
            or path.resolve() != path
            or path.stat().st_size > 8 << 20
            or name in ("SPEC.md", "SOFTWARE_DESIGN.md", "mcloop.json")
            or name.startswith((".mcloop/", ".duplo/", ".orchestra/"))
        ):
            return {}
        original = git(saved, "show", ":" + name, raw=True)
        if path.read_bytes() != original:
            return {}
        hashes[name] = hashlib.sha256(original).hexdigest()
    if not hashes:
        return {}
    result = dict(task=task["taskID"], reason=reason, files=hashes)
    if blocked:
        result.update(resumeReview=True, client=task["client"], previous=previous["id"])
    result["token"] = hashlib.sha256(json.dumps(result, sort_keys=True).encode()).hexdigest()
    return result


def _alert_stop(folder: Path, run: dict, *, background=False):
    """One claim across the worker, its parent and later recovery polls."""
    if not run.get("stopAlerts") or run.get("userStopped"):
        return
    reason = notify.stop_reason(run["state"], run.get("detail") or "")
    if not reason or not re.fullmatch("[a-f0-9]{32}", run["id"]):
        return
    try:
        if (folder / ("interrupt-" + run["id"])).exists():
            return
        # State is private to the controller. Never write into the project.
        (folder / ("alert-" + run["id"])).touch(mode=0o600, exist_ok=False)
    except OSError:
        return

    def send():
        notify.send_stop(run["root"], run.get("activeTask", ""), reason, desktop=True)

    if background:
        threading.Thread(target=send, daemon=True).start()
    else:
        send()


def _reap(proc, folder, run_id):
    proc.wait()
    # A killed worker cannot publish a final state. Reuse lease-based recovery.
    try:
        current = load(folder / "state")
        if current.get("id") == run_id and current.get("state") in ACTIVE:
            status(folder)
    except (OSError, ValueError):
        # The project may already have been removed.
        pass


def status(folder: Path) -> dict:
    data = load(folder / "state")
    if not data:
        return {}
    # The worker writes its final state before process exit releases the lease.
    # Keep actions such as Keep local unavailable until ownership actually ends.
    lease = folder / "lease"
    if data["state"] in ACTIVE or (data.get("ended") and lease.exists()):
        with lease.open("rb") as stream:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                if data["state"] not in ACTIVE:
                    data = dict(data, state="running", detail="Finishing the previous run.")
            else:
                data = load(folder / "state")
                if data["state"] in ACTIVE:
                    data = dict(
                        data,
                        state="lost",
                        question=None,
                        detail="Worker exited unexpectedly. Inspect recovery before restarting.",
                    )
        data["interrupting"] = (folder / ("interrupt-" + data["id"])).is_file()
    if data.get("state") == "lost" and not data.get("ready") and data.get("version") == VERSION:
        failure = folder / ("startup-" + data["id"])
        detail = (
            failure.read_text()[:240]
            if failure.is_file()
            else "Worker did not start. Check the Python environment."
        )
        data.update(state="failed", detail=detail)
    if data.get("delivery") and data["state"] not in ACTIVE:
        data = dict(data, state="publication")
    elif data["state"] == "lost" and data.get("interrupting"):
        data = dict(
            data, detail="Interrupted by request. Inspect the unfinished work before resuming."
        )
    _alert_stop(folder, data, background=True)
    if data["state"] in ("adopted", "verified") and data.get("snapshot"):
        try:
            unchanged = fingerprint(Path(data["root"]), "")["token"] == data["snapshot"]
        except (OSError, ValueError):
            unchanged = False
        if not unchanged:
            data = dict(
                data,
                state="changed",
                detail="Changed since verification. Check this revision again.",
            )
    if blocked := blocked_review(data):
        data["reviewBlocked"] = True
        data["reviewFinding"] = blocked
        data["detail"] = (
            "Review paused while reading a screenshot. The completed edit is saved."
            if "codec can't decode byte 0x89" in blocked
            else blocked
        )
    if reason := rejection(data):
        data["reviewFinding"] = reason
        data["detail"] = data["detail"].splitlines()[0] + "\n" + reason
    data["notePending"] = note_path(folder, data).is_file()
    if data.get("root"):
        data["skippedReviews"] = skipped_reviews.listing(Path(data["root"]))
    return data


def control(folder: Path, packet: dict, current: dict) -> None:
    if (
        not current
        or current.get("ended")
        or current["id"] != packet.get("run")
        or current["state"] not in ACTIVE
    ):
        raise ValueError("The run changed. Refresh McLoop.")
    if packet["op"] == "guide_run":
        note = instruction(packet.get("text", ""))
        path = note_path(folder, current)
        if current["mode"] in ("adopt", "verify", "publish", "reverify") or not note:
            raise ValueError("Give the next editor an instruction.")
        if packet.get("notes") != current.get("notes", 0) or path.exists():
            raise ValueError("The queue changed. Check McLoop before adding another instruction.")
        store(path, {"text": note})
        return
    if packet["op"] == "interrupt":
        (folder / ("interrupt-" + current["id"])).touch(mode=0o600, exist_ok=True)
        return
    question = current.get("question")
    if not question or packet.get("question") != question["id"]:
        raise ValueError("This question is no longer pending.")
    choice, text = packet.get("choice"), packet.get("text", "")
    if choice not in question["choices"] or not isinstance(text, str) or len(text) > 8000:
        raise ValueError("Select an available response.")
    if question["kind"] == "observe" and choice != "pending" and not text.strip():
        raise ValueError("Describe what you observed first.")
    path = folder / ("answer-" + question["id"])
    result = dict(choice=choice, text=text.strip())
    # All app requests are serialized by the room transaction. The worker
    # never reuses a question ID or reads an answer for another question.
    if path.exists() and load(path) != result:
        raise ValueError("An answer was already recorded.")
    store(path, result)


ACCOUNT_FOLDERS = ("CODEX_HOME", "CLAUDE_CONFIG_DIR")


def environment(accounts: dict | None = None) -> dict:
    env = {
        k: os.environ[k]
        for k in ("HOME", "PATH", "TMPDIR", "LANG", "SSH_AUTH_SOCK", *ACCOUNT_FOLDERS)
        if k in os.environ
    }
    # The caller's choice of account for this run. Only a full folder path is accepted.
    for key, value in (accounts or {}).items():
        if key not in ACCOUNT_FOLDERS or not isinstance(value, str) or not os.path.isabs(value):
            raise ValueError("Unsupported account setting.")
        env[key] = value
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def git(root: Path, *args: str, optional=False, raw=False, timeout=8):
    try:
        proc = subprocess.run(
            [
                "/usr/bin/git",
                "--no-optional-locks",
                "--no-pager",
                "-c",
                "core.fsmonitor=false",
                "-c",
                "core.hooksPath=/dev/null",
                *args,
            ],
            cwd=root,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout,
            env=environment(),
        )
    except subprocess.TimeoutExpired as exc:
        raise ValueError("Git inspection timed out.") from exc
    if proc.returncode:
        if optional:
            return ""
        raise ValueError("Cannot inspect Git. Check this project in Terminal.")
    return proc.stdout if raw else proc.stdout.decode(errors="replace").rstrip()


def changes(root: Path, revision: str = "") -> str:
    if not (root / ".git").exists() or git(root, "rev-parse", "--show-prefix"):
        raise ValueError("No Git checkout at this project root.")
    if not revision and not git(root, "rev-parse", "--verify", "HEAD", optional=True):
        return "No commits yet."
    if revision:
        if not re.fullmatch(r"[0-9a-f]{7,40}", revision):
            raise ValueError("Choose a recorded commit.")
        args: tuple[str, ...] = (
            "show",
            "--format=short",
            "--no-ext-diff",
            "--no-textconv",
            revision,
            "--",
        )
    else:
        args = ("diff", "--no-ext-diff", "--no-textconv", "HEAD", "--")
    diff = git(root, *args)
    return diff[:64000] + ("\n… Truncated at 64,000 characters." if len(diff) > 64000 else "")


def destination(root: Path) -> dict:
    """Bind approval to the actual upstream ref and the push endpoint, without storing URLs."""
    branch = git(root, "symbolic-ref", "--quiet", "HEAD", optional=True)
    if not branch:
        return {}
    fmt = "%(upstream:remotename)%00%(upstream:remoteref)%00%(upstream)"
    fields = git(root, "for-each-ref", "--format=" + fmt, branch).split("\0")
    if len(fields) != 3:
        return {}
    remote, ref, tracking = fields
    if not remote or remote.startswith("-") or remote == "." or not ref.startswith("refs/heads/"):
        return {}
    urls = git(root, "remote", "get-url", "--push", "--all", remote).splitlines()
    tip = git(root, "rev-parse", "--verify", tracking, optional=True)
    if len(urls) != 1 or not tip or urls[0] != git(root, "remote", "get-url", remote):
        return {}
    return dict(
        branch=branch,
        remote=remote,
        ref=ref,
        tip=tip,
        endpoint=hashlib.sha256(urls[0].encode()).hexdigest(),
    )


def same_destination(target, earlier):
    return bool(target and earlier and target == dict(earlier, tip=target["tip"]))


def held_tip(root, held, earlier, target):
    if not same_destination(target, earlier):
        raise ValueError("Restore the approved branch and destination before verification.")
    head = git(root, "rev-parse", "HEAD")
    if git(root, "merge-base", held, head, optional=True) != held:
        raise ValueError("The held commit is outside this branch. Reconcile its history first.")
    if git(root, "merge-base", earlier["tip"], target["tip"], optional=True) != earlier["tip"]:
        raise ValueError("Remote history changed. Reconcile the branch first.")
    # Only the committed tree is verified and pushed. Never include a dirty
    # reviewed input in that tree or carry an unresolved index across approval.
    protected = {
        "PLAN.md",
        "BUGS.md",
        "SPEC.md",
        "SOFTWARE_DESIGN.md",
        "local.md",
        "mcloop.json",
        ".orchestra/config.json",
        ".mcloop/config.json",
        ".duplo/duplo.json",
    }
    protected.update(review_guard.snapshot(root).get("files", {}))
    status = git(root, "status", "--porcelain=v1", "-zuall", "--no-renames", raw=True)
    for entry in status.split(b"\0"):
        if not entry:
            continue
        name = os.fsdecode(entry[3:])
        if entry[:2] not in (b" M", b" D", b" T", b"??"):
            raise ValueError(
                f"Resolve conflicts and clear staged changes for {name!r} before verification."
            )
        if entry[:2] == b"??" and name.startswith((".duplo/", ".mcloop/")):
            # Private state stays outside the committed tree. Review evidence
            # is checked independently against the live inputs.
            continue
        if name in protected:
            raise ValueError(
                f"Reconcile reviewed documents, inputs or settings before verification ({name!r})."
            )
    return head


def reconcile_held(folder, root, session):
    """A fresh observation of the original remote can retire an external push."""
    held = session.get("heldRevision")
    if not held or session.get("delivery") or session.get("root") != str(root):
        return False
    target = destination(root)
    if not same_destination(target, session.get("heldTarget") or session.get("target")):
        return False
    try:
        remote = git(
            root, "ls-remote", "--refs", target["remote"], target["ref"], optional=True
        ).split()
    except ValueError:
        return False
    if (
        len(remote) != 2
        or remote[1] != target["ref"]
        or git(root, "merge-base", held, remote[0], optional=True) != held
    ):
        return False
    with (folder / "lease").open("a") as lease:
        fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        current = load(folder / "state")
        if (
            current.get("id") != session["id"]
            or current.get("heldRevision") != held
            or current.get("delivery")
            or destination(root) != target
        ):
            raise ValueError("Publication changed. Refresh before starting.")
        current.update(
            heldRevision=None,
            heldTarget=None,
            held=False,
            pushed=held,
            detail=f"Confirmed {held[:12]} on the approved remote branch.",
        )
        store(folder / "state", current)
    return True


def website_inputs(root):
    """Only the bounded website export, never arbitrary private reference files."""
    from duplo.review_status import read

    fd = os.open(root, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        index = "ref/website/README.md"
        raw = read(fd, index, 65536)
        if not raw or not raw.startswith(b"# Reference pictures\n"):
            return {}
        result = {index: raw}
        for n in range(1, 25):
            name = f"picture-{n:02d}.jpg"
            if b"- " + name.encode() + b":" not in raw:
                continue
            path = "ref/website/" + name
            data = read(fd, path, 2 << 20)
            if not data or not data.startswith(b"\xff\xd8"):
                raise ValueError("Reapply the document to refresh " + path)
            result[path] = data
        return result
    finally:
        os.close(fd)


def fingerprint(root: Path, prior: str) -> dict:
    """Read run inputs only when the operator requests a launch preview."""
    create = not (root / ".git").exists()
    if (
        (root / ".git").is_symlink()
        or (create and any((parent / ".git").exists() for parent in root.parents))
        or (not create and git(root, "rev-parse", "--show-prefix"))
    ):
        raise ValueError("Use the repository root. McLoop cannot commit outside this project.")
    if any((root / name).is_symlink() for name in (".mcloop", ".orchestra", "logs")):
        raise ValueError("Use local directories for McLoop state, Orchestra settings and logs.")
    info = root.stat()
    if create:
        # No git init, no temporary index and no changes on preview.
        head = remote = upstream = destinations = ""
        branch = "New local repository"
        entries = []
        for folder, dirs, files in os.walk(root):
            for name in sorted(dirs + files):
                entries.append(str((Path(folder) / name).relative_to(root)))
                if name == ".git" or len(entries) > 10000:
                    raise ValueError(
                        "Review and initialize this project in Git before starting McLoop."
                    )
        lines = ["?? " + name for name in sorted(entries)]
        status_text = "\n".join(lines)
    else:
        head = git(root, "rev-parse", "--verify", "HEAD", optional=True)
        branch = git(root, "branch", "--show-current")
        if not branch:
            raise ValueError("Check out a branch first.")
        status_text = git(root, "status", "--porcelain=v1", "--untracked-files=all")
        remote = git(root, "remote")
        upstream = git(root, "rev-parse", "--abbrev-ref", "@{upstream}", optional=True)
        destinations = git(root, "remote", "-v")
        lines = git(
            root, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--no-renames"
        ).split("\0")
    target = destination(root) if head else {}
    outgoing = []
    if target:
        tip = target["tip"]
        if git(root, "merge-base", tip, head, optional=True) != tip:
            target = {}
        else:
            outgoing = git(root, "log", "--format=%H %s", tip + ".." + head).splitlines()
    build = worker_identity.expected()
    review = review_guard.snapshot(root)
    identity = [
        review,
        build["digest"],
        target,
        git(root, "ls-files", "--stage", "-z") if not create else "",
        str(root),
        info.st_dev,
        info.st_ino,
        prior,
        head,
        branch,
        status_text,
        remote,
        upstream,
        destinations,
    ]
    website = {k: hashlib.sha256(v).hexdigest() for k, v in website_inputs(root).items()}
    identity.append(website)
    checksum = hashlib.sha256(json.dumps(identity).encode())
    for path in [
        root / k
        for k in (
            "PLAN.md",
            "BUGS.md",
            "SPEC.md",
            "SOFTWARE_DESIGN.md",
            "mcloop.json",
            ".orchestra/config.json",
            ".mcloop/config.json",
            ".mcloop/errors.json",
            ".mcloop/task-baseline",
            ".mcloop/interrupted.json",
        )
    ] + [Path.home() / ".mcloop/config.json", Path.home() / ".orchestra/config.json"]:
        if path.is_symlink():
            raise ValueError(f"Inspect the symbolic link for {path.name} before running.")
        if path.exists():
            if not path.is_file() or path.stat().st_size > 8 << 20:
                raise ValueError(f"Cannot verify {path.name} safely.")
            checksum.update(path.name.encode() + b"\0" + path.read_bytes())
    # Include content changes even if a dirty path retains the same Git status.
    for line in lines:
        if not line:
            continue
        path = root / line[3:]
        if path.exists() or path.is_symlink():
            st = path.lstat()
            checksum.update(repr((line, st.st_ino, st.st_size, st.st_mtime_ns)).encode())
    documents = [
        line[3:]
        for line in lines
        if line[3:] in ("PLAN.md", "BUGS.md", "SPEC.md", "SOFTWARE_DESIGN.md")
    ]
    return dict(
        website=website,
        documents=documents if head else [],
        target=target,
        outgoing=outgoing,
        branch=branch,
        create=create,
        head=head[:12],
        upstream=upstream,
        remotes=remote.splitlines(),
        dirty=status_text[:6000],
        review=review,
        build=build,
        token=checksum.hexdigest(),
        path=str(root),
    )


def fix_options(root: Path):
    """Recreate selectable patches locally. The UI sends only their digests back."""
    entries = git(root, "status", "-zuall", "--no-renames", raw=True).split(b"\0")
    choices = []
    for entry in entries:
        if not entry:
            continue
        name = entry[3:].decode("utf8", errors="replace")
        path = root / name
        if (
            name.startswith((".mcloop/", ".duplo/", "logs/"))
            or name
            in (
                "PLAN.md",
                "BUGS.md",
                "SPEC.md",
                "SOFTWARE_DESIGN.md",
                "mcloop.json",
                ".orchestra/config.json",
            )
            or any(x in name for x in (".env", ".pem", ".key", "credentials.json", "secrets"))
            or path.is_symlink()
            or not path.is_file()
            or path.stat().st_size > 1 << 20
        ):
            continue
        kind = {b"??": "new", b" M": "edit", b"MM": "edit", b"M ": "staged", b"A ": "staged"}.get(
            entry[:2]
        )
        if not kind:
            continue
        if kind == "new":
            parts = [path.read_bytes()]
            header = b""
        else:
            flags = ["--cached"] if kind == "staged" else []
            diff = git(
                root,
                "--literal-pathspecs",
                "diff",
                "--no-ext-diff",
                "--no-textconv",
                "--no-color",
                "--no-renames",
                "--src-prefix=a/",
                "--dst-prefix=b/",
                *flags,
                "--",
                name,
                raw=True,
            )
            header, *parts = re.split(rb"(?m)(?=^@@ )", diff)
        for part in parts:
            data = header + part
            if b"\0" in data:
                continue
            key = hashlib.sha256(entry + b"\0" + data).hexdigest()
            choices.append(dict(id=key, path=name, kind=kind, data=data))
    return choices


def fix_preview(folder, root, review=None):
    tick = (review or {}).get("tickTask")
    task = tick or load(folder / "manual-task")
    if not task or task["root"] != str(root) or task["base"] != git(root, "rev-parse", "HEAD"):
        return {}
    options = [
        dict(
            id=o["id"],
            path=o["path"],
            kind=o["kind"],
            diff=o["data"].decode(errors="replace")[:8000],
        )
        for o in fix_options(root)
    ]
    return dict(task=task, options=options)


def start(
    folder: Path,
    root: Path,
    python: Path,
    preview: dict,
    packet: dict,
    *,
    retry_push=False,
    provider_policy: Path | None = None,
    provider_usage: str = "",
    accounts: dict | None = None,
    desktop_launcher: str | None = None,
) -> dict:
    if packet.get("token") != preview["token"] or packet.get("confirm") is not True:
        raise ValueError("The checkout or run changed. Review the launch again.")
    mode, client = packet.get("mode"), packet.get("client")
    if not preview["head"] and (mode == "verify" or packet.get("initial") is not True):
        raise ValueError("Review and approve the initial Git commit first.")
    if mode not in MODES or client not in CLIENTS:
        raise ValueError("Choose a run scope and subscription.")
    approval = preview.get("review", {})
    standalone = (
        approval.get("standaloneAvailable")
        and packet.get("standalone") is True
        and mode in ("one", "stage", "all")
        and not retry_push
    )
    tick = approval.get("tickTask") if mode == "adopt" and not retry_push else None
    if (
        not standalone
        and not retry_push
        and mode != "verify"
        and approval.get("blocked")
        and not tick
    ):
        raise ValueError(preview["review"]["blocked"])
    push = mode != "verify" and packet.get("push") is True
    if push and not preview["target"]:
        raise ValueError("Set an upstream and reconcile the branch before pushing.")
    if push and preview["outgoing"] and packet.get("includeEarlier") is not True:
        raise ValueError("Approve the listed earlier commits or choose local commits only.")
    if (
        not retry_push
        and mode != "verify"
        and any(name != "PLAN.md" or not tick for name in preview["documents"])
        and packet.get("includeDocuments") is not True
    ):
        raise ValueError("Review the changed project documents before including them.")
    selected: list[str] | None = []
    if mode == "adopt":
        task = tick or load(folder / "manual-task")
        if tick and (packet.get("revalidate") != tick["digest"] or push):
            raise ValueError("Approve local revalidation against the verified checklist first.")
        if not task or task["id"] != packet.get("task") or task["root"] != str(root):
            raise ValueError("Refresh the stopped task before verifying a fix.")
        if tick:
            # Manual work has no editor. The subscription review path selects
            # the other provider relative to the configured editor slot.
            reviewer = packet.get("tickReviewer")
            if reviewer not in CLIENTS:
                raise ValueError("Choose a subscription reviewer for this task.")
            client = "claude" if reviewer == "codex" else "codex"
        else:
            client = task["client"]
        selected = packet.get("selected")
        if (
            not isinstance(selected, list)
            or not selected
            or not all(isinstance(k, str) for k in selected)
            or not set(selected) <= {x["id"] for x in fix_options(root)}
        ):
            raise ValueError("Select the changes to verify again.")
    if desktop_launcher and client != "codex":
        raise ValueError("Choose Codex for this desktop run.")
    folder.mkdir(mode=0o700, exist_ok=True)
    with (folder / "lease").open("a") as lease:
        try:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("A worker already owns this project.") from exc
        previous = load(folder / "state")
        if (
            previous.get("root") == str(root)
            and (previous.get("review", {}).get("baseline") or previous.get("enrolled"))
            and not approval.get("baseline")
            and mode != "verify"
            and not retry_push
        ):
            raise ValueError("Restore the missing review evidence before starting more work.")
        if previous.get("install"):
            raise ValueError("Finish the interrupted local commit before starting more work.")
        if packet.get("previous") != previous.get("id", ""):
            raise ValueError("This start was already superseded.")
        repair = {}
        if not retry_push and mode in ("one", "stage", "all"):
            repair = repair_preview(folder, root, previous)
            if (
                blocked_review(previous)
                and previous.get("availableInCode")
                and (not repair or repair.get("client") != client)
            ):
                raise ValueError("Refresh the saved review and use its original editor.")
            if (repair or packet.get("repair")) and (
                not repair or packet.get("repair") != repair["token"]
            ):
                raise ValueError("Saved review work changed. Reopen Resume before starting.")
        held = previous.get("heldRevision") if previous.get("root") == str(root) else None
        if mode == "reverify" and not (push and held):
            raise ValueError("Select the held revision and approve publication first.")
        publish_tip = None
        if held and push and not retry_push:
            if mode != "reverify":
                raise ValueError("Reverify held work before another push.")
            publish_tip = held_tip(
                root, held, previous.get("heldTarget") or previous.get("target"), preview["target"]
            )
            if publish_tip != held and packet.get("reverifyTip") != publish_tip:
                raise ValueError("Approve the entire held range through the current tip.")
            if packet.get("reverify") != held or client != previous.get("heldClient"):
                raise ValueError(
                    "Approve verification with the original editor and independent reviewer first."
                )
        now = time.time()
        run = dict(
            heldRevision=held,
            publishTip=publish_tip,
            heldTarget=previous.get("heldTarget", previous.get("target")) if held else None,
            enrolled=bool(
                approval.get("baseline")
                or (
                    previous.get("root") == str(root)
                    and (previous.get("enrolled") or previous.get("review", {}).get("baseline"))
                )
            ),
            standalone=approval if standalone else None,
            heldClient=previous.get("heldClient"),
            version=VERSION,
            build=preview["build"],
            review={} if standalone else approval,
            id=uuid4().hex,
            previous=packet["previous"],
            token=preview["token"],
            root=str(root),
            state="starting",
            stopAlerts=os.environ.get("MCLOOP_NOTIFY") != "0",
            activeTask=task.get("taskID", "") if mode == "adopt" else "",
            started=now,
            mode=mode,
            client=client,
            selected=selected,
            repair=repair,
            tickReviewer=reviewer if tick else None,
            task=task["id"] if mode == "adopt" else "",
            retry=packet.get("retry") is True,
            audit=packet.get("audit") is True,
            push=push,
            target=preview["target"] if push else {},
            website=preview.get("website", {}),
            documents=preview["documents"] if mode != "verify" else [],
            branch=preview["branch"],
            before=preview["head"],
        )
        if previous.get("delivery"):
            if not retry_push or previous["root"] != str(root):
                raise ValueError("Resolve the pending push before starting more work.")
            run.update(
                mode="publish",
                review=previous.get("review", {}),
                held=previous.get("held"),
                push=True,
                committed=previous["delivery"]["revision"],
                delivery=previous["delivery"],
                target=previous["delivery"]["target"],
                receipt=previous.get("receipt"),
            )
        elif retry_push:
            raise ValueError("This push has already been resolved.")
        note = instruction(packet.get("instruction", ""))
        if note and mode not in ("verify", "reverify"):
            store(note_path(folder, run), {"text": note})
        if previous:
            note_path(folder, previous).unlink(missing_ok=True)
        store(folder / "state", run)
        env = environment(accounts)
        if provider_policy:
            # Only the application supplies this path. Projects and packets cannot.
            env["BOB_PROVIDER_POLICY"] = str(provider_policy)
            env["BOB_PROVIDER_USAGE"] = provider_usage
        try:
            proc = subprocess.Popen(
                [
                    str(python),
                    "-IBu",
                    "-c",
                    worker_identity.BOOTSTRAP,
                    str(folder),
                    run["id"],
                    str(lease.fileno()),
                    *([desktop_launcher] if desktop_launcher else []),
                ],
                cwd=root,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                pass_fds=(lease.fileno(),),
                start_new_session=True,
            )
        except OSError:
            run.update(state="failed", detail="Could not launch the installed Bob engine.")
            store(folder / "state", run)
            _alert_stop(folder, run, background=True)
            raise
        threading.Thread(target=_reap, args=(proc, folder, run["id"]), daemon=True).start()
        return run


class Session:
    def __init__(self, folder, run):
        self.folder, self.run = folder, run
        self.output = ""
        self.last = 0.0
        self.lock = threading.RLock()
        self.waiting = threading.Lock()

    def publish(self, **fields):
        with self.lock:
            self.run.update(fields, output=self.output, updated=time.time())
            store(self.folder / "state", self.run)
            self.last = time.monotonic()

    def write(self, text):
        with self.lock:
            self.output = (self.output + text)[-12000:]
            if time.monotonic() - self.last > 1:
                self.publish()
        return len(text)

    def flush(self):
        pass

    def isatty(self):
        return False

    def watch(self):
        marker = self.folder / ("interrupt-" + self.run["id"])
        while True:
            if marker.exists():
                self.publish(
                    detail="Interrupt requested. Check the recovery records before restarting."
                )
                os.kill(os.getpid(), signal.SIGINT)
                return
            if self.run.get("output") != self.output and time.monotonic() - self.last > 1:
                self.publish()
            time.sleep(0.35)

    def editor_note(self, label):
        path = note_path(self.folder, self.run)
        note = load(path)
        if not note:
            return ""
        self.publish(notes=self.run.get("notes", 0) + 1, noteTask=label)
        path.unlink(missing_ok=True)
        return note["text"]

    def ask(self, kind, title, choices):
        identity = uuid4().hex
        question = dict(id=identity, kind=kind, title=title[:6000], choices=choices)
        self.publish(state="waiting", question=question)
        path = self.folder / ("answer-" + identity)
        while not path.is_file():
            time.sleep(0.2)
        result = load(path)
        self.publish(state="running", question=None)
        path.unlink(missing_ok=True)
        return result

    def hold(self, reason, restricted):
        """Wait at a request boundary. Restoring the provider continues the same task."""
        from bob_tools.provider_policy import ProviderPaused

        def title():
            return (
                reason + " McLoop is paused before its next model request. "
                "Turn the provider on to continue, or stop this run."
            )

        question = dict(id=uuid4().hex, kind="provider", title=title(), choices=["stop"])
        with self.waiting:
            self.publish(state="waiting", question=question)
            path = self.folder / ("answer-" + question["id"])
            while current := restricted():
                if current != reason:  # Another rule can hold the run after the first one ends.
                    reason = current
                    question = dict(question, title=title())
                    self.publish(question=question)
                if path.is_file():
                    path.unlink(missing_ok=True)
                    self.publish(state="running", question=None, userStopped=True)
                    raise ProviderPaused("Stopped by you. No model request sent.")
                time.sleep(0.5)
            self.publish(state="running", question=None)


def execute(session):
    from orchestra import billing

    from mcloop import completion, display, lifecycle, main, review_integration, verify_cmd

    r = session.run
    root = Path.cwd()
    if str(root) != r["root"] or fingerprint(root, r["previous"])["token"] != r["token"]:
        raise ValueError("Checkout changed before startup. Review again.")
    if r["mode"] not in ("publish", "verify") and (
        r.get("standalone") or r["review"]
    ) != review_guard.snapshot(root):
        raise ValueError("Review changed after preview.")
    if r["mode"] == "publish":
        from mcloop.managed import publish

        with completion.project_owner(root):
            completion.require_reconciled(root)
            publish(session, root, r["committed"])
        return "published", f"Confirmed {r['committed'][:12]} on the remote. No task was rerun."
    config = load(Path.home() / ".mcloop/config.json")
    if any(billing.mode(config, p) != "subscription" for p in ("openai", "anthropic")):
        raise ValueError("Bob runs require native subscription billing. Check McLoop settings.")
    if any(
        os.environ.get(k)
        for k in (
            "OPENAI_API_KEY",
            "ANTHROPIC_API_KEY",
            "CODEX_API_KEY",
            "ANTHROPIC_AUTH_TOKEN",
            "OPENROUTER_API_KEY",
        )
    ):
        raise ValueError("Unexpected API credentials in worker environment.")
    cli = r["client"]
    display.operator = session
    lifecycle.register_atexit_cleanup()
    try:
        if r["mode"] == "verify":
            with completion.project_owner(root):
                completion.require_reconciled(root)
                code, detail = verify_cmd.run_verify(root)
            if not code:
                session.publish(snapshot=fingerprint(root, "")["token"])
            return ("verified" if code == 0 else "failed"), detail
        model = subscription_model(config, r.get("tickReviewer") or cli)
        session.publish(model=model or "Client default")
        from mcloop.managed import Candidate

        with Candidate(session, root) as candidate:
            session.candidate = candidate
            if r["mode"] == "reverify":
                from mcloop.managed import publish

                with completion.project_owner(root):
                    completion.require_reconciled(root)
                    candidate.reverify_held()
                    tip = r.get("publishTip") or r["heldRevision"]
                    if tip != candidate.base:
                        raise ValueError("The approved branch tip changed.")
                    held_tip(
                        root,
                        r["heldRevision"],
                        r.get("heldTarget") or r["target"],
                        destination(root),
                    )
                    publish(session, root, tip)
                    return "published", "Verified and published the held commit. No task started."
            if r["mode"] == "adopt":
                with completion.project_owner(root):
                    completion.require_reconciled(root)
                    return candidate.adopt()
            result = main.run_loop(
                candidate.path / "PLAN.md",
                chain=[main.ChainEntry(cli, model)],
                cli=cli,
                stop_after_one=r["mode"] == "one",
                stop_after_stage=r["mode"] == "stage",
                no_audit=not r["audit"],
                retry=r["retry"],
                no_auto_reauthor=True,
            )
            if result.status == "failure":
                candidate.preserve()
        state = {"failure": "failed", "interrupted": "paused", "success": "returned"}.get(
            result.status, "failed"
        )
        return state, result.detail or (
            "McLoop returned. See the checklist and run summary." if result.ok else result.status
        )
    finally:
        lifecycle.shutdown_lifecycle()
        review_integration._terminate_reviewers()
        display.operator = None


def subscription_model(config: dict, client: str):
    for tier in config.get("chain", []):
        if (
            not isinstance(tier, dict)
            or tier.get("cli") != client
            or not tier.get("enabled", True)
            or tier.get("executor")
        ):
            continue
        model = tier.get("model", "")
        if isinstance(model, str) and re.fullmatch(
            r"(opus|sonnet|haiku|fable|claude-[a-zA-Z0-9.-]+)"
            if client == "claude"
            else r"(gpt-[a-zA-Z0-9.-]+|o[134](-[a-zA-Z0-9.-]+)?)",
            model,
        ):
            return model
    return None


def worker():
    folder = Path(sys.argv[1])
    run = load(folder / "state")
    if run["version"] != VERSION or run["id"] != sys.argv[2]:
        raise ValueError("Wrong McLoop worker identity.")
    fd = int(sys.argv[3])
    os.set_inheritable(fd, False)
    run["identity"] = worker_identity.verify(run["build"], "run")
    run["ready"] = True
    session = Session(folder, run)
    sys.stdout = sys.stderr = session
    session.publish(state="running")
    threading.Thread(target=session.watch, daemon=True).start()
    from bob_tools import provider_policy

    os.environ[provider_policy.RUN] = run["id"]
    provider_policy.pause = session.hold
    token = notify.collect_errors.set(True)
    try:
        state, detail = execute(session)
    except (Exception, SystemExit, KeyboardInterrupt) as exc:
        state, detail = "failed", f"{type(exc).__name__}: {exc}"
        if session.run.get("delivery"):
            state, detail = "publication", str(exc)
    finally:
        notify.collect_errors.reset(token)
    session.publish(state=state, detail=str(detail)[:1600], ended=time.time(), question=None)
    _alert_stop(folder, session.run)


def resolve_push(folder, root, python, packet):
    current = status(folder)
    if (
        not current.get("delivery")
        or current.get("root") != str(root)
        or current.get("id") != packet.get("run")
        or current["state"] in ACTIVE
    ):
        raise ValueError("Refresh the pending push first.")
    if packet["op"] == "retry_push":
        preview = fingerprint(root, current["id"])
        start(
            folder,
            root,
            python,
            preview,
            dict(
                mode="one",
                client=current["client"],
                previous=current["id"],
                confirm=True,
                token=preview["token"],
            ),
            retry_push=True,
        )
        return
    with (folder / "lease").open("a") as lease:
        try:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("Publication is still active.") from exc
        run = load(folder / "state")
        if run["id"] != current["id"] or not run.get("delivery"):
            raise ValueError("This push changed.")
        run.update(
            state="paused",
            delivery=None,
            detail="Automatic push stopped. Remote status unconfirmed. Local commit retained.",
        )
        store(folder / "state", run)


def reconcile(root, python, packet, *, folder=None):
    """Run recovery with the installed engine, never with project Python."""
    try:
        proc = subprocess.run(
            [
                str(python),
                "-IB",
                "-m",
                "mcloop.desktop",
                "--reconcile",
                *([str(folder)] if folder is not None else []),
            ],
            cwd=root,
            env=environment(),
            input=json.dumps(dict(packet, build=worker_identity.expected())),
            text=True,
            capture_output=True,
            timeout=25,
        )
    except subprocess.TimeoutExpired as exc:
        raise ValueError("Recovery timed out. Refresh the records before retrying.") from exc
    if proc.returncode:
        raise ValueError(
            "Cannot reconcile this receipt. Check for an active run or changed record."
        )
    result = json.loads(proc.stdout)
    if "error" in result:
        raise ValueError(result["error"])
    return result


def recovery_worker(folder=None):
    from mcloop import completion

    packet = json.load(sys.stdin)
    worker_identity.verify(packet.pop("build"), "recover")
    root = Path.cwd()
    if folder is None:
        return reconcile_records(root, packet)
    # The controller supplies the private directory, never the request body.
    with (folder / "lease").open("a") as lease:
        try:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("A worker still owns this delivery.") from exc
        with completion.project_owner(root):
            run = load(folder / "state")
            if (
                run.get("root") != str(root)
                or not run.get("install")
                or run["version"] not in (1, VERSION)
            ):
                raise ValueError("Refresh the interrupted delivery before continuing.")
            return reconcile_records(root, packet, folder, run)


def reconcile_records(root, packet, folder=None, run=None):
    from mcloop import completion

    token = fingerprint(root, "")["token"]
    pending = completion.pending_receipts(root)
    if any(
        Path(item["plan_path"]).name not in ("PLAN.md", "BUGS.md")
        or Path(item["plan_path"]).resolve().parent != root
        for _, item in pending
    ):
        raise ValueError("Recovery contains an unexpected checklist path.")
    report = completion.recovery_report(root)
    records = []
    for row in report["pending"]:
        item = row["receipt"]
        events = item["observations"]
        task = next((ev.get("task_text") for ev in reversed(events) if ev.get("task_text")), None)
        records.append(
            dict(
                id=item["id"],
                stage=item["stage"],
                created=item["created_at"],
                task=(task or ", ".join(t["text"] for t in item.get("tasks", [])))[:600],
                plan=Path(item["plan_path"]).name,
                changed=item["plan_before"] != row["current_plan"],
                before=item.get("baseline") or events[0].get("head", {}).get("stdout", "").strip(),
                steps=[str(ev.get("stage", "")) for ev in events[-8:]],
            )
        )
    intent = run["install"] if run else None
    handoff = run.get("handoff") if run else None
    evidence = [records, intent, run["id"] if run else None, handoff]
    token = hashlib.sha256((token + json.dumps(evidence, sort_keys=True)).encode()).hexdigest()
    if packet.get("op") == "finish_delivery":
        if not intent or packet.get("token") != token:
            raise ValueError("Recovery information changed. Review it again.")
        from mcloop.managed import finish_delivery

        finish_delivery(root, folder, run)
        return {"recovered": True}
    if packet.get("op") == "acknowledge":
        if intent:
            raise ValueError("Finish the interrupted local commit first.")
        if packet.get("token") != token:
            raise ValueError("Recovery information changed. Review it again.")
        reason = instruction(packet.get("reason", ""))
        if not reason:
            raise ValueError("Describe how you reconciled this run.")
        completion.acknowledge(root, packet.get("receipt"), reason)
        return {"acknowledged": True}
    return dict(
        token=token,
        install=intent,
        handoff=bool(handoff),
        records=records,
        head=report["current_git"]["head"]["stdout"].strip(),
        status=report["current_git"]["status"]["stdout"][:6000],
    )


if __name__ == "__main__":
    if sys.argv[1:2] == ["--reconcile"]:
        try:
            print(json.dumps(recovery_worker(Path(sys.argv[2]) if len(sys.argv) == 3 else None)))
        except (ValueError, RuntimeError, OSError) as exc:
            print(json.dumps({"error": str(exc)}))
    else:
        worker()
