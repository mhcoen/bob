"""Explicit desktop review stages. The model works on a private input snapshot."""

from __future__ import annotations

import contextlib
import difflib
import json
import os
import re
import sys
import tempfile
import time
from dataclasses import asdict, replace
from functools import partial
from pathlib import Path
from uuid import uuid4

from bob_tools.json_state import atomic_write_json
from bob_tools.models import independent
from bob_tools.planfile import PlanValidationError, parse_plan, render_plan, save, validate_plan
from bob_tools.planfile.milestones import validate_milestones
from mcloop import completion, worker_identity
from mcloop.plan_revision import validate_revision
from orchestra import billing

from duplo.conversation import FIRST_USE, FIRST_USE_CHECKS

from . import bounded_review, design_plan, software_design
from .design_command import prepare_inputs
from .file_ops import project_owner
from .review_policy import digest, plan_policy
from .review_status import PLAN_CHECKS, read, sha
from .revision_calls import DIRECT, direct_review
from .revision_edits import EDIT_INSTRUCTIONS, apply_edits, plan_hash
from .spec_reader import read_spec

DESIGN = "SOFTWARE_DESIGN.md"
PLAN = "PLAN.md"
STATE = ".duplo/software-design.json"
RECEIPT = ".duplo/design-plan.json"
MARKER = ".duplo/reviewed-plan"


def files_for(kind):
    return (DESIGN, STATE) if kind == "design" else (PLAN, RECEIPT)


EXISTING_REVIEW = (
    (
        "Review the complete proposed plan against the design, original and objective. "
        "Reject missing requirements, changed past work, unsafe dependencies or inadequate "
        "checks. Return only JSON with decision accept or reject, checks mapping every "
        "listed check to a boolean, and feedback explaining gaps and affected task IDs."
    )
    + " "
    + FIRST_USE
    + " "
    + FIRST_USE_CHECKS
)


