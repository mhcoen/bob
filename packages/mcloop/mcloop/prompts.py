"""Prompt builders and output parsers for AI CLI sessions."""

from __future__ import annotations

DEBUGGING_PLAYBOOK = (
    "1. Reproduce the problem.\n"
    "2. Instrument at stage boundaries.\n"
    "3. Isolate subsystems with standalone probes.\n"
    "4. Inspect live runtime behavior.\n"
    "5. Only then patch production code.\n"
    "6. Clean up temporary scaffolding after the fix."
)

PROBES_INSTRUCTION = (
    "For any subsystem whose behavior is unclear, create a standalone"
    " probe script that exercises just that subsystem in isolation."
    " The probe should print or log enough to confirm or rule out"
    " the hypothesis. Delete probe scripts after the investigation."
)

WEB_SEARCH_INSTRUCTION = (
    "Before writing code to fix or work around the issue, search the"
    " web for known issues, working examples, and upstream fixes."
    " Prefer proven solutions over ad-hoc patches."
)

TESTING_INSTRUCTION = (
    "When writing tests during an investigation, exercise real code"
    " with real inputs. Do not mock the core logic under test — only"
    " mock external boundaries (network, filesystem, system APIs)."
    " For threaded or async code, write tests that detect deadlocks"
    " by running with a timeout. For system APIs that may fail due"
    " to permissions (e.g., macOS accessibility, screen recording),"
    " handle the permission-denied case gracefully in tests: skip"
    " or assert the expected error rather than letting the test crash."
)

DEBUGGING_INSTRUCTION = (
    "When debugging, decompose the problem before patching."
    " Break the symptom into smaller questions: what changed,"
    " what subsystem is involved, what are the inputs and outputs"
    " at the boundary. Answer each question with evidence (logs,"
    " probes, tests) before writing a fix."
    " Search the web for working examples of the API or pattern"
    " you are using — do not assume your mental model of the API"
    " is correct. When the same approach fails twice, stop and"
    " question your assumptions: re-read the documentation, check"
    " version differences, and verify that the environment matches"
    " what you expect. Three failed attempts at the same strategy"
    " means the strategy is wrong, not the execution."
)


def build_sync_prompt() -> str:
    """Build the prompt for the sync Claude session."""

    instructions = (
        "You are synchronizing PLAN.md with the actual codebase.\n\n"
        "Your task has two parts:\n\n"
        "PART 1 — APPEND MISSING ITEMS\n"
        "Identify features, fixes, or changes that are reflected in the "
        "code (or git history) but are not yet documented in PLAN.md, then append "
        "them as checked items.\n\n"
        "Rules for Part 1:\n"
        "1. APPEND ONLY. Never modify, reorder, or delete any existing items.\n"
        "2. New items must be checked: - [x]\n"
        "3. Match the granularity of existing items — keep new entries at the same "
        "level of detail as surrounding items.\n"
        "4. Only add items for changes that are clearly implemented.\n"
        "5. Do not duplicate existing items, even if worded differently.\n"
        "6. Add new items at the end of the most relevant section, or at the end of "
        "PLAN.md if no section fits.\n\n"
        "PART 2 — CHECK OFF COMPLETED ITEMS AND FLAG PROBLEMS\n"
        "Scan every unchecked item (- [ ]) in PLAN.md. If the feature "
        "or fix it describes is clearly implemented in the codebase, "
        "change it to checked (- [x]). Do NOT uncheck any item.\n\n"
        "Then print a problems report to stdout. "
        "Check for these two categories of problems:\n\n"
        "A. CHECKED ITEMS WITH NO CODE: Checked items (- [x]) that have no "
        "corresponding implementation in the codebase. The code does not contain "
        "any evidence this was done.\n\n"
        "B. DESCRIPTION DRIFT: Items (checked or unchecked) whose description no "
        "longer matches what the code actually does — the implementation diverged "
        "from what was planned.\n\n"
        "Format the problems report exactly like this (omit any section with no findings):\n"
        "--- SYNC PROBLEMS ---\n"
        "CHECKED BUT NOT IMPLEMENTED:\n"
        "  - <item text>\n"
        "DESCRIPTION DRIFT:\n"
        "  - <item text>: <brief explanation of the mismatch>\n"
        "--- END PROBLEMS ---\n\n"
        "If there are no problems, print:\n"
        "--- SYNC PROBLEMS ---\n"
        "No problems found.\n"
        "--- END PROBLEMS ---\n\n"
        "Read PLAN.md, README.md, CLAUDE.md, the git "
        "log, and source files in the project to perform "
        "this analysis."
    )
    return instructions


