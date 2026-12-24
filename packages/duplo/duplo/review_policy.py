"""Versioned evidence shared by the CLI and the stdlib-only inspector.

Schema 1 receipts from ea508f66 use implementation fingerprints. Preserve the
exact calculation for arbitrary criteria. Changes to policy require a version
bump or an explicit compatibility decision, never migration on read.
"""

import hashlib
import json
from pathlib import Path
from typing import Any

REVIEW_INPUTS = "Review plan against current inputs"
REVIEW_ROUTE = "In Bob, open Duplo → Formal review → " + REVIEW_INPUTS + "."
DESIGN_VERSION = 1
PLAN_VERSION = 1
DESIGN_V1 = "69be2020ae1dee879d4a9d6572310a5239baf72083f047b1bae74375ab9a3b21"
PLAN_V1_SOURCE = "b3a5007777ac4868d60159c8f5e18fd7a7886961ad1034658a439b9d53e78ba3"

SECTIONS = (
    "purpose",
    "architecture",
    "data_lifecycle",
    "failure_behavior",
    "evolution",
    "verification",
)


def digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def render_design(record: dict) -> str:
    design = record["design"]
    lines = [
        "# Software design",
        "",
        f"Design revision: {record['id']}",
        f"Input digest: {record['input_digest']}",
        f"Design digest: {record['design_digest']}",
        "",
    ]
    for section in SECTIONS:
        lines.extend([f"## {section.replace('_', ' ').capitalize()}", "", design[section], ""])
    lines.extend(["## Assumptions", ""])
    lines.extend(f"- {a}" for a in design["assumptions"])
    lines.extend(["", "## Decisions", ""])
    for decision in design["decisions"]:
        lines.extend(
            [
                f"### {decision['id']}: {decision['title']}",
                "",
                decision["choice"],
                "",
                decision["rationale"],
                "",
                "Alternatives considered:",
                "",
            ]
        )
        for alternative in decision["alternatives"]:
            lines.extend([f"- {alternative['option']}: {alternative['tradeoff']}"])
        lines.extend(
            [
                "",
                f"Consequences: {decision['consequences']}",
                "",
                f"Reconsider when: {decision['reconsider_when']}",
                "",
            ]
        )
    lines.extend(["## Requirement coverage", ""])
    for row in design["coverage"]:
        lines.extend(
            [f"- {row['requirement']} ({', '.join(row['decision_ids'])}): {row['explanation']}"]
        )
    lines.extend(["", "## Open questions", ""])
    for question in design["open_questions"]:
        lines.extend([f"- {question['question']} Resolution: {question['resolution']}"])
    if not design["open_questions"]:
        lines.append("No open questions recorded by this revision.")
    lines.extend(
        [
            "",
            "## Review",
            "",
            record["review"],
            "",
            record["verdict"]["feedback"],
            "",
            f"Workflow evidence: {record['log_path']}",
            "",
        ]
    )
    return "\n".join(lines)


def legacy_plan_digest(criteria):
    source = Path(__file__).with_name("legacy_plan_v1.txt").read_text()
    if hashlib.sha256(source.encode()).hexdigest() != PLAN_V1_SOURCE:
        raise ValueError("Unknown whole-plan validation policy")
    return digest({"implementation": source, "criteria": criteria})


def policy(kind, fingerprint, criteria=None):
    version = {"design": DESIGN_VERSION, "plan": PLAN_VERSION}[kind]
    return dict(kind=kind, version=version, rules=fingerprint, criteria=digest(criteria))


def compatible(record, kind, fingerprint, criteria=None):
    expected = policy(kind, fingerprint, criteria)
    if "policy" in record and record["policy"] != expected:
        return False
    return record.get("policy_digest") == fingerprint


# The source snapshot is data, never imported. Bump only the affected rule
# when a procedure changes. Shared validation has its own version.
PROCEDURES = {"generation": 1, "adoption": 1, "revision": 1}
VALIDATION_VERSION = 1


def _v2_plan(procedure, criteria):
    rules = dict(
        procedure=procedure,
        revision=1,
        validation=1,
        criteria=digest(criteria),
    )
    return dict(kind="plan", version=2, rules=digest(rules), **rules)