def preflight(inputs, previous, original, kind, limits, correction, objective, criteria):
    """Estimate a full correction cycle before reserving any model calls."""
    from .site_contract import validate_excerpt

    def size(value):
        return len(json.dumps(value, ensure_ascii=False).encode())

    selected = inputs.get("desktop_snapshots", [])
    labels = set()
    for item in selected:
        if "site" in item:
            validate_excerpt(item)
            if item["name"] in labels:
                raise ValueError("Duplicate website passage.")
            labels.add(item["name"])
    if (
        len(json.dumps(selected).encode()) > 120000
        or sum(len(x["text"].encode()) for x in selected) > 120000
    ):
        raise ValueError("Select fewer reference snapshots.")
    from .revision_calls import correction_prompt

    uses = []

    def stage(name, instructions, context, reserve=0):
        prompt = instructions + "\n\n" + json.dumps(context, ensure_ascii=False)
        if correction and not uses:
            prompt, _ = correction_prompt(prompt, correction, 32768)
        uses.append((name, len((prompt + "\n").encode()) + reserve))

    if kind == "design":
        prior = next(
            (row for row in reversed(previous) if row.get("proposal") or row.get("design")), None
        )
        schema = software_design._schema("software_design.json")
        verdict = software_design._schema("software_design_verdict.json")
        if not prior:
            stage(
                "author", bounded_review.author_instructions(), dict(inputs=inputs, schema=schema)
            )
        previous_evidence = prior or {}
        candidate = previous_evidence.get("proposal") or previous_evidence.get("design", {})
        if isinstance(candidate, str):
            candidate = bounded_review.parse_object(candidate)
        ledger = previous_evidence.get("findings", [])
        # Charge existing material at its encoded size. Reserve the differences
        # for the candidate, new findings and one round of patch growth.
        growth = max(0, 50000 - size(candidate))
        findings = max(12000, size(ledger))
        context = dict(inputs=inputs, candidate=candidate, earlier_dispositions=ledger)
        review = dict(context)
        if prior and not ledger and not prior.get("accepted"):
            review.update(
                previous_objections=dict(
                    review=prior.get("review", ""), verdict=prior.get("verdict", {})
                )
            )
        judge = dict(context, findings=[], verdict_schema=verdict)
        stage("review", bounded_review.REVIEW, review, growth)
        stage("judge", bounded_review.JUDGE, judge, growth + findings)
        stage(
            "patch",
            bounded_review.PATCH_INSTRUCTIONS,
            dict(
                inputs=inputs,
                candidate=candidate,
                base_digest="0" * 64,
                findings=ledger,
                schema=schema,
            ),
            growth + 12000,
        )
        stage(
            "second review", bounded_review.REVIEW, dict(context, patch={}), growth + 12000 + 30000
        )
        stage("second judge", bounded_review.JUDGE, judge, growth + 2 * findings + 30000)
        software_design.check_state_size(
            dict(
                schema_version=1,
                attempts=[
                    *previous,
                    dict(
                        inputs=inputs,
                        design=candidate,
                        proposal=json.dumps(candidate),
                        findings=ledger,
                    ),
                ],
            ),
            65536 + 6 * limits.max_output_bytes,
        )
    elif original:
        before, mapping = normalize_existing(original)
        context = dict(
            original_plan=render_plan(before),
            base_sha256=plan_hash(before),
            specification=inputs,
            design=previous[-1]["design"],
            objective=objective,
            criteria=criteria,
        )
        if kind == "revise":
            stage("plan author", EDIT_INSTRUCTIONS, context)
        checks = dict.fromkeys(PLAN_CHECKS, True)
        checks.update({c["id"]: c.get("required", True) for c in criteria})
        context.update(
            normalization=mapping,
            unmatched_requirements=unmatched(before, previous[-1]),
            checks=checks,
            candidate=render_plan(before),
        )
        stage("plan review", EXISTING_REVIEW, context, 50000 if kind == "revise" else 12000)
    else:
        context = dict(inputs=inputs, design=previous[-1]["design"], criteria=criteria)
        stage("plan author", design_plan.AUTHOR_INSTRUCTIONS, context)
        checks = dict(design_plan.GENERATION_CHECKS)
        checks.update({c["id"]: c.get("required", True) for c in criteria})
        stage(
            "plan review",
            design_plan.REVIEW_INSTRUCTIONS,
            dict(context, checks=checks, plan=""),
            62000,
        )
    if len(uses) > limits.max_calls:
        raise ValueError("Review call limit is too small for a complete review cycle.")
    total = sum(n for _, n in uses)
    remaining, stage = min(
        [(limits.max_prompt_bytes - n, name) for name, n in uses]
        + [((limits.max_total_prompt_bytes - total) // len(uses), "total prompt budget")]
    )
    if remaining < 0:
        raise ValueError(
            f"Estimated {stage} exceeds the review allowance. Reduce inputs by at least {-remaining} bytes."
        )
    return dict(bytes=total, stages=uses, remaining=remaining, limiting=stage)


def capture(root, stage, kind, objective="", selected=None, correction=None, provider=None):
    """Run spec parsing only against copied inputs. Preview never deploys a workflow."""
    if (
        kind not in ("design", "plan", "revise")
        or not isinstance(objective, str)
        or len(objective) > 4000
    ):
        raise ValueError("Choose design, plan or revision and a short objective.")
    from .review_status import inspect, progress

    if kind in ("plan", "revise"):
        fd = os.open(root, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
        try:
            status = inspect(fd, root)
            receipt = read(fd, RECEIPT)
            if status["state"] == "unknown" and not status.get("boundWithoutEvidence"):
                raise ValueError(status["detail"])
            if receipt is not None:
                previous_plan = json.loads(receipt)
                if previous_plan.get("accepted") is True:
                    baseline = previous_plan["candidate"]
                    if (
                        type(previous_plan.get("schema_version")) is not int
                        or previous_plan["schema_version"] not in (1, 2)
                        or digest(baseline) != previous_plan["candidate_digest"]
                    ):
                        raise ValueError("Restore the accepted plan receipt before review.")
                    # Only a historical progress baseline. Even a stale plan
                    # must retain verified completions during fresh review.
                    approved = []
                    current = (read(fd, PLAN) or b"").decode()
                    if not progress(fd, root, baseline, current, verified=approved)[0]:
                        if kind != "revise" or not approved:
                            raise ValueError(
                                "Reconcile progress first. Use revision for changed pending work."
                            )
                        validate_revision(parse_plan(approved[0]), parse_plan(current))
        finally:
            os.close(fd)

    stage.mkdir(exist_ok=True, mode=0o700)
    files = {}
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:

        def copy(name, write=True):
            data = read(fd, name)
            files[name] = sha(data)
            if data is not None and write:
                path = stage / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
            return data

        for name in (
            "SPEC.md",
            "local.md",
            ".duplo/duplo.json",
            ".duplo/review-limits.json",
            ".orchestra/config.json",
            STATE,
        ):
            copy(name)
        prior = copy(DESIGN, kind != "design")
        original = copy(PLAN, False)
        copy(RECEIPT, False)
        spec = read_spec(target_dir=stage)
        if not spec:
            raise ValueError("Apply SPEC.md before requesting review.")
        if spec.architecture.strip() and not spec.platform_entries:
            raise ValueError(
                "Give Architecture a structured stack (for example, '- platform: macos' followed by '  language: swift') so preview needs no model."
            )
        for ref in spec.references:
            if ref.proposed or set(ref.roles) & {"ignore", "counter-example"}:
                continue
            if not ref.path.startswith("ref/") or copy(ref.path) is None:
                raise ValueError("Missing review reference: " + ref.path)
    finally:
        os.close(fd)
    spec, inputs = prepare_inputs(stage, reuse_supplements=kind != "design")
    previous = software_design._read_state(stage)["attempts"]
    if kind == "design":
        if (
            previous
            and previous[-1].get("accepted")
            and prior == software_design.render_design(previous[-1]).encode()
        ):
            (stage / DESIGN).write_bytes(prior)
        if prior and not (stage / DESIGN).exists():
            inputs["reference_text"]["Existing design for consideration"] = prior.decode()
        if selected:
            inputs["desktop_snapshots"] = selected
    else:
        if not previous or not previous[-1]["accepted"] or not prior:
            raise ValueError("Apply the reviewed design first.")
        if software_design.render_design(previous[-1]).encode() != prior:
            raise ValueError("The design changed. Revisit design review.")
        software_design.require_design(stage, inputs)
    if kind == "revise" and (not original or not objective.strip()):
        raise ValueError("Describe the revision to the existing plan.")
    if kind == "design":
        config, _ = software_design._configuration(stage)
        roles = config.roles
    else:
        author, reviewer, criteria = design_plan._actors(stage)
        roles = dict(author=author, reviewer=reviewer)
    independent(roles["author"], roles["reviewer"], roles.get("judge_role"))
    limits = bounded_review.ReviewLimits(
        **json.loads(
            (stage / ".duplo/review-limits.json").read_text()
            if (stage / ".duplo/review-limits.json").exists()
            else "{}"
        )
    )
    limits.validate()
    names = {k: v.model for k, v in roles.items()}
    if provider is not None:
        if provider not in DIRECT:
            raise ValueError("Choose a supported reviewer.")
        names["reviewer"] = DIRECT[provider][2]
    if kind == "design":
        # Preserve the supplied snapshots only inside the approved evidence.
        # They do not imply access to the user's other conversation materials.
        if selected and sum(len(x["text"].encode()) for x in selected) > 120000:
            raise ValueError("Select fewer reference snapshots.")
    summary = dict(
        kind=kind,
        correction=digest(correction) if correction else None,
        files=files,
        roles=names,
        provider=provider,
        limits=asdict(limits),
        objective=objective,
        inputs=digest(inputs),
        root=str(root),
        folder=[root.stat().st_dev, root.stat().st_ino],
        snapshots=[x["name"] for x in inputs.get("desktop_snapshots", [])],
    )
    if kind == "design":
        last = next((a for a in reversed(previous) if a.get("accepted")), {})
        removed = [
            v["name"]
            for v in last.get("inputs", {}).get("desktop_snapshots", [])
            if v not in (selected or [])
        ]
        if removed:
            summary["omitted"] = removed
    if kind != "design":
        summary["criteria"] = criteria
        if original:
            before, rows = normalize_existing(original)
            summary["mapping"] = dict(tasks=rows, unmatched=unmatched(before, previous[-1]))
    summary["estimate"] = preflight(
        inputs, previous, original, kind, limits, correction, objective, summary.get("criteria")
    )
    summary["globalConfig"] = sha(
        (Path.home() / ".orchestra/config.json").read_bytes()
        if (Path.home() / ".orchestra/config.json").is_file()
        else None
    )
    summary["token"] = digest(summary)
    return summary, spec, inputs, original


def normalize_existing(original):
    from bob_tools.planfile.milestones import phase_tasks
    from bob_tools.planfile.preflight import _normalize_to_constructed

    source = before = parse_plan(original.decode())
    try:
        validate_plan(before, constructed=True, require_acceptance=False)
    except PlanValidationError:
        before = _normalize_to_constructed(before)

    def tasks(plan):
        return [t for phase in plan.phases for t in phase_tasks(phase)]

    mapping = []
    for old, new in zip(tasks(source), tasks(before), strict=True):
        if (
            old.status != new.status
            or old.text != new.text
            or (old.task_id and old.task_id != new.task_id)
        ):
            raise ValueError("Normalize task identities manually before review.")
        mapping.append(
            dict(
                line=old.line_number,
                original=old.task_id,
                normalized=new.task_id,
                status=new.status.name,
            )
        )
    return before, mapping


def unmatched(candidate, record):
    from bob_tools.planfile.milestones import phase_tasks

    linked = {
        v.strip('"')
        for task in [t for phase in candidate.phases for t in phase_tasks(phase)]
        for k, v in task.annotations
        if k == "feat"
    }
    return [
        row["requirement"]
        for row in record["design"]["coverage"]
        if row["requirement"] not in linked
    ]


def existing_plan(stage, original, session, record, summary, spec):
    """Review an existing plan as a whole, retaining task ownership and statuses."""
    before, mapping = normalize_existing(original)
    author, reviewer, criteria = design_plan._actors(stage)
    context = dict(
        original_plan=render_plan(before),
        base_sha256=plan_hash(before),
        specification=record["inputs"],
        design=record["design"],
        objective=summary["objective"],
        criteria=criteria,
    )
    candidate = before
    if summary["kind"] == "revise":
        edits = bounded_review.parse_object(
            session.call("revision-author", author, EDIT_INSTRUCTIONS, context)
        )
        candidate = apply_edits(before, edits)
    # Replace only generated bindings, preserving the rest of each phase.
    pattern = r"^Software design: SOFTWARE_DESIGN\.md; sha256:[a-f0-9]{64}; decisions: [A-Za-z0-9_, -]+\.\s*"
    candidate = replace(
        candidate,
        phases=tuple(replace(p, prose=re.sub(pattern, "", p.prose)) for p in candidate.phases),
    )
    candidate = software_design.bind_phase_plan(candidate, record, [])
    validate_revision(before, candidate)
    validate_milestones(candidate, required=True)
    required = dict.fromkeys(PLAN_CHECKS, True)
    required.update({c["id"]: c.get("required", True) for c in criteria})
    text = render_plan(candidate)
    validate_plan(candidate, constructed=True, require_acceptance=False)
    if not design_plan.check_plan_sanity(text, spec=spec).ok:
        raise ValueError("Plan sanity checks failed. Inspect the phase order and requirements.")
    missing = unmatched(candidate, record)
    procedure = "revision" if summary["kind"] == "revise" else "adoption"
    rules = plan_policy(procedure, criteria, session=session)
    context.update(unmatched_requirements=missing, normalization=mapping)
    verdict = bounded_review.parse_object(
        session.call(
            "plan-review",
            reviewer,
            EXISTING_REVIEW,
            dict(**context, candidate=text, checks=required),
        )
    )
    design_plan._validate_review(verdict, required)
    save(stage / PLAN, candidate)
    atomic_write_json(
        stage / RECEIPT,
        dict(
            schema_version=2,
            design_input_digest=record["input_digest"],
            design_digest=record["design_digest"],
            candidate=text,
            candidate_digest=digest(text),
            policy_digest=rules["rules"],
            policy=rules,
            correction=rules["correction"],
            reviewer_provider=summary.get("provider"),
            mapping=dict(tasks=mapping, unmatched=missing),
            review=verdict,
            accepted=True,
            review_status="complete",
            review_budget_id=session.current["id"],
            previous_plan=sha(original),
        ),
    )


def generate(root, job, request, invoke=None):
    stage = job / "candidate"
    summary, spec, inputs, original = capture(
        root,
        stage,
        request["kind"],
        request.get("objective", ""),
        request.get("selected"),
        request.get("correction"),
        request.get("provider"),
    )
    if summary.get("omitted") and request.get("omitApproval") != summary["token"]:
        raise ValueError("Confirm the omitted snapshots before review.")
    if summary["token"] != request["token"]:
        raise ValueError("Review inputs changed. Preview again.")

    provider = summary["provider"]
    key = os.environ.pop("BOB_REVIEW_KEY", None)
    if provider and (request.get("paidApproval") != summary["token"] or (not key and not invoke)):
        raise ValueError("Confirm the project, reviewer and metered input scope before starting.")

    def stopped():
        if (job / "stop").exists():
            raise ValueError("Review stopped. No further calls were started.")

    def ready(stage, role, size):
        """Hold the next call while its provider is off, before reserving it."""
        from bob_tools import provider_policy, spending
        from bob_tools.models import review_provider

        stopped()
        paid = provider and role is session.reviewer
        provider_policy.check(provider if paid else review_provider(role), role.model)
        if paid:
            spending.wait(provider, role.model, size, "duplo review", job.name)

    def guarded_call(work, role, prompt, timeout):
        stopped()
        from bob_tools.models import review_provider

        if provider and role is session.reviewer:
            if invoke:
                return invoke(work, role, prompt, timeout)
            worker_identity.verify(request["build"], summary["kind"])
            return direct_review(provider, key, prompt, timeout, job.name)
        review_provider(role)
        if role.model not in summary["roles"].values():
            raise ValueError("Model role changed. Preview again.")
        if not invoke:
            worker_identity.verify(request["build"], summary["kind"])
            config = Path.home() / ".mcloop/config.json"
            settings = json.loads(config.read_text()) if config.exists() else {}
            if any(billing.mode(settings, p) != "subscription" for p in ("anthropic", "openai")):
                raise ValueError("Formal reviews require subscription billing.")
        return (invoke or bounded_review._invoke)(work, role, prompt, timeout)

    from .revision_calls import RevisionSession

    session = RevisionSession(stage, invoke=guarded_call, ready=ready)
    if provider:
        from orchestra.config import RoleBinding

        session.reviewer = RoleBinding(adapter=provider, model=summary["roles"]["reviewer"])
    session.correction = request.get("correction")
    doc, evidence = files_for(summary["kind"])
    if doc == DESIGN:
        record = software_design.ensure_design(
            stage, inputs, refresh=True, session=session, discard_snapshots=True
        )
        state = json.loads((stage / STATE).read_text())
        record = state["attempts"][-1]
        record["log_path"] = "Bob private review " + job.name + " / " + session.current["id"]
        if provider:
            record["actors"]["reviewer"] = dict(
                adapter=provider, model=summary["roles"]["reviewer"]
            )
        software_design.check_state_size(state)
        atomic_write_json(stage / STATE, state)
        (stage / DESIGN).write_text(software_design.render_design(record))
        feedback = record["verdict"]["feedback"]
    else:
        record = software_design.require_design(stage, inputs)
        if original is None:
            design_plan.generate_design_plan(stage, inputs, record, spec, session)
        else:
            existing_plan(stage, original, session, record, summary, spec)
        receipt = json.loads((stage / RECEIPT).read_text())
        receipt["actors"] = summary["roles"]
        receipt["reviewer_provider"] = provider
        atomic_write_json(stage / RECEIPT, receipt)
        feedback = receipt["review"]["feedback"]
    stopped()
    if any((stage / name).stat().st_size > 8 << 20 for name in (doc, evidence)):
        raise ValueError("Reviewed material exceeds the offline reader limit.")
    before = job / "original"
    before.mkdir(mode=0o700)
    for name in (doc, evidence):
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            raw = read(fd, name)
        finally:
            os.close(fd)
        if sha(raw) != summary["files"][name]:
            raise ValueError("Project changed during review. The candidate remains private.")
        if raw is not None:
            (before / name).parent.mkdir(exist_ok=True)
            (before / name).write_bytes(raw)
    proposed = {n: sha((stage / n).read_bytes()) for n in (doc, evidence)}
    previous = (before / doc).read_text() if (before / doc).exists() else ""
    content = (stage / doc).read_text()
    diff = "".join(
        difflib.unified_diff(
            previous.splitlines(True),
            content.splitlines(True),
            fromfile=doc,
            tofile="Proposed " + doc,
        )
    )
    return dict(
        summary=summary,
        document=doc,
        proposed=proposed,
        feedback=feedback[:6000],
        diff=diff,
        mapping=receipt.get("mapping") if doc == PLAN else None,
        confirm=digest([summary, proposed]),
        state="ready",
    )


def replace_exact(root, name, expected, content, *, attempt=None):
    """Compare the displaced inode before installing by exclusive link."""
    target = root / name
    if target.parent.is_symlink() or target.is_symlink():
        raise ValueError("Refusing symbolic link.")
    key = attempt or uuid4().hex
    temp = target.with_name(".review-new-" + key)
    old = target.with_name(".review-old-" + key)
    if os.path.lexists(old):
        raise ValueError("Recover the previous document before replacing it.")
    with temp.open("xb") as out:
        os.fchmod(out.fileno(), 0o600)
        out.write(content)
        out.flush()
        os.fsync(out.fileno())
    try:
        if expected != "absent":
            target.rename(old)
            if old.is_symlink() or not old.is_file() or sha(old.read_bytes()) != expected:
                raise ValueError("Concurrent save detected. Compare the project again.")
            temp.chmod(old.stat().st_mode & 0o777)
        os.link(temp, target)
    except BaseException:
        if old.exists():
            try:
                os.link(old, target, follow_symlinks=False)
            except OSError as exc:
                raise ValueError("Preserved concurrent edits at " + str(old)) from exc
            old.unlink()
        raise
    else:
        old.unlink(missing_ok=True)
    finally:
        temp.unlink(missing_ok=True)


def recover_swap(root, name, key, expected, proposed):
    """Repair a crash between capture, exclusive install and link cleanup."""
    target = root / name
    temp = target.with_name(".review-new-" + key)
    old = target.with_name(".review-old-" + key)
    if any(path.is_symlink() for path in (target, temp, old, target.parent)):
        raise ValueError("Review path changed during recovery.")
    if old.exists() and sha(old.read_bytes()) != expected:
        raise ValueError("Preserved intervening save at " + str(old))
    if temp.exists():
        if not temp.is_file() or sha(temp.read_bytes()) != proposed:
            raise ValueError("Inspect the interrupted review write at " + str(temp))
        temp.unlink()
    if old.exists():
        if not target.exists():
            os.link(old, target)
        elif sha(target.read_bytes()) != proposed and not target.samefile(old):
            raise ValueError("Preserved competing save and original at " + str(old))
        old.unlink()


def _rollback(root, fd, job, result):
    """Undo only an installation we can still identify. Preserve later saves."""
    summary = result["summary"]
    notes = []
    names = files_for(summary["kind"])
    if result.get("newMarker") and summary["kind"] != "design":
        names = (*names, MARKER)
    for name in reversed(names):
        if name == MARKER:
            original = "absent"
            key = result["newMarker"]
            installed = sha((key + "\n").encode())
        else:
            original = summary["files"][name]
            key = result.get("swaps", {}).get(name)
            installed = result["proposed"][name]
        if not key:
            continue
        if not re.fullmatch("[0-9a-f]{32}", key):
            raise ValueError("Invalid recovery key")
        target = root / name
        if target.parent.is_symlink():
            raise ValueError("Restore the project directory before recovery.")
        # A previous rollback may itself have stopped after capturing the file.
        undo = result.setdefault("undo", {}).setdefault(name, uuid4().hex)
        atomic_write_json(job / "result.json", result)
        try:
            recover_swap(root, name, undo, installed, original)
            recover_swap(root, name, key, original, installed)
            current = sha(read(fd, name))
        except ValueError as exc:
            notes.append(f"{name}: {exc}")
            continue
        if current == original:
            continue
        if current != installed:
            notes.append(f"{name}: preserved intervening edit")
            continue
        if original == "absent":
            held = target.with_name(".review-old-" + undo)
            target.rename(held)
            if held.is_symlink() or sha(held.read_bytes()) != current:
                try:
                    os.link(held, target, follow_symlinks=False)
                except OSError:
                    notes.append("Concurrent save retained at " + str(held))
                    continue
                notes.append(name + ": preserved intervening edit")
            else:
                notes.append(name + ": removed new review file")
            held.unlink()
        else:
            data = (job / "original" / name).read_bytes()
            if sha(data) != original:
                raise ValueError("Original changed. Inspect private review evidence.")
            replace_exact(root, name, current, data, attempt=undo)
            notes.append(name + ": restored original")
    result.update(state="abandoned", feedback="Review abandoned. " + " ".join(notes))
    result.pop("error", None)
    atomic_write_json(job / "result.json", result)
    return {"state": "abandoned", "feedback": result["feedback"]}


def apply(root, job, result, confirm, *, abandon=False):
    summary = result["summary"]
    proposed = result["proposed"]
    if confirm != digest([summary, proposed]) or result["state"] not in ("ready", "applying"):
        raise ValueError("Compare this reviewed candidate again.")
    if summary["root"] != str(root) or summary["folder"] != [
        root.stat().st_dev,
        root.stat().st_ino,
    ]:
        raise ValueError("Project folder changed.")
    if not abandon and any(
        (job / "candidate" / name).stat().st_size > 8 << 20 for name in files_for(summary["kind"])
    ):
        raise ValueError("Reviewed material exceeds the offline reader limit.")
    with project_owner(root), completion.project_owner(root):
        completion.require_reconciled(root)
        fd = os.open(root, os.O_DIRECTORY | os.O_RDONLY)
        try:
            if abandon:
                if result["state"] != "applying":
                    raise ValueError("Refresh the interrupted review first.")
                return _rollback(root, fd, job, result)
            if result["state"] == "applying":
                for name, key in result.get("swaps", {}).items():
                    if name not in files_for(summary["kind"]) or not re.fullmatch(
                        "[0-9a-f]{32}", key
                    ):
                        raise ValueError("Invalid review recovery record.")
                    recover_swap(root, name, key, summary["files"][name], proposed[name])
            for name, expected in summary["files"].items():
                current = sha(read(fd, name))
                if current != expected and not (
                    result["state"] == "applying" and proposed.get(name) == current
                ):
                    raise ValueError(name + " changed. Review the new inputs before applying.")
            if (
                summary.get("criteria") is not None
                and design_plan._actors(root)[2] != summary["criteria"]
            ):
                raise ValueError("Review criteria changed.")
            global_config = Path.home() / ".orchestra/config.json"
            if (
                sha(global_config.read_bytes() if global_config.exists() else None)
                != summary["globalConfig"]
            ):
                raise ValueError("Review settings changed. Preview again.")
            result.setdefault("swaps", {name: uuid4().hex for name in files_for(summary["kind"])})
            if (
                summary["kind"] != "design"
                and not result.get("newMarker")
                and read(fd, MARKER) is None
            ):
                result.setdefault("newMarker", uuid4().hex)
            result["state"] = "applying"
            atomic_write_json(job / "result.json", result)
            if read(fd, ".duplo/.gitignore") is None:
                replace_exact(
                    root,
                    ".duplo/.gitignore",
                    "absent",
                    b"/software-design.json\n/design-plan.json\n/reviewed-plan\n/.review-*\n",
                )
            for name in files_for(summary["kind"]):
                content = (job / "candidate" / name).read_bytes()
                if sha(content) != proposed[name]:
                    raise ValueError("Review candidate changed.")
                if sha(read(fd, name)) != proposed[name]:
                    replace_exact(
                        root, name, summary["files"][name], content, attempt=result["swaps"][name]
                    )
            if key := result.get("newMarker"):
                if not re.fullmatch("[0-9a-f]{32}", key):
                    raise ValueError("Invalid marker recovery key.")
                marker = (key + "\n").encode()
                recover_swap(root, MARKER, key, "absent", sha(marker))
                if read(fd, MARKER) is None:
                    replace_exact(root, MARKER, "absent", marker, attempt=key)
                elif read(fd, MARKER) != marker:
                    raise ValueError("Plan marker changed. Inspect the project before applying.")
            result["state"] = "applied"
            atomic_write_json(job / "result.json", result)
        finally:
            os.close(fd)
    return {"state": "applied"}


def command(request):
    root = Path(request["root"])
    action = request["action"]
    worker_identity.verify(request["build"], "apply" if action == "apply" else request["kind"])
    if request.get("folder") and request["folder"] != [root.stat().st_dev, root.stat().st_ino]:
        raise ValueError("Working folder replaced.")
    if action == "preview":
        with tempfile.TemporaryDirectory() as tmp:
            return capture(
                root,
                Path(tmp),
                request["kind"],
                request.get("objective", ""),
                request.get("selected"),
                request.get("correction"),
                request.get("provider"),
            )[0]
    job = Path(request["job"])
    if action == "apply":
        result = json.loads((job / "result.json").read_text())
        try:
            return apply(
                root, job, result, request["confirm"], abandon=request.get("abandon") is True
            )
        except Exception as exc:
            if result.get("state") == "applying":
                result["error"] = (
                    str(exc)[:350] if isinstance(exc, ValueError) else type(exc).__name__
                )
                atomic_write_json(job / "result.json", result)
            raise
    if action != "generate":
        raise ValueError("Unknown review action")
    with project_owner(root), completion.project_owner(root):
        completion.require_reconciled(root)
        result = generate(root, job, request)
        atomic_write_json(job / "result.json", result)
        return {"state": "ready"}


def hold(job, reason, restricted):
    """Wait between calls. The review continues once, when the provider returns."""
    note = job / "held.json"
    since = time.time()
    atomic_write_json(note, dict(reason=reason, since=since))
    try:
        while current := restricted():
            if current != reason:  # Another rule can hold the review after the first one ends.
                reason = current
                atomic_write_json(note, dict(reason=reason, since=since))
            stop_requested(job)
            time.sleep(0.5)
    finally:
        note.unlink(missing_ok=True)


def stop_requested(job):
    """End a short wait before a call at once when the person stops the review."""
    from bob_tools.provider_policy import ProviderPaused

    if (job / "stop").exists():
        raise ProviderPaused("Review stopped. No further calls were started.")


def worker():
    request = json.load(sys.stdin)
    if request.get("action") == "generate":
        from bob_tools import provider_policy

        os.environ[provider_policy.RUN] = Path(request["job"]).name
        provider_policy.pause = partial(hold, Path(request["job"]))
        provider_policy.stopping = partial(stop_requested, Path(request["job"]))
    try:
        with contextlib.redirect_stdout(sys.stderr):
            result = command(request)
    except Exception as exc:
        result = dict(
            error=str(exc)[:500]
            if isinstance(exc, (ValueError, RuntimeError))
            else type(exc).__name__
        )
        if request.get("action") == "generate":
            atomic_write_json(Path(request["job"]) / "result.json", dict(state="failed", **result))
    print(json.dumps(result))


if __name__ == "__main__":
    worker()