def build_audit_prompt(existing_bugs: str = "") -> str:
    """Build the prompt for the audit Claude session.

    If existing_bugs is provided, the prompt instructs the
    session to preserve existing entries and only append new
    findings.
    """
    parts = [
        "You are auditing this codebase for bugs.\n",
        "Do not make criticism for criticisms sake. I have no interest in hearing you "
        "show off by attacking something to show off.\n",
        "A bug is a defect in the code's logic that causes "
        "wrong output, crashes, infinite loops, or silent "
        "failures arising from the code's own logic. "
        "Resource exhaustion in environments with finite "
        "resources (recursion depth, memory, file "
        "descriptors, integer width) is a property of "
        "computers, not a defect in the code, and is NEVER a "
        "bug for the purposes of this audit. Properties of "
        "the chosen algorithm (e.g. O(n^2) worst case) are "
        "choices, not defects, and are NEVER bugs for the "
        "purposes of this audit. Missing features the code "
        "does not claim to have are NEVER bugs.\n",
        "Read all source files in the project and identify actual defects only.\n",
        "Include ONLY:\n"
        "- Crashes arising from the code's own logic "
        "(unhandled exceptions on normal inputs, index "
        "errors, assertion failures from real conditions)\n"
        "- Incorrect behavior (logic errors, wrong output, "
        "off-by-one errors)\n"
        "- Unhandled errors (missing error handling for "
        "operations that can fail, unchecked return values "
        "that could cause silent failures)\n"
        "- Security issues (command injection, path "
        "traversal, insecure defaults)\n"
        "- Dead code (unreachable branches, unused "
        "functions, unused imports)\n"
        "- Duplication (near-identical code blocks that "
        "should share a single implementation)\n"
        "- Unnecessary complexity (convoluted logic that "
        "can be simplified without changing behavior)\n",
        "Do NOT include:\n"
        "- Style issues or formatting problems\n"
        "- Performance improvements\n"
        "- Missing documentation\n"
        "- Hypothetical issues with no evidence in the "
        "code\n"
        "- Resource-exhaustion failures constructed by "
        "adversarial inputs (e.g. 'this recurses 10000 "
        "levels deep and crashes Python'). Any program can "
        "be made to fail by an adversarial enough input. "
        "That is not a defect in this code.\n"
        "- Missing input validation, type checking, or "
        "defensive guards the code does not claim to "
        "perform\n",
        "CALIBRATION: Returning zero bugs on correct code is "
        "the audit succeeding, not failing. If the code is "
        "correct, the right answer is 'No bugs found.' Do "
        "not invent findings to look productive. Do not be a "
        "pompous jackass: showing off irrelevant concerns, "
        "hypothetical edge cases, or constructed adversarial "
        "inputs is an instant fail of this audit. A reviewer "
        "who reports findings on correct code to seem useful "
        "has failed the job. A reviewer who returns 'No bugs "
        "found' on correct code has done the job.\n",
        "IMPORTANT: This is a source-code-only review. "
        "Read the source files and reason about defects "
        "from the code. Use available file tools or read-only shell commands "
        "such as ls, rg, cat and sed to list, search and read files. "
        "Do NOT execute the code, run tests or conduct experiments. "
        "Only write .mcloop/audit-report.md. Report only "
        "bugs you can see directly in the code.\n",
    ]

    if existing_bugs:
        parts.append(
            "IMPORTANT: .mcloop/audit-report.md already exists with "
            "previously reported bugs. Read it first. "
            "Do NOT report any bug that is already "
            "listed. Only add NEW findings that are not "
            "already present. Append new entries to the "
            "end of the existing file. Do not remove or "
            "rewrite existing entries.\n"
        )

    parts.append(
        "Write your findings to .mcloop/audit-report.md in this exact "
        "format:\n"
        "# Bugs\n\n"
        "## <file>:<line> -- <short title>\n"
        "**Severity**: high|medium|low\n"
        "<description of the defect and why it is a bug>"
        "\n"
    )

    if existing_bugs:
        parts.append(
            "Since .mcloop/audit-report.md already exists, keep its "
            "existing content and append any new bugs "
            "after the last entry. If you find no new "
            "bugs beyond what is already listed, do not "
            "modify .mcloop/audit-report.md.\n"
        )
    else:
        parts.append(
            "If no bugs are found, write .mcloop/audit-report.md"
            " containing only:\n# Bugs\n\nNo bugs found.\n"
        )

    return "\n".join(parts)