# DESIGN_V1 above is the frozen digest of the released source and assets.
# New receipt identities depend only on reviewed procedure versions and evidence.
# test_review_policy.test_review_assets flags asset drift for an explicit version
# decision. Never use that development-only digest to invalidate receipts.
DESIGN_RULES = {"author": 1, "review": 1, "judge": 1, "patch": 1, "validation": 1}
REVIEWERS = ("subscription", "deepseek", "moonshot")
REVISION_ROUTES = {"desktop": 1, "cli": 1}


def review_context(session):
    role = getattr(session, "reviewer", None)
    correction = getattr(session, "correction", None)
    return dict(
        reviewer=role.adapter if role else "subscription",
        correction=digest(correction) if correction else None,
    )


def valid_context(record, proposed):
    reviewer = proposed.get("reviewer")
    correction = proposed.get("correction")
    if reviewer not in REVIEWERS or correction != record.get("correction"):
        return False
    if correction is not None and (not isinstance(correction, str) or len(correction) != 64):
        return False
    if proposed["kind"] == "design":
        adapter = record["actors"]["reviewer"]["adapter"]
        if adapter in ("claude_code_text", "codex_text"):
            return reviewer == "subscription"
        return adapter in REVIEWERS[1:] and reviewer == adapter
    return reviewer == (record.get("reviewer_provider") or "subscription")


def design_policy(reviewer="subscription", correction=None):
    rules = dict(
        procedure="design", versions=dict(DESIGN_RULES), reviewer=reviewer, correction=correction
    )
    return dict(kind="design", version=2, rules=digest(rules), **rules)


def design_compatible(record):
    proposed = record.get("policy", {})
    if proposed.get("version") == 2:
        expected = design_policy(proposed.get("reviewer"), proposed.get("correction"))
        return (
            proposed == expected
            and record.get("policy_digest") == expected["rules"]
            and valid_context(record, proposed)
        )
    return compatible(record, "design", DESIGN_V1)


def plan_policy(procedure, criteria, *, session=None, route="desktop"):
    return _plan_policy(procedure, criteria, route, **review_context(session))


def _plan_policy(procedure, criteria, route, reviewer, correction):
    rules = dict(
        procedure=procedure,
        revision=PROCEDURES[procedure],
        validation=VALIDATION_VERSION,
        criteria=digest(criteria),
        reviewer=reviewer,
        correction=correction,
    )
    if procedure == "revision":
        rules.update(route=route, routeVersion=REVISION_ROUTES[route])
    return dict(kind="plan", version=3, rules=digest(rules), **rules)


def plan_binding(plan, record, history):
    """A prior plan is reusable only against the exact accepted design inputs."""
    version = plan.get("schema_version")
    if type(version) is not int or version not in (1, 2):
        return False
    if plan.get("design_digest") != record["design_digest"]:
        return False
    if version == 2:
        return (
            bool(record.get("input_digest"))
            and plan.get("design_input_digest") == record["input_digest"]
        )
    if "design_input_digest" in plan and plan["design_input_digest"] != record["input_digest"]:
        return False
    # Format 1 cannot disambiguate two approvals of the same design.
    if any("site" in x for x in record["inputs"].get("desktop_snapshots", [])):
        return False
    return {
        a.get("input_digest")
        for a in history
        if a.get("accepted") and a.get("design_digest") == record["design_digest"]
    } == {record["input_digest"]}


def plan_procedure(receipt, criteria):
    proposed = receipt.get("policy", {})
    if proposed.get("version") in (2, 3):
        name = proposed.get("procedure")
        if name not in PROCEDURES:
            return None
        if proposed["version"] == 2:
            expected = _v2_plan(name, criteria)
        else:
            route = proposed.get("route", "desktop")
            if route not in REVISION_ROUTES:
                return None
            if proposed.get("kind") != "plan" or not valid_context(receipt, proposed):
                return None
            expected = _plan_policy(
                name, criteria, route, proposed.get("reviewer"), proposed.get("correction")
            )
        if proposed != expected:
            return None
        if ("previous_plan" in receipt) != (name != "generation"):
            return None
        if receipt.get("policy_digest") == proposed["rules"]:
            return name
    elif "previous_plan" not in receipt and compatible(
        receipt, "plan", legacy_plan_digest(criteria), criteria
    ):
        return "legacy generation"
    # Old existing-plan receipts cannot distinguish adoption from revision.
    return None
