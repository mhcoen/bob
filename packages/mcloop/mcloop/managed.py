"""Desktop task checkout and delivery. No editor runs in the user's index."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

from mcloop import display
from mcloop.desktop import destination, environment, git


def command(root, *args, data=None):
    result = subprocess.run(
        ["/usr/bin/git", "--literal-pathspecs", *args],
        cwd=root,
        input=data if data is not None else b"",
        capture_output=True,
        env=environment(),
        timeout=90,
    )
    if result.returncode:
        raise RuntimeError(f"Git {args[0]} failed. Inspect the checkout before continuing.")
    return result.stdout


def dirty(root):
    lines = command(root, "status", "--porcelain=v1", "--no-renames", "-zuall")
    return {os.fsdecode(line[3:]): line[:2] for line in lines.split(b"\0") if line}


def publish(session, root, revision):
    target = session.run["target"]
    if destination(root) != target or git(root, "rev-parse", "HEAD") != revision:
        raise RuntimeError("The branch or destination changed. Publication paused.")
    remote, ref = target["remote"], target["ref"]
    observed = command(root, "ls-remote", "--refs", remote, ref).split()
    if not observed or observed[0].decode() != target["tip"]:
        raise RuntimeError("The remote changed. Publication paused.")
    command(
        root,
        "-c",
        f"remote.{remote}.mirror=false",
        "push",
        "--no-follow-tags",
        "--recurse-submodules=no",
        remote,
        revision + ":" + ref,
    )
    session.publish(target=dict(target, tip=revision), pushed=revision)
    display.report("push_returned", revision=revision[:12])


class Candidate:
    """Run against HEAD with a private index, object store and no push remote.

    Only McLoop's runtime channel is shared, including its owner lock and
    receipts. The checkout is a separation of changes, not a security sandbox.
    """

    def __init__(self, session, root):
        self.session, self.root = session, root
        self.path = session.folder / ("candidate-" + session.run["id"])
        self.pending = None
        self.ticked = {}
        self.included = set(session.run["documents"])
        self.keep = False

    def __enter__(self):
        from mcloop.git_ops import _ensure_git, _stage_safe

        root, path = self.root, self.path
        if not self.session.run["before"]:
            _ensure_git(root)
            if not git(root, "rev-parse", "--verify", "HEAD", optional=True):
                _stage_safe(root, label="initial commit")
                command(root, "commit", "-m", "Record initial project")
        self.base = git(root, "rev-parse", "HEAD")
        self.branch = git(root, "symbolic-ref", "HEAD")
        if self.session.run["before"] and (
            self.branch != "refs/heads/" + self.session.run["branch"]
            or not self.base.startswith(self.session.run["before"])
        ):
            raise ValueError("The starting branch changed.")
        self.original = dirty(root)
        if any(
            status not in (b" M", b"??")
            for name, status in self.original.items()
            if name in self.included
        ):
            raise ValueError("Commit or unstage project documents before including them.")
        if any(
            self.original.get(x) not in (None, b"??")
            for x in ("mcloop.json", ".orchestra/config.json", ".mcloop/config.json")
        ):
            raise ValueError("Resolve edited run settings before starting.")
        path.mkdir(mode=0o700)
        command(path, "init", "-q")
        objects = git(root, "rev-parse", "--path-format=absolute", "--git-path", "objects")
        (path / ".git/objects/info/alternates").write_text(objects + "\n")
        (path / ".git/info/exclude").write_text(
            "/.mcloop\n/logs/\n*.pyc\n__pycache__/\n/PLAN.md.lock\n/BUGS.md.lock\n"
        )
        for key in ("user.name", "user.email"):
            value = git(root, "config", "--get", key, optional=True)
            if value:
                command(path, "config", key, value)
        command(path, "checkout", "--quiet", "--detach", self.base)
        runtime = path / ".mcloop"
        (root / ".mcloop").mkdir(exist_ok=True)
        if runtime.exists() or runtime.is_symlink():
            raise ValueError("Tracked McLoop state requires a separate clean project checkout.")
        runtime.symlink_to(root / ".mcloop", target_is_directory=True)
        for name in self.included:
            shutil.copy2(root / name, path / name)
        self.inputs = {name: (root / name).read_bytes() for name in self.included}
        from mcloop.main import _ensure_bugs_file

        _ensure_bugs_file(path / "BUGS.md")
        self.session.publish(candidate=str(path))
        return self

    def __exit__(self, kind, exc, tb):
        if kind is None and not self.keep:
            shutil.rmtree(self.path)
            self.session.publish(candidate="")
        else:
            self.session.publish(candidate=str(self.path))

    def check_base(self):
        if (
            git(self.path, "rev-parse", "HEAD") != self.base
            or git(self.root, "rev-parse", "HEAD") != self.base
            or git(self.root, "symbolic-ref", "HEAD") != self.branch
        ):
            raise RuntimeError("The branch changed during the task. Review the candidate.")

    def complete(self, message, tasks, plan):
        from mcloop._planfile_compat import check_off
        from mcloop.git_ops import _sanitize_commit_msg, _stage_safe

        self.check_base()
        for task in tasks:
            check_off(plan, task)
            self.ticked[id(task)] = task
        # Discard staging decisions from tools in the private checkout.
        command(self.path, "read-tree", "HEAD")
        _stage_safe(self.path, label="verified task")
        if (
            (self.path / "BUGS.md").read_bytes() == b"## Bugs\n\n"
            and git(self.path, "ls-files", "--", "BUGS.md")
            and not git(self.path, "ls-tree", "HEAD", "--", "BUGS.md")
        ):
            command(self.path, "restore", "--staged", "--", "BUGS.md")
        names = set(
            git(self.path, "diff", "--cached", "--no-renames", "--name-only", "-z").split("\0")
        ) - {""}
        if not names:
            raise RuntimeError("No verified changes to commit.")
        self.guard_paths(names)
        command(self.path, "commit", "-q", "-m", _sanitize_commit_msg(message))
        revision = git(self.path, "rev-parse", "HEAD")
        if git(self.path, "rev-parse", "HEAD^") != self.base:
            raise RuntimeError("Unexpected commit in the private checkout.")
        command(
            self.root,
            "fetch",
            "--no-write-fetch-head",
            "--no-tags",
            "--no-recurse-submodules",
            str(self.path),
            revision,
        )
        self.guard_paths(names)
        if (
            git(self.root, "rev-parse", "HEAD") != self.base
            or git(self.root, "symbolic-ref", "HEAD") != self.branch
        ):
            raise RuntimeError("The original branch changed.")
        # Restore only the selected paths. Other staged entries and unstaged
        # hunks are never part of the commit or the checkout operation.
        command(
            self.root,
            "restore",
            "--source=" + revision,
            "--staged",
            "--worktree",
            "--",
            *sorted(names),
        )
        command(
            self.root,
            "update-ref",
            "-m",
            "McLoop: " + _sanitize_commit_msg(message),
            self.branch,
            revision,
            self.base,
        )
        self.base = revision
        self.included.difference_update(names)
        self.session.publish(committed=revision)
        display.report("local_commit", revision=revision[:12])
        return revision

    def guard_paths(self, names):
        current = dirty(self.root)
        for name in names:
            if any(
                (self.root / parent).is_symlink() or (self.root / parent).is_file()
                for parent in Path(name).parents
                if str(parent) != "."
            ):
                raise RuntimeError("Path conflicts with an existing project entry: " + name)
            if name in self.included:
                if (
                    current.get(name) != self.original.get(name)
                    or (self.root / name).read_bytes() != self.inputs[name]
                ):
                    raise RuntimeError("Selected file changed during verification: " + name)
                continue
            if (
                name in current
                or name in self.original
                or (
                    not git(self.root, "ls-tree", self.base, "--", name)
                    and os.path.lexists(self.root / name)
                )
            ):
                raise RuntimeError("Existing edits overlap this task. Preserved " + name)

    def deliver(self):
        run = self.session.run
        if run["push"] and run.get("committed") and run.get("pushed") != run["committed"]:
            try:
                publish(self.session, self.root, run["committed"])
            except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
                raise RuntimeError("Final push failed. Local commit preserved.") from exc