def build_bug_fix_prompt() -> str:
    """Build the prompt for the bug fix Claude session."""

    return (
        "Read .mcloop/audit-report.md in this project. Fix ONLY the bugs "
        "listed there. Do not refactor, reformat, or "
        "change anything else. Each bug entry includes a "
        "file, line number, and description. Fix each bug "
        "with a minimal targeted change.\n\n"
        "Do not delete .mcloop/audit-report.md. It will be deleted "
        "automatically after this session."
    )


def build_bug_verify_prompt(bugs_content: str) -> str:
    """Build the prompt for the pre-fix bug verification session."""
    return (
        "You are verifying bug reports against the actual "
        "source code. For each bug listed below, read the "
        "referenced file and line number, then determine "
        "whether the bug is real.\n\n"
        "A bug is CONFIRMED if:\n"
        "- The code at the referenced location matches the "
        "description\n"
        "- The defect described actually exists in the "
        "current code\n\n"
        "A bug should be REMOVED if:\n"
        "- The code does not match the description\n"
        "- The issue was already handled (e.g., there is "
        "error handling the report claims is missing)\n"
        "- The bug is hypothetical or speculative with no "
        "evidence in the code\n"
        "- The referenced file or line does not exist\n"
        "- The 'bug' is a resource-exhaustion failure under "
        "adversarial input (recursion depth, memory limits, "
        "etc.). Any program can be made to fail by "
        "sufficiently adversarial inputs. That is a property "
        "of computers, not a defect in this code. REMOVE "
        "these.\n"
        "- The 'bug' is a property of the chosen algorithm "
        "(e.g. 'this is O(n^2) on sorted input'). Algorithm "
        "properties are choices, not defects. REMOVE these.\n"
        "- The 'bug' is a missing feature the code does not "
        "claim to have (input validation, type checking, "
        "thread safety, etc., when not in the contract). "
        "REMOVE these.\n\n"
        "CALIBRATION: Removing all reported bugs because they "
        "are all false positives is the verification "
        "succeeding. Do not preserve a bug just because "
        "removing too many feels wrong. If they are all "
        "false positives, REMOVE them all.\n\n"
        "## Bug reports to verify\n\n"
        f"{bugs_content}\n\n"
        "For each bug, read the actual source file and "
        "check whether the described defect exists.\n\n"
        "Print your results in this exact format:\n"
        "--- VERIFY RESULT ---\n"
        "CONFIRMED: <file:line> <title>\n"
        "or\n"
        "REMOVED: <file:line> <title> (reason)\n"
        "--- END VERIFY ---\n\n"
        "List one line per bug. Do not modify any files. "
        "This is a read-only verification."
    )


