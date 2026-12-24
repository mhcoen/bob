"""Offline inspection. Never repair, migrate, execute or import the Duplo CLI."""

import hashlib
import json
import os
import re
import stat
from contextlib import ExitStack, contextmanager
from pathlib import Path

from bob_tools.planfile import complete_task, fail_task, parse_plan, render_plan, reset_task
from bob_tools.planfile.model import PlanSyntaxError, PlanValidationError, PlanInconsistencyError
from .plan_author_role import PLAN_AUTHOR_CRITERIA
from .review_policy import DESIGN_V1, compatible, digest, legacy_plan_digest, render_design

DESIGN_CHECKS = "requirements architecture alternatives data_lifecycle failures maintainability verification unresolved_decisions".split()
PLAN_CHECKS = (
    "requirements dependencies interfaces verification scope scaffolded_integration".split()
)
FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


@contextmanager
def directory(fd, parts):
    with ExitStack() as stack:
        for name in parts:
            if name in ("", ".", ".."):
                raise ValueError("Unsafe review input")
            fd = os.open(name, FLAGS | os.O_DIRECTORY, dir_fd=fd)
            stack.callback(os.close, fd)
        yield fd


def read(fd, name, limit=8 << 20):
    parts = name.split("/")
    if parts[-1] in ("", ".", ".."):
        raise ValueError("Invalid review input")
    try:
        with directory(fd, parts[:-1]) as parent:
            with os.fdopen(os.open(parts[-1], FLAGS, dir_fd=parent), "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError("Unsafe review file")
                data = stream.read(limit + 1)
                if len(data) > limit:
                    raise ValueError("Review file exceeds limit")
                return data
    except FileNotFoundError:
        return None


def sha(data):
    return "absent" if data is None else hashlib.sha256(data).hexdigest()


def criteria_for(fd):
    # Match the global/project role replacement and top-level criterion union.
    binding = None
    defaults = {}
    home = Path.home() / ".orchestra/config.json"
    for raw in (home.read_bytes() if home.is_file() else None, read(fd, ".orchestra/config.json")):
        if raw is None:
            continue
        config = json.loads(raw)
        defaults.update({c["id"]: c for c in config.get("criteria", [])})
        binding = config.get("role_bindings", {}).get("plan_author", binding)
    if binding is None:
        return list(PLAN_AUTHOR_CRITERIA)
    return [
        dict(id=c["id"], description=c["description"], required=c.get("required", True))
        for c in (binding.get("criteria") or defaults.values())
    ]


def accepted(verdict, required):
    checks = verdict["checks"]
    return (
        verdict["decision"] == "accept"
        and bool(verdict["feedback"].strip())
        and checks.keys() == required.keys()
        and all(type(v) is bool for v in checks.values())
        and all(checks[k] for k, mandatory in required.items() if mandatory)
    )


def advance(before, tasks, action="complete"):
    plan = parse_plan(before)
    for task in tasks:
        key = task["id"]
        if not key:
            raise ValueError("Missing task identity")
        if action == "complete":
            plan = complete_task(plan, key)[0]
        elif action == "fail":
            plan = fail_task(plan, key, "failed")[0]
        elif action == "retry":
            plan = reset_task(plan, key)[0]
        else:
            raise ValueError("Unknown plan transition")
    return render_plan(plan)


def same_transition(before, expected, actual):
    # Completion stamps are generated on each call to complete_task. Only
    # newly added stamps can differ. Existing lines stay byte-identical.
    stamps = re.compile(r"<!-- completed_at: [0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:]{8}Z -->")
    old = before.splitlines(keepends=True)
    left, right = expected.splitlines(keepends=True), actual.splitlines(keepends=True)
    if expected == actual:
        return True
    return len(old) == len(left) == len(right) and all(
        a == b
        or (
            not stamps.search(o)
            and stamps.sub("@", a) == stamps.sub("@", b)
            and bool(stamps.search(a))
            and bool(stamps.search(b))
        )
        for o, a, b in zip(old, left, right)
    )


def progress(fd, root, start, current, *, verified=None):
    edges = {}
    remaining = 64 << 20
    for path in (".mcloop/completions", ".mcloop/plan-progress"):
        try:
            with directory(fd, path.split("/")) as folder:
                for file in os.listdir(folder):
                    if not file.endswith(".json"):
                        continue
                    raw = read(folder, file, min(8 << 20, remaining))
                    remaining -= len(raw)
                    data = json.loads(raw)
                    if data.get("schema_version") != 1 or data.get("plan_path") != str(
                        Path(root) / "PLAN.md"
                    ):
                        continue
                    if data["id"] + ".json" != file or data["stage"] != "settled":
                        if data.get("stage") != "acknowledged":
                            return False, "Unresolved completion"
                        continue
                    obs = data["observations"]
                    if [x["stage"] for x in obs] != [
                        "verified",
                        "commit_returned",
                        "plan_updated",
                        "settled",
                    ]:
                        return False, "Incomplete progress record"
                    before = data["plan_before"]
                    after = obs[2]["plan_after"]
                    action = data.get("action", "complete")
                    if path.endswith("completions") and action != "complete":
                        return False, "Unexpected completion action"
                    if path.endswith("progress") and not data.get("reason"):
                        return False, "Missing decision"
                    if not data["tasks"] or (
                        action == "complete"
                        and not obs[1].get("commit_hash")
                        and not data.get("reason")
                    ):
                        return False, "Missing completion evidence"
                    edges.setdefault(before, []).append((data, after, action))
        except FileNotFoundError:
            continue
    last = ""
    for records in edges.values():
        records.sort(key=lambda row: row[0].get("created_at", ""))
    while edges.get(start):
        candidates = edges.get(start, [])
        record, after, action = candidates.pop(0)
        if candidates and action != "fail":
            return False, "Conflicting records after " + (last or "review")
        if not same_transition(start, advance(start, record["tasks"], action), after):
            return False, last
        start = after
        last = record["tasks"][-1]["id"]
    if verified is not None:
        verified.append(start)
    if start != current:
        import itertools

        for line, (expected, actual) in enumerate(
            itertools.zip_longest(start.splitlines(), current.splitlines(), fillvalue=""), 1
        ):
            if expected != actual:
                return False, (
                    ("Last verified " + last + ". ") if last else ""
                ) + f"PLAN.md line {line}: expected {expected[:130]!r}, found {actual[:130]!r}"
        return False, "PLAN.md line endings changed."
    return True, last


def inspect(fd, root):
    result = dict(version=1, state="none", label="No review recorded", actions=["review"])

    def show(state, label, detail="", actions=None):
        return dict(result, state=state, label=label, detail=detail[:600], actions=actions or [])

    def stale(name):
        return show("stale", "Review out of date", name + " changed", ["review"])

    try:
        raw = read(fd, ".duplo/software-design.json")
        receipt = read(fd, ".duplo/design-plan.json")
        if receipt is None and read(fd, ".duplo/reviewed-plan") is not None:
            return show(
                "unknown", "Review status unavailable", "Restore the missing plan receipt."
            )
        if raw is None and receipt is None:
            return result
        state = json.loads(raw)
        if type(state["schema_version"]) is not int or state["schema_version"] != 1:
            raise ValueError
        record = state["attempts"][-1]
        result.update(
            attempt=record["id"],
            lastAccepted=next(
                (r["id"] for r in reversed(state["attempts"]) if r.get("accepted") is True), None
            ),
        )
        if record["accepted"] is False:
            return show(
                "unfinished",
                "Design needs review",
                record.get("error") or "Unfinished attempt",
                ["review"],
            )
        if record["accepted"] is not True or not accepted(
            record["verdict"], dict.fromkeys(DESIGN_CHECKS, True)
        ):
            raise ValueError
        if not compatible(record, "design", DESIGN_V1):
            return stale("Design policy")
        inputs = record["inputs"]
        if (
            digest(inputs) != record["input_digest"]
            or digest(record["design"]) != record["design_digest"]
            or "SPEC.md" not in inputs["files"]
        ):
            raise ValueError
        for name, expected in inputs["files"].items():
            if sha(read(fd, name, 64 << 20)) != expected:
                return stale(name)
        product = read(fd, ".duplo/duplo.json")
        if product:
            features = json.loads(product).get("features")
            if (
                features
                and sorted(
                    [{k: f[k] for k in ("name", "description", "category")} for f in features],
                    key=lambda f: f["name"],
                )
                != inputs["requirements"]
            ):
                return stale("Requirements")
        if read(fd, "SOFTWARE_DESIGN.md") != render_design(record).encode():
            return stale("SOFTWARE_DESIGN.md")
        result.update(
            design=record["design_digest"],
            inputs=record["input_digest"],
            designPolicy=1,
            verdict=record["verdict"]["decision"],
            findings=record["review"][:4000],
        )
        if receipt is None:
            return show(
                "design",
                "Design reviewed · Plan unreviewed",
                record["verdict"]["feedback"],
                ["plan"],
            )
        plan = json.loads(receipt)
        if type(plan["schema_version"]) is not int or plan["schema_version"] != 1:
            raise ValueError
        if plan["design_digest"] != result["design"]:
            return stale("Design")
        criteria = criteria_for(fd)
        if not compatible(plan, "plan", legacy_plan_digest(criteria), criteria):
            return stale("Plan criteria or policy")
        required = dict.fromkeys(PLAN_CHECKS, True)
        required.update({c["id"]: c["required"] for c in criteria})
        if plan["accepted"] is False:
            return show(
                "unfinished",
                "Plan needs review",
                plan.get("review", {}).get("feedback", "Review interrupted"),
                ["plan"],
            )
        if (
            plan["accepted"] is not True
            or not accepted(plan["review"], required)
            or digest(plan["candidate"]) != plan["candidate_digest"]
        ):
            raise ValueError
        current = read(fd, "PLAN.md")
        if current is None:
            return stale("PLAN.md")
        result.update(baseline=plan["candidate_digest"], plan=sha(current), planPolicy=1)
        ok, last = progress(fd, root, plan["candidate"], current.decode())
        if not ok:
            return show(
                "gap",
                "Progress needs reconciliation",
                last or "Check PLAN.md against the reviewed version",
                ["reconcile"],
            )
        return show(
            "current", "Reviewed · Current", plan["review"]["feedback"], ["preview", "revise"]
        )
    except (
        OSError,
        LookupError,
        ValueError,
        TypeError,
        AttributeError,
        RecursionError,
        PlanSyntaxError,
        PlanValidationError,
        PlanInconsistencyError,
    ):
        return show(
            "unknown",
            "Review status unavailable",
            "Missing, damaged or unsupported review evidence. Preserve it for recovery.",
        )
