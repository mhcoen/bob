"""Desktop task checkout and delivery. No editor runs in the user's index."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
from pathlib import Path
from uuid import uuid4

from mcloop import display, review_guard
from mcloop.delivery import deliver_files, resume_handoff, stage_files
from mcloop.desktop import destination, environment, fingerprint, fix_options, git, load, store


def command(root, *args, data=None, index=None):
    env = environment()
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    result = subprocess.run(
        ["/usr/bin/git", "--literal-pathspecs", *args],
        cwd=root,
        input=data if data is not None else b"",
        capture_output=True,
        env=env,
        timeout=90,
    )
    if result.returncode:
        raise RuntimeError(f"Git {args[0]} failed. Inspect the checkout before continuing.")
    return result.stdout


def dirty(root):
    lines = command(root, "status", "--porcelain=v1", "--no-renames", "-zuall")
    return {os.fsdecode(line[3:]): line[:2] for line in lines.split(b"\0") if line}


def publish(session, root, revision):
    """Persist intent first. A retry always observes the exact remote ref first."""
    target = session.run["target"]
    session.publish(install=None, delivery=dict(revision=revision, target=target))
    try:
        current = destination(root)
        if (current != target and current != dict(target, tip=revision)) or (
            git(root, "rev-parse", "HEAD") != revision
        ):
            raise display.PublicationPaused(
                "Branch or destination changed. Kept the local commit."
            )
        remote, ref = target["remote"], target["ref"]
        observed = command(root, "ls-remote", "--refs", remote, ref).split()
        if len(observed) != 2 or observed[1].decode() != ref:
            raise display.PublicationPaused(
                "Cannot confirm the remote branch. Kept the local commit."
            )
        tip = observed[0].decode()
        if tip != revision:
            if tip != target["tip"] or git(root, "merge-base", tip, revision) != tip:
                raise display.PublicationPaused(
                    "Remote history changed. Reconcile before pushing."
                )
            if destination(root) != target or git(root, "rev-parse", "HEAD") != revision:
                raise display.PublicationPaused("Destination changed while checking the remote.")
            try:
                if session.run.get("held"):
                    raise ValueError("This revision requires renewed verification.")
                review_guard.check(root, session.run, settled=True)
            except (ValueError, OSError) as exc:
                session.publish(
                    held=True,
                    heldTarget=target,
                    heldRevision=revision,
                    heldClient=session.run.get("client"),
                )
                raise display.PublicationPaused(
                    f"Kept {revision[:12]} locally. {exc} Reverify before publication."
                ) from exc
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
        session.publish(
            target=dict(target, tip=revision),
            pushed=revision,
            delivery=None,
            heldRevision=None,
            held=False,
        )
        display.report("push_returned", revision=revision[:12])
        try:
            review_guard.check(root, session.run, settled=True)
        except (ValueError, OSError) as exc:
            raise display.PublicationPaused(
                f"Published {revision[:12]}. Inputs changed. Stopped for follow-up review: {exc}"
            ) from exc
    except display.PublicationPaused:
        raise
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
        display.report("push_failed", revision=revision[:12])
        raise display.PublicationPaused(
            f"Saved {revision[:12]} locally. Push unconfirmed. Retry checks the remote first."
        ) from exc


def finish_delivery(root, folder, run):
    """Resume a recorded file handoff or finish just the remaining ref move."""
    from mcloop import completion
    from mcloop.git_ops import _read_task_baseline

    intent = run["install"]
    base, branch, revision = intent["base"], intent["branch"], intent["revision"]
    if (
        not branch.startswith("refs/heads/")
        or git(root, "symbolic-ref", "HEAD") != branch
        or git(root, "rev-list", "--parents", "-1", revision) != f"{revision} {base}"
    ):
        raise ValueError("The branch or verified commit changed. No files were restored.")
    records = completion.delivery_receipts(root, intent)
    paths = command(root, "diff", "--name-only", "--no-renames", "-z", base, revision, "--")
    names = sorted(os.fsdecode(p) for p in paths.split(b"\0") if p)
    if names != intent["paths"] or intent["plan"] not in ("PLAN.md", "BUGS.md"):
        raise ValueError("The recorded task paths changed.")
    plan_after = command(root, "show", revision + ":" + intent["plan"]).decode()
    head = git(root, "rev-parse", "HEAD")
    if head == base:
        review_guard.check(root, run, alternate=intent.get("reviewedPlan"))

        def unstaged_paths():
            return command(
                root,
                "diff",
                "--cached",
                "--name-only",
                "-z",
                "--no-renames",
                "--no-ext-diff",
                revision,
                "--",
                *names,
            )

        scratch = None
        if run.get("handoff"):
            scratch = resume_handoff(
                root, intent, run["handoff"], command, staged=not unstaged_paths()
            )
        # Only the staged task paths must match. A later save to the same
        # working file, or unrelated staging, must survive recovery untouched.
        if unstaged_paths():
            raise ValueError("Staged task files differ from the verified commit. Kept all edits.")
        if scratch:
            run["handoff"] = None
            store(folder / "state", run)
            shutil.rmtree(scratch, ignore_errors=True)
        if git(root, "symbolic-ref", "HEAD") != branch:
            raise ValueError("The branch changed during recovery.")
        review_guard.check(root, run, alternate=intent.get("reviewedPlan"))
        command(root, "update-ref", "-m", "McLoop: recover verified task", branch, revision, base)
    elif head != revision or run.get("handoff"):
        raise ValueError("The branch moved. Kept the verified commit and all edits.")
    review_guard.finish(root, run, intent)
    completion.finish_receipts(root, records, revision, plan_after)
    if _read_task_baseline(root) == base:
        (root / ".mcloop/task-baseline").unlink(missing_ok=True)
    manual = folder / "manual-task"
    if load(manual).get("base") == base:
        manual.unlink(missing_ok=True)
    run.update(
        install=None,
        handoff=None,
        committed=revision,
        state="paused",
        question=None,
        detail=f"Recovered {revision[:12]} locally. No task was repeated.",
        delivery=dict(revision=revision, target=run["target"]) if run["push"] else None,
    )
    store(folder / "state", run)


class Candidate:
    """Run against HEAD with a private index, object store and no push remote.

    Only McLoop's runtime channel is shared, including its owner lock and
    receipts. The checkout is a separation of changes, not a security sandbox.
    """

    def __init__(self, session, root):
        self.session, self.root = session, root
        self.path = session.folder / ("candidate-" + session.run["id"])
        self.manual = {}
        self.record = session.folder / "manual-task"
        self.pending = None
        self.execution_id = self.receipt_id = None
        self.ticked = {}
        self.repair = session.run.get("repair") or {}
        self.included = set(session.run["documents"]) | set(self.repair.get("files", {}))
        self.keep = False
        self.progress = []
        self.private_inputs = {}
        self.reviewed = session.run.get("review", {}).get("files", {}).get("PLAN.md")

    def check_review(self, settled=False):
        run = self.session.run
        review_guard.check(self.root, run, settled=settled)
        if self.reviewed:
            review_guard.matches(
                self.path,
                {**run["review"]["files"], **self.private_inputs, "PLAN.md": self.reviewed},
                candidate=True,
            )

    def transition(self, before, ids, action, reason):
        if not self.reviewed:
            return
        if hashlib.sha256(before.encode()).hexdigest() != self.reviewed:
            raise ValueError("Private plan differs from approved work.")
        after = (self.path / "PLAN.md").read_bytes()
        record = review_guard.decision(self.root, before, after.decode(), ids, action, reason)
        if action != "complete" or not self.receipt_id:
            self.progress.append(record)
        self.reviewed = hashlib.sha256(after).hexdigest()

    def copy_website(self):
        from mcloop.desktop import website_inputs

        expected = self.session.run.get("website")
        if not expected:
            return
        inputs = website_inputs(self.root)
        if {k: hashlib.sha256(v).hexdigest() for k, v in inputs.items()} != expected:
            raise ValueError("Website references changed after preview.")
        for directory in (self.path / "ref", self.path / "ref/website"):
            if directory.is_symlink():
                raise ValueError("Unsafe website reference directory.")
            directory.mkdir(exist_ok=True)
        with (self.path / ".git/info/exclude").open("a") as ignore:
            for name, data in inputs.items():
                dest = self.path / name
                if not os.path.lexists(dest):
                    with dest.open("xb") as stream:
                        stream.write(data)
                    print("/" + name, file=ignore)
        review_guard.matches(self.path, expected)

    def __enter__(self):
        from mcloop.git_ops import _ensure_git, _stage_safe

        root, path = self.root, self.path
        review_guard.check(root, self.session.run, settled=True)
        if (
            self.reviewed
            and (root / ".git").exists()
            and git(
                root, "ls-files", "--", ".duplo/software-design.json", ".duplo/design-plan.json"
            )
        ):
            raise ValueError("Remove private review receipts from Git tracking before delivery.")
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
        self.copy_website()
        runtime = path / ".mcloop"
        (root / ".mcloop").mkdir(exist_ok=True)
        if runtime.exists() or runtime.is_symlink():
            raise ValueError("Tracked McLoop state requires a separate clean project checkout.")
        runtime.symlink_to(root / ".mcloop", target_is_directory=True)
        for name in self.included:
            if name in self.repair.get("files", {}):
                if (root / name).resolve() != root / name or (
                    path / name
                ).resolve() != path / name:
                    raise ValueError("Saved repair path changed.")
                (path / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(root / name, path / name)
        self.inputs = {name: (path / name).read_bytes() for name in self.included}
        for name, digest in self.repair.get("files", {}).items():
            if hashlib.sha256(self.inputs[name]).hexdigest() != digest:
                raise ValueError("Saved repair files changed. Refresh the preview.")
        tick = self.session.run.get("review", {}).get("tickTask")
        if tick:
            # Live guards keep watching the ticked document. Only the private
            # checkout starts with the proven, still unchecked task.
            original = command(root, "show", self.base + ":PLAN.md")
            if (
                "PLAN.md" not in self.inputs
                or hashlib.sha256(original).hexdigest() != tick["digest"]
                or self.session.run["mode"] != "adopt"
            ):
                raise ValueError("The verified checklist baseline changed.")
            (path / "PLAN.md").write_bytes(original)
            self.reviewed = tick["digest"]
        self.input_modes = {name: (path / name).stat().st_mode for name in self.included}
        from mcloop.main import _ensure_bugs_file

        if self.session.run.get("mode") != "reverify":
            _ensure_bugs_file(path / "BUGS.md")
        # Ignore-only local context stays on the owner Mac, outside the task
        # tree. Its live digest is still checked at each boundary.
        if self.reviewed:
            self.private_inputs = {
                name: "absent"
                for name in self.session.run["review"]["files"]
                if (name == "local.md" or name.startswith("ref/"))
                and not os.path.lexists(path / name)
            }
        self.session.publish(candidate=str(path))
        self.check_review()
        return self

    def __exit__(self, kind, exc, tb):
        if kind in (None, display.PublicationPaused) and not self.keep:
            shutil.rmtree(self.path)
            self.session.publish(candidate="")
        else:
            self.session.publish(candidate=str(self.path))

    def reverify_held(self):
        """A fresh push approval must cover and verify the earlier held work."""
        from mcloop import checks, task_review
        from mcloop.acceptance import require_executed

        run = self.session.run
        held = run["heldRevision"]
        if (run.get("publishTip") or held) != self.base or git(
            self.path, "merge-base", held, self.base, optional=True
        ) != held:
            raise ValueError("Reconcile the branch with the held revision first.")
        base = git(self.path, "rev-parse", held + "^")
        self.check_review(settled=True)
        policy = task_review.load_policy(self.path)
        paths = git(self.path, "diff", "--name-only", "-z", base, "--").split("\0")
        tree = self.candidate_tree()
        if tree != git(self.path, "rev-parse", self.base + "^{tree}"):
            raise ValueError("Verification inputs differ from the approved tip. Reconcile first.")
        result = require_executed(
            checks.run_checks(self.path, changed_files=[p for p in paths if p])
        )
        if not result.passed or self.candidate_tree() != tree:
            raise ValueError("Held work failed verification or changed. Nothing published.")
        self.check_review(settled=True)
        review = task_review.review_task(
            self.path,
            policy,
            "Revalidate held work against current requirements: "
            + git(self.path, "log", "--format=%h %s", base + ".." + self.base),
            base,
            "manual",
            checks=result,
        )
        if not review.passed or self.candidate_tree() != tree:
            raise ValueError("Held work needs further review. " + review.output[:250])
        self.check_review(settled=True)
        self.session.publish(reverified=self.base)

    def remember_task(self, plan, task, baseline):
        # Kept outside the checkout. Never infer a task from an old baseline
        # file alone or accept a different task after a plan edit.
        store(
            self.record,
            dict(
                id=uuid4().hex,
                root=str(self.root),
                base=baseline,
                branch=self.branch,
                file=plan.name,
                line=task.line_number,
                label=task.text,
                taskID=task.task_id,
                client=self.session.run["client"],
                checklist=review_guard.checklist(plan),
                digest=hashlib.sha256(plan.read_bytes()).hexdigest(),
            ),
        )

    def preserve(self):
        """Expose failed work to Code only where it cannot replace an existing edit."""
        if not self.record.exists():
            return
        self.keep = True
        try:
            self.check_review()
            self.check_base()
            from mcloop.git_ops import _stage_safe

            command(self.path, "read-tree", "HEAD")
            _stage_safe(self.path, label="stopped work")
            names = set(
                git(self.path, "diff", "--cached", "--no-renames", "--name-only", "-z").split("\0")
            )
            names -= {"", "PLAN.md", "BUGS.md", *self.session.run["documents"]}
            if names:
                self.guard_paths(names)
                with deliver_files(self, git(self.path, "write-tree"), names, command):
                    pass
                self.session.publish(availableInCode=True)
        except (RuntimeError, ValueError, OSError, subprocess.TimeoutExpired):
            self.session.publish(availableInCode=False)

    def prepare_manual(self):
        chosen = set(self.session.run["selected"])
        matches = [opt for opt in fix_options(self.root) if opt["id"] in chosen]
        if not chosen or len(chosen) != len(matches):
            raise ValueError("Selected edits changed. Review them again.")
        for option in matches:
            name, kind, data = option["path"], option["kind"], option["data"]
            if name not in self.manual:
                self.manual[name] = dict(kind=kind, patch=data)
            else:
                self.manual[name]["patch"] += data[re.search(rb"(?m)^@@ ", data).start() :]
        for name, record in self.manual.items():
            if record["kind"] == "new":
                (self.path / name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(self.root / name, self.path / name)
            else:
                command(self.path, "apply", "--check", "-", data=record["patch"])
                command(self.path, "apply", "-", data=record["patch"])
                if record["kind"] == "edit":
                    command(self.root, "apply", "--cached", "--check", "-", data=record["patch"])
        self.included.update(self.manual)
        self.inputs.update({n: (self.root / n).read_bytes() for n in self.manual})

    def candidate_tree(self):
        from mcloop.git_ops import _stage_safe

        self.check_base()
        # Discard staging decisions from tools in the private checkout.
        command(self.path, "read-tree", "HEAD")
        _stage_safe(self.path, label="verified task")
        if (
            (self.path / "BUGS.md").is_file()
            and (self.path / "BUGS.md").read_bytes() == b"## Bugs\n\n"
            and git(self.path, "ls-files", "--", "BUGS.md")
            and not git(self.path, "ls-tree", "HEAD", "--", "BUGS.md")
        ):
            command(self.path, "restore", "--staged", "--", "BUGS.md")
        return git(self.path, "write-tree")

    def adopt(self):
        from mcloop import checks, completion, task_review
        from mcloop._planfile_compat import find_next, is_auto_task, is_user_task, parse
        from mcloop.acceptance import require_executed
        from mcloop.git_ops import _read_task_baseline

        run = self.session.run
        tick = run.get("review", {}).get("tickTask")
        record = tick or load(self.record)
        baseline = _read_task_baseline(self.root)
        if tick:
            stopped = load(self.record)
            if stopped and any(
                stopped.get(k) != tick[k]
                for k in ("root", "branch", "base", "file", "taskID", "digest")
            ):
                raise ValueError("Resolve the other stopped task first.")
            if not os.path.lexists(self.root / ".mcloop/task-baseline"):
                baseline = self.base
        if (
            record.get("id") != run["task"]
            or record["branch"] != self.branch
            or record["base"] != self.base
            or baseline != self.base
        ):
            raise ValueError("The stopped task baseline changed. Review before continuing.")
        from mcloop.main import _enforce_canonical_inputs

        _enforce_canonical_inputs(self.path / "PLAN.md", self.path / "BUGS.md")
        plan = self.path / record["file"]
        task = find_next(parse(plan))
        if (
            not task
            or task.line_number != record["line"]
            or task.text != record["label"]
            or task.task_id != record["taskID"]
            or is_auto_task(task)
            or is_user_task(task)
            or (
                hashlib.sha256(plan.read_bytes()).hexdigest() != record["digest"]
                and not (self.reviewed and record.get("checklist") == review_guard.checklist(plan))
            )
        ):
            raise ValueError("The checklist changed since this task stopped.")
        self.prepare_manual()
        policy = task_review.load_policy(self.path)
        tree = self.candidate_tree()
        acceptance = checks.acceptance_kind(task)
        if acceptance and acceptance.kind == "command-exit":
            result = checks.run_command_acceptance(self.path, acceptance.command)
        else:
            result = checks.run_checks(self.path, changed_files=sorted(self.manual))
        result = require_executed(result)
        if not result.passed:
            return "failed", f"Checks failed: {result.command}\n{result.output[-900:]}"
        if tree != self.candidate_tree():
            raise ValueError("Checks modified the selected candidate. Review it again.")
        review = task_review.review_task(
            self.path, policy, task.text, self.base, "manual", checks=result
        )
        if not review.passed:
            return "failed", review.output + " " + review.receipt
        if tree != self.candidate_tree() or self.selected_changed():
            raise ValueError("Changes during review invalidated verification.")
        self.guard_paths(self.included)
        receipt = completion.Completion.begin(
            self.path,
            plan,
            [task],
            command=result.command,
            output=result.output,
            baseline=self.base,
        )
        revision = self.complete(
            "Manual fix: " + ((task.task_id + " ") if task.task_id else "") + task.text,
            [task],
            plan,
        )
        receipt.advance(
            "commit_returned",
            commit_hash=revision,
            verified_tree=tree,
            review=review.receipt,
            origin="manual",
            paths=sorted(self.manual),
        )
        receipt.advance("plan_updated", plan_after=plan.read_text())
        receipt.advance("settled", ledger="manual adoption")
        # Keep the original interruption as evidence, but a completed task
        # must never prompt for a retry at the next launch.
        marker = self.root / ".mcloop/interrupted.json"
        if marker.is_file() and not marker.is_symlink():
            interrupted = load(marker)
            if interrupted.get("task_text") == task.text and interrupted.get("task_id", "") == (
                task.task_id or ""
            ):
                store(self.session.folder / ("interrupted-" + receipt.path.stem), interrupted)
                if load(marker) == interrupted:
                    marker.unlink()
        self.session.publish(receipt=receipt.path.stem)
        self.deliver()
        self.session.publish(snapshot=fingerprint(self.root, "")["token"])
        return "adopted", f"Manual fix verified and committed as {revision[:12]}. Task complete."

    def selected_changed(self):
        return bool(self.manual) and not set(self.session.run["selected"]) <= {
            opt["id"] for opt in fix_options(self.root)
        }

    def check_base(self):
        if (
            git(self.path, "rev-parse", "HEAD") != self.base
            or git(self.root, "rev-parse", "HEAD") != self.base
            or git(self.root, "symbolic-ref", "HEAD") != self.branch
        ):
            raise RuntimeError("The branch changed during the task. Review the candidate.")

    def manual_patch(self, revision, names):
        if not self.manual:
            return None
        # A manual selection can be one hunk alongside other staged hunks.
        # Apply it and the checklist in one index transaction. Leave selected
        # already-staged files and all manual working files alone.
        whole = {n for n in names if n not in self.manual or self.manual[n]["kind"] == "new"}
        patch = command(
            self.root,
            "diff",
            "--binary",
            "--no-renames",
            "--no-ext-diff",
            "--no-textconv",
            "--no-color",
            "--src-prefix=a/",
            "--dst-prefix=b/",
            self.base,
            revision,
            "--",
            *sorted(whole),
        )
        patch += b"".join(r["patch"] for r in self.manual.values() if r["kind"] == "edit")
        return patch

    def complete(self, message, tasks, plan, *, reason="verified task", verified_tree=None):
        from mcloop._planfile_compat import check_off
        from mcloop.git_ops import _sanitize_commit_msg

        self.check_review()
        self.check_base()
        before = plan.read_bytes().decode() if self.reviewed and plan.name == "PLAN.md" else None
        for task in tasks:
            check_off(plan, task)
            self.ticked[id(task)] = task
        if before is not None:
            self.transition(before, [task.task_id for task in tasks], "complete", reason)
        staged = self.candidate_tree()
        if verified_tree and staged != verified_tree:
            raise RuntimeError("Audit files changed after verification.")
        names = set(
            git(self.path, "diff", "--cached", "--no-renames", "--name-only", "-z").split("\0")
        ) - {""}
        if not names:
            raise RuntimeError("No verified changes to commit.")
        self.guard_paths(names)
        if self.manual and names != self.included | {plan.name}:
            raise ValueError("Verification changed files outside the selected fix.")
        command(self.path, "commit", "-q", "-m", _sanitize_commit_msg(message))
        revision = git(self.path, "rev-parse", "HEAD")
        if verified_tree and git(self.path, "rev-parse", "HEAD^{tree}") != verified_tree:
            raise RuntimeError("Audit commit differs from verified files.")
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
        if self.selected_changed():
            raise RuntimeError("Selected changes moved before commit.")
        # The commit is already in the project's object store. Persist its
        # identity outside the checkout before the first index or file write.
        intent = dict(
            base=self.base,
            branch=self.branch,
            revision=revision,
            paths=sorted(names),
            plan=plan.name,
            receipt=self.receipt_id,
            execution=self.execution_id,
        )
        self.check_review()
        if self.reviewed:
            if (
                hashlib.sha256(command(self.path, "show", revision + ":PLAN.md")).hexdigest()
                != self.reviewed
            ):
                raise ValueError("Committed plan differs from the verified task.")
            intent.update(reviewedPlan=self.reviewed, progress=self.progress)
        self.receipt_id = None
        try:
            patch = self.manual_patch(revision, names)
            with deliver_files(
                self, revision, names - self.manual.keys(), command, intent=intent, patch=patch
            ):
                review_guard.check(self.root, self.session.run, alternate=self.reviewed)
                stage_files(self.root, self.base, revision, patch, command)
        except (RuntimeError, ValueError):
            self.keep = True
            self.session.publish(install=None, handoff=None)
            raise
        review_guard.check(self.root, self.session.run, alternate=self.reviewed)
        command(
            self.root,
            "update-ref",
            "-m",
            "McLoop: " + _sanitize_commit_msg(message),
            self.branch,
            revision,
            self.base,
        )
        review_guard.finish(self.root, self.session.run, intent)
        self.progress = []
        self.record.unlink(missing_ok=True)
        (self.root / ".mcloop/task-baseline").unlink(missing_ok=True)
        self.base = revision
        # Delivered inputs are now part of the base. Keep unrelated launch
        # edits protected, and let guard_paths detect new edits to these files.
        for name in self.included & names:
            self.original.pop(name, None)
        self.included.difference_update(names)
        self.repair = {}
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
            publish(self.session, self.root, run["committed"])
        elif run.get("install"):
            self.session.publish(install=None)
