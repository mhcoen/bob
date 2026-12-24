"""Bind desktop actions to the approved project, including across push retries."""

import json
import os
from pathlib import Path

from . import worker_identity


def snapshot(root):
    from duplo.review_status import bound, inspect, read, sha

    fd = os.open(root, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        raw = read(fd, ".duplo/design-plan.json")
        if raw is None and read(fd, ".duplo/reviewed-plan") is None:
            plan = read(fd, "PLAN.md")
            if bound(plan):
                return dict(
                    blocked="This plan cites a design without a local plan receipt. "
                    "Restore review evidence or review on this Mac.",
                    standaloneAvailable=True,
                    plan=sha(plan),
                )
            return {}
        design = read(fd, ".duplo/software-design.json")
        status = inspect(fd, root)
        if status["state"] != "current":
            return {"blocked": status["label"] + ". " + status.get("detail", "")}
        files = dict(json.loads(design)["attempts"][-1]["inputs"]["files"])
        for name in (
            "SOFTWARE_DESIGN.md",
            ".duplo/duplo.json",
            ".orchestra/config.json",
            ".mcloop/config.json",
            "mcloop.json",
        ):
            files[name] = sha(read(fd, name))
        files.update(
            {
                "PLAN.md": status["plan"],
                ".duplo/design-plan.json": sha(raw),
                ".duplo/software-design.json": sha(design),
            }
        )
        return dict(
            files=files,
            baseline=status["baseline"],
            design=status["design"],
            home={
                name: sha(path.read_bytes() if path.exists() else None)
                for name in (".orchestra/config.json", ".mcloop/config.json")
                for path in [Path.home() / name]
            },
        )
    finally:
        os.close(fd)


def matches(root, files, *, candidate=False, alternate=None):
    from duplo.review_status import read, sha

    fd = os.open(root, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        for name, expected in files.items():
            if candidate and (
                name.startswith((".duplo/", ".mcloop/"))
                or name in (".orchestra/config.json", "mcloop.json")
            ):
                continue
            actual = sha(read(fd, name, 64 << 20))
            if actual != expected and not (name == "PLAN.md" and actual == alternate):
                raise ValueError(name + " changed. Review the inputs before continuing.")
    finally:
        os.close(fd)


def check(root, run, *, settled=False, alternate=None):
    if run.get("build"):
        worker_identity.verify(run["build"], "run")
    review = run.get("review")
    if not review:
        return
    if review.get("blocked"):
        raise ValueError(review["blocked"])
    matches(root, review["files"], alternate=alternate)
    matches(Path.home(), review["home"])
    if settled and snapshot(root) != review:
        raise ValueError("Review evidence changed. Reconcile the plan before continuing.")


def decision(root, before, after, ids, action, reason):
    from datetime import datetime, timezone
    from uuid import uuid4

    from duplo.review_status import advance, same_transition

    tasks = [dict(id=k) for k in ids]
    if (
        not reason
        or not tasks
        or not same_transition(before, advance(before, tasks, action), after)
    ):
        raise ValueError("Unexpected PLAN.md change. Preserve the candidate for review.")
    return dict(
        id=uuid4().hex,
        stage="settled",
        schema_version=1,
        plan_path=str(root / "PLAN.md"),
        created_at=datetime.now(timezone.utc).isoformat(),
        plan_before=before,
        tasks=tasks,
        action=action,
        reason=reason,
        observations=[
            dict(stage="verified"),
            dict(stage="commit_returned"),
            dict(stage="plan_updated", plan_after=after),
            dict(stage="settled"),
        ],
    )


def finish(root, run, intent):
    from bob_tools.json_state import atomic_write_json

    if not intent.get("reviewedPlan"):
        return
    for record in intent["progress"]:
        directory = root / ".mcloop/plan-progress"
        directory.mkdir(mode=0o700, exist_ok=True)
        if directory.is_symlink():
            raise ValueError("Unsafe progress directory.")
        record["observations"][1]["commit_hash"] = intent["revision"]
        atomic_write_json(directory / (record["id"] + ".json"), record)
    run["review"]["files"]["PLAN.md"] = intent["reviewedPlan"]


def checklist(plan):
    """Only an exact generated binding may change without changing task identity."""
    import re

    from duplo.review_status import BINDING, sha

    return sha(re.sub(BINDING, "", plan.read_bytes().decode(), flags=re.MULTILINE).encode())