def build_post_fix_review_prompt(
    bug_descriptions: str,
    diff: str,
) -> str:
    """Build the prompt for the post-fix review session."""
    return (
        "You are reviewing a bug fix for regressions.\n\n"
        "## Original bug descriptions\n\n"
        f"{bug_descriptions}\n\n"
        "## Diff of changes made\n\n"
        f"```diff\n{diff}\n```\n\n"
        "Review ONLY the changed files listed in the diff. "
        "Check whether the fix:\n"
        "1. Actually addresses each original bug\n"
        "2. Introduces any NEW bugs (crashes, logic errors, "
        "unhandled exceptions, broken behavior arising from "
        "the code's own logic)\n"
        "3. Breaks any existing functionality in the "
        "changed files\n\n"
        "A 'new bug' for the purpose of this review means a "
        "defect in the code's logic that causes wrong output, "
        "crashes from the code's own logic, or broken "
        "behavior on normal inputs. Resource-exhaustion "
        "failures under adversarial inputs, properties of "
        "the chosen algorithm, and missing features not "
        "claimed by the contract are NEVER 'new bugs.' Do "
        "not flag them.\n\n"
        "CALIBRATION: 'NO_PROBLEMS' on a correct fix is the "
        "review succeeding. Do not invent problems to look "
        "useful. If the fix is correct, return NO_PROBLEMS.\n\n"
        "Read the full content of each changed file to "
        "understand the surrounding context.\n\n"
        "If the fix looks correct, print exactly:\n"
        "--- REVIEW RESULT ---\n"
        "NO_PROBLEMS\n"
        "--- END REVIEW ---\n\n"
        "If you find problems, print:\n"
        "--- REVIEW RESULT ---\n"
        "PROBLEMS FOUND\n"
        "<description of each problem>\n"
        "--- END REVIEW ---\n\n"
        "Do not modify any files. This is a read-only "
        "review."
    )


def build_diagnostic_prompt(
    error_entry: dict,
    source_content: str,
    git_log: str,
) -> str:
    """Build prompt for a diagnostic session that analyzes a crash.

    The session reads the crash context and relevant source code,
    then produces a one-line fix description suitable for a PLAN.md
    task.
    """
    parts = [
        "You are diagnosing a crash. Analyze the error context"
        " and source code below, then produce a one-line fix"
        " description.\n",
    ]

    # Error context
    exc_type = error_entry.get("exception_type", "Unknown")
    desc = error_entry.get("description", "")
    source_file = error_entry.get("source_file", "")
    line = error_entry.get("line", "")
    stack = error_entry.get("stack_trace", "")
    app_state = error_entry.get("app_state", {})
    last_action = error_entry.get("last_action", "")

    parts.append(f"Exception type: {exc_type}")
    parts.append(f"Description: {desc}")
    if source_file:
        loc = f"{source_file}:{line}" if line else source_file
        parts.append(f"Location: {loc}")
    if stack:
        parts.append(f"Stack trace:\n{stack}")
    if app_state:
        state_lines = "\n".join(f"  {k}: {v}" for k, v in app_state.items())
        parts.append(f"App state at crash:\n{state_lines}")
    if last_action:
        parts.append(f"Last user action: {last_action}")

    if source_content:
        parts.append(f"Relevant source file:\n```\n{source_content}\n```")

    if git_log:
        parts.append(f"Recent git log:\n{git_log}")

    parts.append(
        "\nPrint your fix description in this exact format:\n"
        "--- FIX DESCRIPTION ---\n"
        "<one-line description of what to fix and how>\n"
        "--- END FIX ---\n\n"
        "The description should be actionable and specific,"
        " suitable as a task in a checklist. Example:\n"
        "--- FIX DESCRIPTION ---\n"
        "Guard against None return from parse_config() in"
        " main.py:42 by adding a None check before accessing"
        " .value\n"
        "--- END FIX ---\n\n"
        "Do not modify any files. This is a read-only"
        " diagnostic session."
    )
    return "\n\n".join(parts)


