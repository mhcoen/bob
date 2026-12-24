"""Offline inspection. Never repair, migrate, execute or import the Duplo CLI."""

import hashlib
import json
import os
from collections import OrderedDict
from threading import Lock
import re
import stat
from contextlib import ExitStack, contextmanager
from pathlib import Path

from bob_tools.planfile import complete_task, fail_task, parse_plan, render_plan, reset_task
from bob_tools.planfile.model import PlanSyntaxError, PlanValidationError, PlanInconsistencyError
from .plan_author_role import PLAN_AUTHOR_CRITERIA
from .review_policy import design_compatible, digest, plan_procedure, render_design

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


_links: OrderedDict[tuple, tuple | None] = OrderedDict()
_cache_lock = Lock()


def _link(folder, file, path, plan):
    def identity():
        st = os.stat(file, dir_fd=folder, follow_symlinks=False)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise ValueError("Unsafe progress record")
        return (plan, path, file, st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)

    key = identity()
    with _cache_lock:
        if key in _links:
            _links.move_to_end(key)
            return _links[key]
    data = json.loads(read(folder, file))
    if identity() != key:
        raise ValueError("Progress changed during inspection")
    if data.get("schema_version") != 1 or data.get("plan_path") != plan:
        return _cache_link(key, None)
    if data.get("stage") == "acknowledged":
        return _cache_link(key, None)
    if data["id"] + ".json" != file or data["stage"] != "settled":
        raise ValueError("Unresolved completion")
    obs = data["observations"]
    if [x["stage"] for x in obs] != ["verified", "commit_returned", "plan_updated", "settled"]:
        raise ValueError("Incomplete progress record")
    before, after = data["plan_before"], obs[2]["plan_after"]
    action = data.get("action", "complete")
    if path.endswith("completions") and action != "complete":
        raise ValueError("Unexpected completion action")
    if path.endswith("progress") and not data.get("reason"):
        raise ValueError("Missing decision")
    if not data["tasks"] or (
        action == "complete" and not obs[1].get("commit_hash") and not data.get("reason")
    ):
        raise ValueError("Missing completion evidence")
    try:
        valid = same_transition(before, advance(before, data["tasks"], action), after)
    except (ValueError, LookupError, PlanSyntaxError, PlanValidationError, PlanInconsistencyError):
        valid = False
    link = (
        sha(before.encode()),
        data.get("created_at", ""),
        sha(after.encode()),
        action,
        data["tasks"][-1]["id"],
        valid,
        path,
        file,
    )
    return _cache_link(key, link)


def _cache_link(key, link):
    with _cache_lock:
        _links[key] = link
        if len(_links) > 16384:
            _links.popitem(last=False)
    return link


def progress(fd, root, start, current, *, verified=None):
    edges = {}
    for path in (".mcloop/completions", ".mcloop/plan-progress"):
        try:
            with directory(fd, path.split("/")) as folder:
                for file in os.listdir(folder):
                    if file.endswith(".json"):
                        try:
                            link = _link(folder, file, path, str(Path(root) / "PLAN.md"))
                        except (ValueError, FileNotFoundError) as exc:
                            return False, str(exc)
                        if link:
                            edges.setdefault(link[0], []).append(link)
        except FileNotFoundError:
            continue
    last = ""
    cursor = sha(start.encode())
    for records in edges.values():
        records.sort(key=lambda row: row[1], reverse=True)
    # A fail/retry cycle can revisit the same checklist multiple times.
    # Require a unique chronological path through every visited fork.
    forks = set()
    previous_time = ""
    while edges.get(cursor):
        candidates = edges[cursor]
        origin, created, cursor, action, task, valid, path, file = candidates.pop()
        if candidates:
            forks.add(origin)
            if action not in ("fail", "retry") or not created or created >= candidates[-1][1]:
                return False, "Conflicting records after " + (last or "review")
        if forks and (not created or created <= previous_time):
            return False, "Conflicting records after " + (last or "review")
        if not valid:
            return False, "Unverified transition after " + (last or "review")
        previous_time = created
        last = task
    if any(edges[node] for node in forks):
        return False, "Unresolved competing progress after " + (last or "review")
    if cursor == sha(current.encode()):
        start = current
    elif last:
        start = json.loads(read(fd, path + "/" + file))["observations"][2]["plan_after"]
        if sha(start.encode()) != cursor:
            return False, "Progress changed. Inspect again."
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


BINDING = r"^Software design: SOFTWARE_DESIGN\.md; sha256:[a-f0-9]{64}; decisions: [A-Za-z0-9_, -]+\.(?= |$|\r)"


def bound(plan):
    return bool(
        plan and re.search(r"(?im)^\s*Software design:\s*SOFTWARE_DESIGN\.md", plan.decode())
    )


def missing(result):
    return dict(
        result,
        state="unknown",
        label="Review evidence unavailable",
        detail="This plan cites a design but has no local receipt. Restore evidence or review here. Standalone execution requires explicit approval.",
        actions=["review", "plan"],
    )


def inspect(fd, root, *, verified=None):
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
        orphan = receipt is None and bound(read(fd, "PLAN.md"))
        if orphan:
            result.update(boundWithoutEvidence=True)
        if raw is None and receipt is None:
            return missing(result) if orphan else result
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
        if not design_compatible(record):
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
            designPolicy=record.get("policy", {}).get("version", 1),
            verdict=record["verdict"]["decision"],
            findings=record["review"][:4000],
        )
        if receipt is None:
            if orphan:
                lines = [
                    line.strip()
                    for line in read(fd, "PLAN.md").decode().splitlines()
                    if bound(line.encode())
                ]
                if not lines or not all(
                    re.match(BINDING, line) and ("sha256:" + result["design"] + ";") in line
                    for line in lines
                ):
                    return missing(result)
                return show(
                    "design",
                    "Design reviewed · Plan not formally reviewed",
                    "This plan cites the current local design. Review the plan here or explicitly choose a standalone run.",
                    ["plan"],
                )
            return show(
                "design",
                "Design reviewed · Plan unreviewed",
                record["verdict"]["feedback"],
                ["plan"],
            )
        plan = json.loads(receipt)
        from .review_policy import plan_binding, REVIEW_INPUTS, REVIEW_ROUTE

        if not plan_binding(plan, record, state["attempts"]):
            return dict(
                show(
                    "stale",
                    REVIEW_INPUTS,
                    "Design or its reviewed inputs changed. " + REVIEW_ROUTE,
                    ["review"],
                ),
                planInputsChanged=True,
            )
        criteria = criteria_for(fd)
        procedure = plan_procedure(plan, criteria)
        if not procedure:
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
        result.update(
            baseline=plan["candidate_digest"],
            plan=sha(current),
            planPolicy=plan.get("policy", {}).get("version", 1),
            procedure=procedure,
        )
        ok, last = progress(fd, root, plan["candidate"], current.decode(), verified=verified)
        if not ok:
            return show(
                "gap",
                "Progress needs reconciliation",
                (last or "Check PLAN.md against the reviewed version")
                + ". For one manually checked task, try Verify my fix. Otherwise inspect the work and restore the verified status. Unproven ticks cannot be approved by revision.",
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
