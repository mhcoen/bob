"""Versioned evidence shared by the CLI and the stdlib-only inspector.

Schema 1 receipts from ea508f66 use implementation fingerprints. Preserve the
exact calculation for arbitrary criteria. Changes to policy require a version
bump or an explicit compatibility decision, never migration on read.
"""

import hashlib
import json
from pathlib import Path
from typing import Any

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


def plan_policy(procedure, criteria):
    rules = dict(
        procedure=procedure,
        revision=PROCEDURES[procedure],
        validation=VALIDATION_VERSION,
        criteria=digest(criteria),
    )
    return dict(kind="plan", version=2, rules=digest(rules), **rules)


def plan_procedure(receipt, criteria):
    proposed = receipt.get("policy", {})
    if proposed.get("version") == 2:
        name = proposed.get("procedure")
        if name not in PROCEDURES or proposed != plan_policy(name, criteria):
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