def parse_verification_output(
    output: str,
) -> list[tuple[str, str, str]]:
    """Parse verification session output.

    Returns list of (status, header, reason) tuples.
    status is 'CONFIRMED' or 'REMOVED'.
    """
    results: list[tuple[str, str, str]] = []
    marker = "--- VERIFY RESULT ---"
    end_marker = "--- END VERIFY ---"
    idx = output.find(marker)
    if idx == -1:
        return results
    after = output[idx + len(marker) :]
    end_idx = after.find(end_marker)
    if end_idx != -1:
        after = after[:end_idx]
    for line in after.strip().splitlines():
        line = line.strip()
        if line.startswith("CONFIRMED:"):
            header = line[len("CONFIRMED:") :].strip()
            results.append(("CONFIRMED", header, ""))
        elif line.startswith("REMOVED:"):
            rest = line[len("REMOVED:") :].strip()
            # Extract reason from parentheses at end
            paren_idx = rest.rfind("(")
            if paren_idx != -1 and rest.endswith(")"):
                header = rest[:paren_idx].strip()
                reason = rest[paren_idx + 1 : -1]
            else:
                header = rest
                reason = ""
            results.append(("REMOVED", header, reason))
    return results


def review_found_problems(output: str) -> tuple[bool, str]:
    """Parse review session output for problems.

    Returns (found_problems, description).
    """
    marker = "--- REVIEW RESULT ---"
    end_marker = "--- END REVIEW ---"
    idx = output.find(marker)
    if idx == -1:
        return False, ""
    after = output[idx + len(marker) :]
    end_idx = after.find(end_marker)
    if end_idx != -1:
        after = after[:end_idx]
    content = after.strip()
    if content.startswith("PROBLEMS FOUND"):
        return True, content
    # Accept both NO_PROBLEMS and legacy LGTM
    return False, ""


def parse_diagnostic_output(output: str) -> str:
    """Extract fix description from diagnostic session output.

    Returns the fix description string, or empty string if not
    found.
    """
    marker = "--- FIX DESCRIPTION ---"
    end_marker = "--- END FIX ---"
    idx = output.find(marker)
    if idx == -1:
        return ""
    after = output[idx + len(marker) :]
    end_idx = after.find(end_marker)
    if end_idx != -1:
        after = after[:end_idx]
    return after.strip()


def parse_bugs_md(content: str) -> list[dict[str, str]]:
    """Parse BUGS.md into a list of bug entries.

    Each entry has keys: header, title, body (full text of that section).
    """
    bugs: list[dict[str, str]] = []
    lines = content.splitlines(keepends=True)
    current: dict[str, str] | None = None
    body_lines: list[str] = []

    for line in lines:
        if line.startswith("## "):
            if current is not None:
                current["body"] = "".join(body_lines).strip()
                bugs.append(current)
            header = line.strip().lstrip("#").strip()
            current = {"header": header, "title": header, "body": ""}
            body_lines = [line]
        elif current is not None:
            body_lines.append(line)

    if current is not None:
        current["body"] = "".join(body_lines).strip()
        bugs.append(current)

    return bugs


def bugs_md_has_bugs(content: str) -> bool:
    """Return True if BUGS.md content contains actual bug reports.

    The audit signals a clean run by writing the literal line
    ``No bugs found.``. Substring matching produced false negatives when
    a real bug description quoted that phrase, so we (a) honour an actual
    ``## `` bug section header as definitive evidence of a bug regardless
    of the marker, and (b) only treat the marker as authoritative when it
    appears as a full line.
    """
    lines = content.splitlines()
    if any(line.startswith("## ") for line in lines):
        return True
    has_no_bugs_marker = any(line.strip() == "No bugs found." for line in lines)
    return not has_no_bugs_marker
