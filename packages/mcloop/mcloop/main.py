"""Entry point for the main loop."""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import re
import select
import shlex
import subprocess
import sys
import time
from pathlib import Path

from bob_tools.json_state import StateError
from bob_tools.models import FABLE_MODEL
from bob_tools.planfile import (
    PlanPreflightError,
    preflight_runtime_plan,
)

import mcloop.lifecycle as _lifecycle
from mcloop import display, formatting, review_resume, timing
from mcloop._planfile_compat import (
    PlanCorruptionError,
    Task,
    clear_failed_markers,
    count_unchecked,
    find_next,
    find_parent,
    get_batch_children,
    get_eliminated,
    has_unchecked_bugs,
    is_auto_task,
    is_batch_task,
    is_user_task,
    mark_failed,
    parse,
    parse_auto_task,
    parse_description,
    purge_completed_bugs,
    reset_task,
    user_task_instructions,
)
from mcloop._planfile_compat import (
    check_off as _check_off,
)
from mcloop._planfile_compat import (
    task_label as _task_label,
)
from mcloop._planfile_precondition import (
    PlanNotCanonicalError,
)
from mcloop.acceptance import PhaseEvidence, Verdict, evaluate_auto, require_executed
from mcloop.acceptance import execution_failed as _auto_response_failed  # noqa: F401
from mcloop.audit import _run_audit_fix_cycle
from mcloop.checks import (
    CheckResult,
    acceptance_kind,
    detect_build,
    detect_run,
    get_check_commands,
    run_autofix,
    run_checks,
    run_command_acceptance,
    try_salvage_style_failures,
)
from mcloop.claude_md_sync import handle_sync, reconcile_pending
from mcloop.completion import (
    Completion,
    RecoveryRequired,
    execution_event,
    guarded_loop,
    recovery_command,
    require_reconciled,
    run_owned_command,
    start_execution,
)
from mcloop.config import format_reviewer_status, load_reviewer_config
from mcloop.conftest_guard import ensure_conftest_guard
from mcloop.dep_validator import (
    MissingDependenciesError,
    validate_project_dependencies,
)
from mcloop.errors import (
    _check_errors_json,
    _insert_bugs_section,
)
from mcloop.formatting import format_elapsed as _format_elapsed
from mcloop.formatting import format_task_id
from mcloop.git_ops import (
    _changed_files,
    _checkpoint,
    _commit,
    _committed_files_since,
    _ensure_git,
    _get_git_hash,
    _git,
    _has_meaningful_changes,
    _has_uncommitted_changes,
    _push_or_die,
    _read_task_baseline,
    _rollback_batch_changes,
    _snapshot_worktree,
    _stage_safe,
    _worktree_status,
    _write_task_baseline,
)
from mcloop.idea_cmd import _cmd_idea
from mcloop.install_cmd import (
    _cmd_install,
    _cmd_uninstall,
    _load_mcloop_config,
    check_hook_drift,
    hook_drift_warning,
)
from mcloop.investigate_cmd import (
    LAUNCH_SKIPPED,
    _cmd_investigate,
    _handle_auto_task,
    _handle_user_task,
    _launch_app_verification,
)
from mcloop.lifecycle import (
    _all_tasks,  # noqa: F401 — re-exported for tests
    _check_interrupted,
    _graceful_kill_active_process,  # noqa: F401 — re-exported for tests
    _kill_active_process,  # noqa: F401 — re-exported for tests
    _kill_orphan_sessions,
    _save_interrupt_state,  # noqa: F401 — re-exported for tests
    _write_eliminated_json,  # noqa: F401 — re-exported for tests
    _write_ruledout_to_plan,  # noqa: F401 — re-exported for tests
    register_atexit_cleanup,
    register_signal_handlers,
    set_interrupt_summary_writer,
    shutdown_lifecycle,
)
from mcloop.maintain import run_maintain
from mcloop.notify import collect_errors, notify, send_stop, stop_reason
from mcloop.output import (
    _dry_run,
    _print_error_tail,
    _print_summary,
    _snapshot_notes,
    _tail,
)
from mcloop.pytest_optimizations import ensure_pytest_optimizations
from mcloop.ratelimit import (
    SESSION_LIMIT_POLL,
    RateLimitState,
    get_available_cli,
    is_rate_limited,
    is_session_limited,
    wait_for_reset,
)
from mcloop.recovery_policy import RECOVERY
from mcloop.review_integration import (
    _cleanup_stale_reviews,
    _collect_review_findings,
    _purge_all_reviews,
    _resume_skipped_review,
    _spawn_reviewer,
    _terminate_reviewers,
)
from mcloop.run_summary import (
    CheckEntry,
    RunSummary,
    TaskEntry,
    _iso_now,
    write_run_summary,
)
from mcloop.runner import (
    DEFAULT_TASK_TIMEOUT,
    IDLE_EXIT_CODE,
    INVESTIGATION_TOOLS,
    PERMISSION_EXIT_CODE,
    STALL_EXIT_CODE,
    TIMEOUT_EXIT_CODE,
    RunResult,
    SubscriptionPreflightError,
    run_audit,
    run_task,
    warn_unknown_model,
)
from mcloop.session_context import SessionContext
from mcloop.sync_cmd import _cmd_sync
from mcloop.task_review import ReviewPolicy, load_policy, prepare_evidence, review_task
from mcloop.waivers import record_waiver


@dataclasses.dataclass(frozen=True)
class BuildResult:
    """Structured result from _run_build()."""

    ran: bool  # True if a build command was found and executed
    passed: bool  # True if build succeeded or no build command exists
    command: str = ""
    output: str = ""


@dataclasses.dataclass(frozen=True)
class RunStatus:
    """Structured result from run_loop().

    status: "success" when all tasks completed and checks passed,
            "failure" when a task failed or checks failed,
            "interrupted" when the user interrupted the run.
    stuck:  list of task texts that could not be completed.
    detail: optional description of why the run ended.
    """

    status: str  # "success", "failure", or "interrupted"
    stuck: list[str] = dataclasses.field(default_factory=list)
    detail: str = ""

    @property
    def ok(self) -> bool:
        return self.status == "success"


@dataclasses.dataclass(frozen=True)
class ChainEntry:
    """One enabled model tier in the executor fallover chain."""

    cli: str
    model: str | None
    executor: dict | None = None
    enabled: bool = True
    comment: str = ""


def _legacy_chain(
    *,
    cli: str,
    model: str | None,
    fallback_model: str | None,
) -> list[ChainEntry]:
    primary_model = model or (FABLE_MODEL if cli == "claude" else "opus")
    chain = [ChainEntry(cli=cli, model=primary_model)]
    if fallback_model and fallback_model != primary_model:
        chain.append(ChainEntry(cli=cli, model=fallback_model))
    return chain


def _enabled_chain_clis(chain: list[ChainEntry] | tuple[ChainEntry, ...]) -> tuple[str, ...]:
    return tuple(sorted({entry.cli for entry in chain}))


def _select_chain_entry(
    chain: list[ChainEntry] | tuple[ChainEntry, ...],
    rate_state: RateLimitState,
    exhausted_indices: set[int],
) -> tuple[int, ChainEntry] | None:
    enabled_clis = _enabled_chain_clis(chain)
    available_cli = get_available_cli(
        rate_state,
        preferred=chain[0].cli,
        enabled_clis=enabled_clis,
    )
    if available_cli is None:
        return None
    for idx, entry in enumerate(chain):
        if idx in exhausted_indices:
            continue
        if entry.cli == available_cli and not rate_state.is_limited(entry.cli):
            return idx, entry
    for idx, entry in enumerate(chain):
        if idx not in exhausted_indices and not rate_state.is_limited(entry.cli):
            return idx, entry
    return None


def _unexhausted_chain_entries_limited(
    chain: list[ChainEntry] | tuple[ChainEntry, ...],
    rate_state: RateLimitState,
    exhausted_indices: set[int],
) -> bool:
    pending = [entry for idx, entry in enumerate(chain) if idx not in exhausted_indices]
    return bool(pending) and all(rate_state.is_limited(entry.cli) for entry in pending)


def resolve_chain(config: dict, args: argparse.Namespace) -> list[ChainEntry]:
    """Resolve the configured model fallover chain for a bare loop run."""
    cli = args.cli or config.get("cli", "claude")
    if cli not in {"claude", "codex"}:
        raise ValueError(f"mcloop: unknown cli in config: {cli!r}")

    if args.model:
        return [ChainEntry(cli=cli, model=args.model)]

    if "chain" not in config:
        return _legacy_chain(
            cli=cli,
            model=config.get("model"),
            fallback_model=args.fallback_model or config.get("fallback_model"),
        )

    raw_chain = config["chain"]
    if not isinstance(raw_chain, list):
        raise ValueError("mcloop: chain must be an array of objects")

    chain: list[ChainEntry] = []
    for idx, raw_entry in enumerate(raw_chain, 1):
        if not isinstance(raw_entry, dict):
            raise ValueError(f"mcloop: chain entry {idx} must be an object")
        enabled = raw_entry.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ValueError(f"mcloop: chain entry {idx} enabled must be a bool")
        entry_cli = raw_entry.get("cli")
        if entry_cli not in {"claude", "codex"}:
            raise ValueError(f"mcloop: chain entry {idx} cli must be one of 'claude' or 'codex'")
        entry_model = raw_entry.get("model")
        if not isinstance(entry_model, str) or not entry_model:
            raise ValueError(f"mcloop: chain entry {idx} model must be a non-empty string")
        entry_executor = raw_entry.get("executor")
        if entry_executor is not None and not isinstance(entry_executor, dict):
            raise ValueError(f"mcloop: chain entry {idx} executor must be an object")
        comment = raw_entry.get("comment", "")
        if comment is not None and not isinstance(comment, str):
            raise ValueError(f"mcloop: chain entry {idx} comment must be a string")
        if enabled:
            chain.append(
                ChainEntry(
                    cli=entry_cli,
                    model=entry_model,
                    executor=dict(entry_executor) if entry_executor is not None else None,
                    enabled=enabled,
                    comment=comment or "",
                )
            )

    if not chain:
        raise ValueError(
            "mcloop: chain has no enabled tiers; enable at least one or remove "
            "the chain key to use the legacy model/fallback_model defaults"
        )
    return chain


# Phrases the synthesizer commonly uses to author tasks that are
# read-only by design (capture a baseline, verify a property, record
# state without changing files). Such tasks legitimately produce no
# file changes and shouldn't be penalized when post-task checks fail
# for reasons orthogonal to the task itself (e.g., a Phase 0 task
# running before any tests exist). Match is case-insensitive substring;
# false positives are mostly benign because the post-task check has
# already failed, so the alternative path was a terminal failure
# anyway.
_READONLY_TASK_PHRASES: tuple[str, ...] = (
    "do not modify",
    "do not change",
    "do not edit",
    "without modifying",
    "without changing",
    "without editing",
    "read-only",
    "read only",
    "capture baseline",
    "capture pre-edit",
    "record exit code",
    "record stdout",
    "verify and record",
    "no file changes",
    "without making any changes",
)


def _enforce_canonical_inputs(plan_path: Path, bugs_path: Path) -> None:
    """Runtime-mutation preflight: the single canonical-plan entry gate.

    Runs once at ``run_loop`` entry, before every pre-loop mutation site:

      * the ``--retry`` ``clear_failed_markers`` calls
      * the ``--retry-task`` ``reset_task`` calls
      * the ``_check_interrupted`` skip / describe mutation
        (lifecycle.py)
      * the per-task ``check_off`` / ``fail`` saves in the loop

    ``plan_path`` (and only it) runs
    :func:`bob_tools.planfile.preflight_runtime_plan`: an already-canonical
    plan is left untouched; a cleanly-migratable legacy plan
    (no magic line, id-less tasks, gappy ordinals) is migrated ONCE to the
    constructed canonical form and written back (with a one-line notice) so
    every subsequent strict-canonical save in the loop succeeds; a corrupt
    plan (e.g. duplicate task ids) raises
    :class:`bob_tools.planfile.PlanPreflightError`.

    ``bugs_path`` is a loose bug queue, NOT a canonical plan, and must stay
    out of the canonical pipeline: its writes deliberately drop the magic
    line (``magic=False``) and allow id-less entries, so a canonical
    preflight would both crash on a legitimate id-less entry (the magic
    line force-enables strict parsing) and — worse — re-stamp the magic
    line and T-ids via the migration path on every startup, oscillating
    against the loose write path forever. Instead, if it exists, it gets a
    TOLERANT corruption check: :func:`mcloop._planfile_compat.parse` (the
    magic-blanking bug-queue reader) still raises
    :class:`PlanSyntaxError` on genuine structural corruption (duplicate
    Bugs sections, duplicate H1s, duplicate stage ordinals), which the
    top-level ``main()`` handler reports as parser corruption (exit code
    2). No migration, no rewrite, no stamp. The loop creates ``bugs_path``
    later with a plain ``## Bugs`` header on first run.

    ``PlanPreflightError`` (and the legacy ``PlanNotCanonicalError``) are
    caught by the top-level ``main()`` handler and translated to exit code 3
    (distinct from 1 = terminal failure, 2 = parser corruption, 5 =
    Plan-Ledger pause).
    """
    if plan_path.exists():
        preflight_runtime_plan(
            plan_path,
            notice=lambda message: print(formatting.system_msg(f"mcloop: {message}"), flush=True),
            label=plan_path.name,
        )
    if bugs_path.exists():
        # Tolerant read only; PlanSyntaxError propagates to the
        # parser-corruption handler (exit 2). Never canonical-preflight
        # the loose queue.
        parse(bugs_path)


def check_off(path, task, *, reason="derived parent or verified check"):
    work = display.candidate()
    if not work:
        return _check_off(path, task)
    if id(task) in work.ticked:
        del work.ticked[id(task)]
        return
    work.complete(f"Confirm: {format_task_id(task)}{task.text}", [task], path, reason=reason)
    work.deliver()


def _ensure_bugs_file(bugs_path: Path) -> None:
    """Create BUGS.md with an empty header if it does not exist."""
    if not bugs_path.exists():
        bugs_path.write_text("## Bugs\n\n")


def _next_plan_phase_name(tasks: list[Task]) -> str | None:
    """Return the stage name for the next plan task, or None when complete."""
    task = find_next(tasks)
    if task is None or task.stage == "Bugs":
        return None
    return task.stage


def _is_readonly_task(task_text: str) -> bool:
    """Identify tasks that can finish without changes but supply no proof."""
    text = task_text.lower()
    return any(phrase in text for phrase in _READONLY_TASK_PHRASES)


_CHECK_EVIDENCE_TERMS = (
    "cargo test",
    "go test",
    "mypy",
    "npm test",
    "pnpm test",
    "pyright",
    "pytest",
    "ruff",
    "swift test",
    "xcodebuild",
)

_VERIFICATION_TASK_TERMS = (
    "all green",
    "checks",
    "confirm",
    "gate",
    "full suite",
    "full test suite",
    "run the suite",
    "test suite",
    "verify",
    "verification",
)


def _is_zero_diff_check_task(task_text: str) -> bool:
    """Return True when a no-diff task is asking mcloop to verify checks.

    This is intentionally narrower than "mentions tests": implementation tasks
    often mention tests as the desired result, and a no-diff implementation
    task must still fail. The classifier is for explicit gate/verification
    tasks where the deterministic acceptance signal is mcloop's own check
    runner, not the model's prose.
    """
    text = task_text.lower()
    has_verification_intent = any(term in text for term in _VERIFICATION_TASK_TERMS)
    has_check_target = any(term in text for term in _CHECK_EVIDENCE_TERMS) or any(
        phrase in text
        for phrase in (
            "all checks",
            "full suite",
            "full test suite",
            "quality gate",
            "run the suite",
            "test suite",
        )
    )
    return has_verification_intent and has_check_target


def _short_preflight_reason(exc: SubscriptionPreflightError) -> str:
    """Condense a preflight error into a single warning-line reason."""
    for raw_line in exc.output.splitlines():
        line = raw_line.strip()
        if line.lower().startswith(("error:", "api error:", "http ")):
            return line if len(line) <= 200 else line[:197] + "..."
    for raw_line in str(exc).splitlines():
        line = raw_line.strip()
        if line:
            return line if len(line) <= 200 else line[:197] + "..."
    return "preflight failed"


def _preflight_chain(chain: list[ChainEntry], project_dir: Path) -> list[ChainEntry]:
    """Probe each model tier and return only the ones that can start.

    ``run_task`` already performs the same subscription preflight immediately
    before launching a session. Probing once per configured tier at startup
    keeps a later fallback tier from turning a deterministic task verdict into
    a surprise auth/model crash.

    A tier that fails preflight is *demoted*, not fatal: it is dropped from the
    chain for this run and a one-line warning naming the tier and reason is
    printed. As long as at least one tier passes, the run proceeds on the
    survivors with their original order preserved. Only when *every* tier fails
    -- no usable tier exists -- is ``SubscriptionPreflightError`` raised, listing
    all tiers and their failure reasons. A transient quota/rate condition on one
    tier therefore never requires editing config to disable it.
    """
    import mcloop.runner as _runner

    usable: list[ChainEntry] = []
    failures: list[tuple[int, ChainEntry, SubscriptionPreflightError]] = []
    for idx, entry in enumerate(chain, 1):
        # ensure_subscription_preflight builds its own minimal probe command;
        # _prepare_session supplies the same routed env a real session would use.
        _cmd, env = _runner._prepare_session(
            entry.cli,
            "",
            model=entry.model,
            executor_override=entry.executor,
        )
        try:
            _runner.ensure_subscription_preflight(
                cli=entry.cli,
                model=entry.model,
                env=env,
                cwd=project_dir,
            )
        except SubscriptionPreflightError as exc:
            failures.append((idx, entry, exc))
            print(
                f"Skipping chain tier {idx} ({entry.cli}/{entry.model}): "
                f"preflight failed, {_short_preflight_reason(exc)}"
            )
            continue
        usable.append(entry)

    if not usable:
        details = "\n".join(
            f"Model chain tier {idx} ({entry.cli}/{entry.model}) is unusable.\n{exc}"
            for idx, entry, exc in failures
        )
        combined_output = "\n".join(exc.output for _, _, exc in failures if exc.output)
        # Hard stop: every tier failed. Mirror the raised error to Telegram so
        # an unattended operator learns the run aborted without watching stderr.
        notify(
            "mcloop: all model chain tiers failed preflight ("
            + ", ".join(f"{entry.cli}/{entry.model}" for _, entry, _ in failures)
            + "); aborting run.",
            level="error",
        )
        raise SubscriptionPreflightError(
            "No usable model chain tier: every configured tier failed preflight.\n" + details,
            combined_output,
        )

    # Demotion: at least one tier survives. Echo each skipped tier to Telegram
    # (the inline prints above already covered the console) naming the survivors
    # the run will use instead, so a skipped tier is never silent off-console.
    if failures:
        survivors = ", ".join(entry.model or entry.cli for entry in usable)
        for idx, entry, err in failures:
            notify(
                f"mcloop: skipping model tier {idx} ({entry.cli}/{entry.model}), "
                f"preflight failed: {_short_preflight_reason(err)}. "
                f"Running on: {survivors}.",
                level="warning",
            )
    return usable


# Exit codes meaning "the loop or orchestra killed this session itself"
# (wall-clock, idle, stall). Never limit-classify these: the session did
# not end because a provider rejected it, whatever its transcript says.
_KILL_SENTINELS = (TIMEOUT_EXIT_CODE, IDLE_EXIT_CODE, STALL_EXIT_CODE, PERMISSION_EXIT_CODE)

# Runaway backstop shared by both limited-retry loops (batch and
# single-chain poll): a genuine 5-hour cap at 10-minute cooldowns is
# ~30 cycles, so 50 never interrupts a real wait, but a session
# misclassified as limited consumes no attempt and would otherwise
# cycle forever.
_MAX_LIMITED_CYCLES = 50


def _gate_failure_signature(command: str, output: str) -> tuple[str, str]:
    """Fingerprint a check failure for the circuit breaker.

    Returns ``(command_head, content_digest)``:

    * ``command_head`` is the tool actually failing (basename of the
      executable, or the module for ``python -m <mod>`` forms, or the
      whole pseudo-command for parenthesized gates like
      ``(gate: unaccounted behavioral change)``). Scoped commands embed
      per-attempt absolute file paths; comparing raw command strings
      made every attempt look "different" and the breaker never fired.
    * ``content_digest`` hashes the failure tail with digits stripped
      (durations, counts, seeds) and lines deduped+sorted (test-order
      randomization). Identical gate output across attempts -> same
      digest -> the counter accumulates; a progressing task (different
      failures each attempt) -> different digest -> reset.
    """
    if command.startswith("("):
        head = command
    else:
        try:
            parts = shlex.split(command)
        except ValueError:
            parts = command.split()
        head = Path(parts[0]).name if parts else command.strip()
        if head.startswith("python") and len(parts) >= 3 and parts[1] == "-m":
            head = parts[2]
    tail_lines = _tail(output, 30).splitlines()

    def _norm(line: str) -> str:
        # Strip run-to-run noise so an IDENTICAL logical failure hashes
        # identically across attempts: hex object addresses
        # (<Widget object at 0x7f8a2b...>), temp paths whose mkdtemp
        # suffix is letters (digit-stripping alone missed them), then
        # bare digit runs (durations, counts, seeds).
        line = re.sub(r"0[xX][0-9a-fA-F]+", "0x#", line.strip())
        line = re.sub(r"(?:/tmp|/private/tmp|/var/folders)/\S+", "<tmp>", line)
        return re.sub(r"\d+", "#", line)

    normalized = sorted({_norm(line) for line in tail_lines if line.strip()})
    digest = hashlib.sha1("\n".join(normalized).encode("utf-8", "replace")).hexdigest()[:12]
    return (head, digest)


def _notify_model_switch(
    from_model: str | None,
    to_model: str | None,
    reason: str,
    task_label: str = "",
) -> None:
    """Announce an actual model substitution on both console and Telegram.

    Centralising both surfaces here keeps the console line and the Telegram
    message from drifting: every mid-run tier change goes through this one
    helper. ``notify`` no-ops gracefully when Telegram is unconfigured, so this
    adds no new failure mode. Callers must invoke this only when the active
    model genuinely changes (not on every retry of the same model).
    """
    from_name = from_model or "?"
    to_name = to_model or "?"
    detail = f" ({reason})" if reason else ""
    suffix = f" Task {task_label} continues on {to_name}." if task_label else ""
    message = f"mcloop: switched {from_name} → {to_name}{detail}.{suffix}"
    print(formatting.system_msg(message), flush=True)
    notify(message, level="warning")


def main() -> None:
    from orchestra.billing import BillingError, cli_billing

    try:
        with cli_billing():
            _cli_main()
    except BillingError as exc:
        raise SystemExit(str(exc)) from exc


def _cli_main() -> None:
    import atexit
    import traceback

    import mcloop.runner as _runner
    from mcloop.ledger_pause import HardStop

    register_atexit_cleanup()
    atexit.register(_terminate_reviewers)

    register_signal_handlers(_runner, cleanup_callback=_terminate_reviewers)
    try:
        try:
            _main()
        except StateError as exc:
            print(f"\nmcloop: {exc}", file=sys.stderr)
            sys.exit(6)
        except HardStop as exc:
            # Plan Ledger Slice D: a threshold crossing that warrants
            # auto-reauthor either could not run (reauthor_unavailable),
            # produced an invalid plan (lineage_invalid), or otherwise
            # failed (reauthor_failed); OR auto_reauthor is disabled and
            # a manual pause is required (manual_pause). Exit code 5 is
            # reserved for this class of pause per the Slice D design.
            print(
                f"\nmcloop: Plan Ledger paused the run (reason={exc.reason})",
                file=sys.stderr,
            )
            print(f"  detail: {exc.detail}", file=sys.stderr)
            sys.exit(5)
        except PlanCorruptionError as exc:
            # The user shouldn't see a Python traceback for an expected
            # condition like a malformed PLAN.md. Print the error message
            # cleanly; write the full traceback to a log file for debugging.
            print(f"\nmcloop: {exc}\n", file=sys.stderr)
            try:
                log_dir = Path.cwd() / ".mcloop"
                log_dir.mkdir(exist_ok=True)
                log_path = log_dir / "last_error.log"
                log_path.write_text(
                    f"PlanCorruptionError\n\n{exc}\n\nTraceback:\n"
                    + "".join(traceback.format_exception(exc))
                )
                print(f"Full traceback logged to {log_path}", file=sys.stderr)
            except OSError:
                pass  # Logging is best-effort; never let it mask the real error.
            sys.exit(2)
        except (PlanNotCanonicalError, PlanPreflightError) as exc:
            # B3 increment 3 + runtime preflight: the canonical-plan
            # precondition gate rejected the input. Exit code 3 is
            # reserved for this class so callers (CI, scripts) can
            # distinguish "PLAN.md not migrated yet / corrupt" from a
            # generic run failure (1), a parser corruption (2), or a
            # Plan-Ledger pause (5). PlanPreflightError carries the
            # constructed-validator messages naming what to fix by hand.
            print(f"\n!!! {exc}\n", file=sys.stderr)
            sys.exit(3)
        except SubscriptionPreflightError as exc:
            print(f"\n!!! {exc}\n", file=sys.stderr)
            sys.exit(exc.exit_code)
        except UnicodeDecodeError as exc:
            # A non-UTF-8 PLAN.md / BUGS.md read anywhere in startup
            # (fileio.load, the compat parse, the canonical gate) is an
            # expected user-input condition, not an internal bug: name
            # the problem and exit like the other plan-input rejects
            # instead of dumping a raw traceback. bob-plan's CLI got
            # the same treatment; this covers mcloop's own read paths.
            print(
                f"\n!!! plan input is not valid UTF-8: {exc}\n"
                "    Re-encode PLAN.md / BUGS.md as UTF-8 and re-run.\n",
                file=sys.stderr,
            )
            sys.exit(2)
    finally:
        try:
            shutdown_lifecycle()
        finally:
            _terminate_reviewers()
            atexit.unregister(_terminate_reviewers)


def _main() -> None:
    args = _parse_args()
    checklist_path = Path(args.file).resolve()

    if args.command == "revise-plan":
        from mcloop.plan_revision import revision_command

        revision_command(checklist_path, args.candidate, args.apply_revision)
        return

    if args.command == "recover":
        recovery_command(
            checklist_path.parent,
            identity=args.acknowledge,
            reason=args.reason,
        )
        return

    # The wrap subcommand works on any project directory — it does not
    # need a checklist file because it detects the language from file
    # extensions and build system files.
    if args.command == "wrap":
        _cmd_wrap(checklist_path.parent)
        return

    if args.command == "install":
        _cmd_install(checklist_path.parent, dry_run=args.dry_run)
        return

    if args.command == "uninstall":
        _cmd_uninstall(checklist_path.parent, dry_run=args.dry_run)
        return

    if args.command == "idea":
        _cmd_idea(checklist_path.parent, args.text)
        return

    if args.command == "ack-orchestra-override":
        _cmd_ack_orchestra_override(checklist_path.parent)
        return

    if args.command == "verify":
        _cmd_verify(checklist_path.parent)
        return

    if args.command == "waive":
        _cmd_waive(
            checklist_path.parent,
            changed_input=args.waive_input,
            reason=args.waive_reason,
        )
        return

    if args.command == "maintain":
        run_owned_command(
            checklist_path,
            _cmd_maintain,
            checklist_path.parent,
            cli=args.cli,
            model=args.model,
            stop_after_one=args.stop_after_one,
        )
        return

    if not checklist_path.exists():
        print(f"Checklist not found: {checklist_path}", file=sys.stderr)
        sys.exit(1)

    if args.command == "sync":
        _cmd_sync(checklist_path, dry_run=args.dry_run)
        return

    if args.command == "audit":
        run_owned_command(checklist_path, _cmd_audit, checklist_path, model=args.model)
        return

    if args.command == "investigate":
        run_owned_command(checklist_path, _cmd_investigate, args, checklist_path)
        return

    if args.dry_run:
        _dry_run(parse(checklist_path))
        return

    config = _load_mcloop_config()
    try:
        chain = resolve_chain(config, args)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)

    result = _run_cli_loop(
        checklist_path,
        max_retries=args.max_retries,
        cli=chain[0].cli,
        chain=chain,
        no_audit=args.no_audit,
        allowed_tools=INVESTIGATION_TOOLS if args.allow_web_tools else None,
        enable_reviewer=args.reviewer,
        stop_after_stage=args.stop_after_stage,
        stop_after_one=args.stop_after_one,
        task_timeout=args.timeout,
        retry=args.retry,
        retry_tasks=getattr(args, "retry_task", None),
        no_plan_ledger=getattr(args, "no_plan_ledger", False),
        no_auto_reauthor=getattr(args, "no_auto_reauthor", False),
    )
    if not result.ok:
        sys.exit(1)


def _select_alert_task(task: Task) -> None:
    _lifecycle._current_task_id = task.task_id or ""
    if display.operator:
        display.operator.publish(activeTask=_lifecycle._current_task_id)


def _run_cli_loop(checklist_path: Path, **options) -> RunStatus:
    """Only report the terminal outcome, after retries and cleanup."""
    from mcloop.ledger_pause import HardStop

    root = str(checklist_path.resolve().parent)
    token = collect_errors.set(True)
    try:
        result = run_loop(checklist_path, **options)
    except HardStop:
        raise
    except (Exception, SystemExit) as exc:
        if not isinstance(exc, SystemExit) or exc.code not in (None, 0, 130):
            send_stop(
                root, _lifecycle._current_task_id, stop_reason("failed", str(exc)), desktop=False
            )
        raise
    finally:
        collect_errors.reset(token)
    if result.status == "failure":
        send_stop(
            root, _lifecycle._current_task_id, stop_reason("failed", result.detail), desktop=False
        )
    return result


def _editor_context(ctx: SessionContext, label: str) -> str:
    """Consume a desktop correction only when preparing a real editing attempt."""
    from mcloop import display

    if display.operator:
        note = display.operator.editor_note(label)
        if note:
            ctx.add_user_input(note)
    return ctx.text()


def _run_batch(
    batch_children: list[Task],
    tasks: list[Task],
    checklist_path: Path,
    project_dir: Path,
    log_dir: Path,
    description: str,
    first_label: str,
    ctx: SessionContext,
    rate_state: RateLimitState,
    cli: str,
    current_model: str | None,
    max_retries: int,
    project_checks: list[str],
    allowed_tools: str | None,
    run_start: float,
    completed: list[str],
    notes_snapshot: tuple[str, int] | None,
    reviewer_config: dict | None = None,
    commit_hashes: list[str] | None = None,
    prior_errors: str = "",
    task_timeout: int | None = None,
    task_review_policy: ReviewPolicy | None = None,
) -> tuple[str, str]:
    """Run multiple subtasks in a single session.

    Combines the text of all batch_children into a single prompt
    with numbered steps. On success (checks pass), checks off all
    children. On failure, returns ("failed", error_tail) so the
    caller can retry the batch with the error as prior_errors.

    A rate/session limit is not a failure: it returns ("limited",
    output_tail) so the caller retries without consuming an attempt
    and handles fallback-model fallover itself.

    Returns ("success", ""), ("failed", error_tail), or
    ("limited", output_tail).
    """
    require_reconciled(project_dir, allow_active_run=True)
    n = len(batch_children)
    labels = []
    for child in batch_children:
        labels.append(_task_label(tasks, child))

    label_range = f"{labels[0]}-{labels[-1]}"
    print(
        formatting.system_msg(f"Batching {n} subtasks ({label_range})"),
        flush=True,
    )

    # Build combined prompt
    steps = []
    for i, child in enumerate(batch_children, 1):
        steps.append(f"{i}. {format_task_id(child)}{child.text}")
    combined_text = "Do all of the following in order:\n" + "\n".join(steps)

    active_cli = get_available_cli(rate_state, enabled_clis=(cli,))
    if active_cli is None:
        active_cli = wait_for_reset(rate_state, notify, enabled_clis=(cli,))

    parent_label = first_label.rsplit(".", 1)[0] if "." in first_label else first_label
    ctx.update_group(parent_label, True)

    _checkpoint(
        project_dir,
        next_task=f"{label_range}) [BATCH] {n} subtasks",
    )
    pre_batch_modified, pre_batch_untracked = _snapshot_worktree(project_dir)
    review_policy = task_review_policy or load_policy(project_dir)
    saved_review = review_resume.load(project_dir, review_policy, combined_text)
    resumed_review = saved_review is not None
    batch_baseline = saved_review[0] if saved_review else _get_git_hash(project_dir)
    evidence_instruction = (
        "" if saved_review else prepare_evidence(project_dir, review_policy, combined_text)
    )
    print(
        formatting.task_header(
            label_range,
            f"[BATCH] {n} subtasks",
            active_cli,
        ),
        flush=True,
    )
    for step in steps:
        print(f"  {step}", flush=True)

    _lifecycle._current_phase = "task"
    _lifecycle._current_task_label = label_range
    _lifecycle._current_task_text = f"[BATCH] {n} subtasks"
    # A batch covers multiple children, no single canonical task id;
    # leave the interrupt-state task_id empty for batches. The label_range
    # ("first-last") identifies the batch in the interrupt prompt.
    _lifecycle._current_task_id = ""
    _lifecycle._phase_start_time = time.monotonic()

    # Collect eliminated from all children and parent
    all_eliminated: list[str] = []
    for child in batch_children:
        all_eliminated.extend(get_eliminated(tasks, child))
    # Deduplicate while preserving order
    seen: set[str] = set()
    eliminated: list[str] = []
    for e in all_eliminated:
        if e not in seen:
            seen.add(e)
            eliminated.append(e)

    task_start = time.monotonic()
    execution_event(
        project_dir,
        "batch_attempt_started",
        task_ids=[child.task_id or "" for child in batch_children],
    )
    if saved_review is not None:
        _, current_model, result = saved_review
        print(
            formatting.system_msg(
                "Resuming batch requirement review; completed editing is preserved."
            ),
            flush=True,
        )
    else:
        result = run_task(
            combined_text,
            active_cli,
            project_dir,
            log_dir,
            description,
            task_label=label_range,
            model=current_model,
            prior_errors=prior_errors,
            session_context=_editor_context(ctx, label_range) + evidence_instruction,
            check_commands=project_checks,
            allowed_tools=allowed_tools,
            eliminated=eliminated,
            timeout=task_timeout or DEFAULT_TASK_TIMEOUT,
        )
    # A rate/session limit mid-batch must not read as an ordinary failure.
    # Mark the CLI limited and surface the event; returning "limited" tells
    # the batch retry loop this was noise, not a merit failure, so it must
    # NOT consume a retry attempt or feed the limit text back as prior
    # errors. Re-entering _run_batch waits out the limit via the
    # top-of-function get_available_cli / wait_for_reset before retrying.
    #
    # Classification is deliberately narrow. The limit detectors
    # substring-match, and a batch working on rate-limit-related code (a
    # BUGS.md task about 429 handling) legitimately has limit vocabulary
    # in its transcript. Two guards keep that from being read as a limit:
    # a timeout, idle-kill, or stall exit is never a limit (those
    # sentinels mean the loop or orchestra killed the session itself),
    # and only the transcript TAIL is scanned -- a genuine CLI limit
    # error terminates the session and is the last thing it prints,
    # while an incidental mention sits mid-transcript. Without these, a
    # misclassified session looped forever: no attempt consumed, no
    # bound, edits laundered.
    limit_scan = _tail(result.output, 15)
    hit_limit = result.exit_code not in _KILL_SENTINELS and (
        is_session_limited(limit_scan, result.exit_code)
        or is_rate_limited(limit_scan, result.exit_code)
    )
    if hit_limit:
        rate_state.mark_limited(active_cli, cooldown=SESSION_LIMIT_POLL)
        limit_msg = f"Batch: {active_cli} rate/session-limited; waiting for reset before retry."
        print(formatting.system_msg(limit_msg), flush=True)
        notify(limit_msg, level="warning")
        # The session may have made partial edits before hitting the
        # limit. Roll them back NOW: the retry loop re-snapshots the
        # worktree on re-entry, so anything left here would be absorbed
        # into the next attempt's "pre-batch" baseline -- permanently
        # shielded from rollback and eventually committed as if it were
        # reviewed work.
        _rollback_batch_changes(project_dir, pre_batch_modified, pre_batch_untracked)
        return "limited", _tail(result.output, 50)

    if not result.success:
        elapsed = _format_elapsed(time.monotonic() - task_start)
        print(
            formatting.error_msg(f"Batch session failed ({elapsed})"),
            flush=True,
        )
        # Same laundering hazard as the limited path: each batch attempt
        # starts from a clean slate (the checks-failed path below has
        # always rolled back), so a failed session's partial edits must
        # not survive into the next attempt's baseline either.
        _rollback_batch_changes(project_dir, pre_batch_modified, pre_batch_untracked)
        return "failed", _tail(result.output, 50)

    if not resumed_review and not _has_meaningful_changes(project_dir):
        # A batch is implementation work. A globally green suite is not
        # acceptance evidence that the batch's required work or tests
        # came into existence.
        print(
            formatting.error_msg("Batch produced no changes and no acceptance evidence"),
            flush=True,
        )
        return "failed", "Batch produced no file changes and no acceptance evidence"

    review_resume.save(
        project_dir, review_policy, combined_text, batch_baseline, current_model, result
    )
    _lifecycle._current_phase = "checks"
    # Scope autofix to the session's own edits; an unscoped run would
    # fold pre-existing unrelated formatting drift into this batch's
    # commit.
    run_autofix(project_dir, changed_files=_changed_files(project_dir))
    changed_files = _changed_files(project_dir)
    if resumed_review:
        changed_files = sorted(
            set(changed_files) | set(_committed_files_since(project_dir, batch_baseline))
        )
    if not changed_files and _has_uncommitted_changes(project_dir):
        print(
            formatting.error_msg("Batch: autofix modified metadata-only files"),
            flush=True,
        )
        return "failed", "Autofix modified metadata-only files"
    pre_check_status = _worktree_status(project_dir)
    check_result = review_resume.checked_stage(
        project_dir,
        review_policy,
        combined_text,
        "batch-checks:" + repr(project_checks),
        lambda: run_checks(project_dir, changed_files=changed_files),
    )
    if not check_result.passed:
        # Try salvage: if ruff's only complaints are minor style codes
        # (E501 line too long, etc.), suppress those specific lines
        # via a per-line suppression comment and re-run once. This
        # prevents a 14-minute batch from being thrown away for one
        # unbreakable long string.
        salvaged, patched = try_salvage_style_failures(
            project_dir,
            check_result.output,
        )
        if salvaged:
            print(
                formatting.system_msg("Salvaged minor style failures in: " + ", ".join(patched)),
                flush=True,
            )
            # Add patched files to the pre-batch snapshot so the
            # rollback path below does NOT revert them. Salvage
            # patches are deliberate fixes that must survive retries.
            pre_batch_modified = list(pre_batch_modified) + list(patched)
            # Refresh changed_files since we just edited more files.
            changed_files = _changed_files(project_dir)
            pre_check_status = _worktree_status(project_dir)
            check_result = run_checks(
                project_dir,
                changed_files=changed_files,
            )
    check_result = require_executed(check_result)
    if check_result.passed:
        post = set(_worktree_status(project_dir).splitlines())
        pre = set(pre_check_status.splitlines()) if pre_check_status else set()
        if post != pre:
            print(
                formatting.error_msg("Batch: checker introduced uncommitted changes"),
                flush=True,
            )
            return "failed", "Checker introduced uncommitted changes"
        if review_policy.enabled:
            review_resume.save(
                project_dir, review_policy, combined_text, batch_baseline, current_model, result
            )
        review = review_task(
            project_dir,
            review_policy,
            combined_text,
            batch_baseline,
            current_model,
            checks=check_result,
        )
        if not review.passed:
            print(formatting.error_msg(review.output + "\n" + review.receipt), flush=True)
            timing.report()
            if review.blocked and review.failure_kind != "evidence":
                return "review_pending", review.output
            if review_policy.enabled:
                review_resume.clear(project_dir, combined_text)
            return "review_blocked", review.output
        timing.report()
        completion = Completion.begin(
            project_dir,
            checklist_path,
            batch_children,
            command=str(check_result.command),
            output=str(check_result.output),
            baseline=batch_baseline,
        )
        try:
            batch_hash = _commit(
                project_dir,
                f"[BATCH] {label_range}: {n} subtasks",
            )
        except RuntimeError as exc:
            print(
                formatting.error_msg(str(exc)),
                flush=True,
            )
            completion.record_error(str(exc))
            raise RecoveryRequired(
                f"Batch commit outcome requires reconciliation: {exc}. Run `mcloop recover`."
            ) from exc
        completion.advance("commit_returned", commit_hash=batch_hash)
        if batch_hash and commit_hashes is not None:
            commit_hashes.append(batch_hash)
        handle_sync(project_dir, batch_hash or "", task_label=first_label)
        if reviewer_config:
            _spawn_reviewer(project_dir, reviewer_config)
        _maybe_auto_wrap(project_dir)
        _reinject_wrappers(project_dir)
        for child in batch_children:
            check_off(checklist_path, child)
            lbl = _task_label(tasks, child)
            completed.append(f"{lbl}) {format_task_id(child)}{child.text}")
        completion.advance("plan_updated", plan_after=checklist_path.read_text())
        completion.advance("settled", ledger="not emitted by batch path")
        elapsed = _format_elapsed(time.monotonic() - task_start)
        print(
            formatting.task_complete(label_range, elapsed),
            flush=True,
        )
        ctx.add(
            label_range,
            combined_text,
            elapsed,
            result.output,
            changed_files=changed_files,
        )
        return "success", ""

    print(
        formatting.error_msg(f"Batch checks failed: {check_result.command}"),
        flush=True,
    )
    _check_tail = _tail(check_result.output, 50)
    _batch_error = f"Command: {check_result.command}\n{_check_tail}"
    # Discard uncommitted changes from the failed batch, preserving
    # files that were dirty before the batch started.
    if review_policy.enabled:
        review_resume.clear(project_dir, combined_text)
    _rollback_batch_changes(project_dir, pre_batch_modified, pre_batch_untracked)
    return "failed", _batch_error


def _build_and_write_summary(
    project_dir: Path,
    run_start_iso: str,
    elapsed_seconds: float,
    mode: str,
    task_entries: list[TaskEntry],
    check_entries: list[CheckEntry],
    commit_hashes: list[str],
    terminal_status: str,
    failure_detail: str = "",
    stop_reason: str = "",
    stuck: list[str] | None = None,
    full_suite_passed: bool | None = None,
    build_passed: bool | None = None,
    audit_result: str | None = None,
) -> Path | None:
    """Build a RunSummary and write it. Returns the file path, or None on error."""
    # Every call site is the run's terminal summary write (each returns
    # right after). Once it runs, the signal handler must not overwrite
    # the result with an "interrupted" summary, so drop the hook first.
    set_interrupt_summary_writer(None)
    summary = RunSummary(
        run_start=run_start_iso,
        run_end=_iso_now(),
        elapsed_seconds=round(elapsed_seconds, 2),
        mode=mode,
        tasks=list(task_entries),
        checks=list(check_entries),
        full_suite_passed=full_suite_passed,
        build_passed=build_passed,
        audit_result=audit_result,
        terminal_status=terminal_status,
        failure_detail=failure_detail,
        stop_reason=stop_reason,
        stuck=stuck or [],
        commit_hashes=list(commit_hashes),
    )
    try:
        return write_run_summary(project_dir, summary)
    except Exception as exc:
        # A stale latest.json silently poisons anything that gates on it
        # (e.g. the orchestra smoke-test procedure), so surface the failure
        # loudly while keeping the run alive.
        print(
            formatting.error_msg(
                f"Failed to write run summary (.mcloop/runs/latest.json may be stale): {exc}"
            ),
            flush=True,
        )
        try:
            notify(f"Run summary write failed: {exc}", level="error")
        except Exception:
            pass
        return None


def _reset_failed_tasks(
    task_ids: list[str],
    plan_path: Path,
    bugs_path: Path,
) -> tuple[list[str], list[str]]:
    """Reset each ``[!]``-failed task named by id back to pending.

    Searches BUGS.md before PLAN.md (the loop's task-selection priority) for a
    failed task whose ``task_id`` matches, and flips the first match to ``[ ]``
    via :func:`reset_task`. Returns ``(reset_ids, missing_ids)``: ids that were
    reset and ids with no matching failed task (already pending, completed, or
    absent). Duplicate ids in the request are de-duplicated.
    """
    reset_ids: list[str] = []
    missing_ids: list[str] = []
    seen: set[str] = set()
    for task_id in task_ids:
        if task_id in seen:
            continue
        seen.add(task_id)
        matched = False
        for path in (bugs_path, plan_path):
            if not path.exists():
                continue
            for task in _all_tasks(parse(path)):
                if task.failed and task.task_id == task_id:
                    reset_task(path, task)
                    reset_ids.append(task_id)
                    matched = True
                    break
            if matched:
                break
        if not matched:
            missing_ids.append(task_id)
    return reset_ids, missing_ids


@guarded_loop
def run_loop(
    checklist_path: Path,
    max_retries: int = 3,
    cli: str = "claude",
    model: str | None = None,
    fallback_model: str | None = None,
    chain: list[ChainEntry] | tuple[ChainEntry, ...] | None = None,
    no_audit: bool = False,
    allowed_tools: str | None = None,
    enable_reviewer: bool = False,
    stop_after_stage: bool = False,
    stop_after_one: bool = False,
    task_timeout: int | None = None,
    retry: bool = False,
    retry_tasks: list[str] | None = None,
    no_plan_ledger: bool = False,
    no_auto_reauthor: bool = False,
) -> RunStatus:
    """Run the main loop. Returns a RunStatus indicating outcome."""
    import mcloop.runner as _runner

    register_signal_handlers(_runner, cleanup_callback=_terminate_reviewers)

    run_start_iso = _iso_now()
    run_start_mono = time.monotonic()
    if chain is None:
        config = _load_mcloop_config()
        chain = _legacy_chain(
            cli=cli,
            model=model or config.get("model"),
            fallback_model=fallback_model or config.get("fallback_model"),
        )
    else:
        chain = list(chain)

    project_dir = checklist_path.parent
    try:
        task_review_policy = load_policy(project_dir)
    except (ValueError, OSError) as exc:
        message = f"Requirement review configuration: {exc}"
        print(formatting.error_msg(message), flush=True)
        return RunStatus("failure", detail=message)
    _lifecycle._project_dir = project_dir
    log_dir = project_dir / "logs"

    plan_path = checklist_path
    bugs_path = project_dir / "BUGS.md"

    # B3 increment 3: canonical-plan precondition gate. Runs before
    # parse_description, --retry's clear_failed_markers, and the interrupt
    # check. Raises PlanNotCanonicalError on non-canonical input; main()'s
    # handler translates that to exit 3.
    _enforce_canonical_inputs(plan_path, bugs_path)
    from mcloop.plan_revision import enforce_milestones

    enforce_milestones(plan_path)

    # Demote (drop) any tier that fails preflight; raises only when no tier is
    # usable. Recompute the chain-derived values from the surviving tiers so a
    # demoted primary does not leak into selection or rate-limit waits.
    chain = _preflight_chain(chain, project_dir)
    enabled_clis = _enabled_chain_clis(chain)
    primary_entry = chain[0]
    primary_model = primary_entry.model

    description = parse_description(plan_path)
    start_execution(plan_path)
    from mcloop import display

    display.enable_boundary_stop()

    # --retry: flip every [!] back to [ ] in the active files so
    # previously-failed tasks are eligible again this run. Runs before
    # the interrupt check so skipped tasks from a prior Ctrl-C also get reset.
    if retry:
        cleared_plan = clear_failed_markers(plan_path)
        cleared_bugs = clear_failed_markers(bugs_path)
        cleared_total = cleared_plan + cleared_bugs
        if cleared_total:
            print(
                formatting.system_msg(
                    f"--retry: reset {cleared_total} failed task marker"
                    f"{'s' if cleared_total != 1 else ''}"
                ),
                flush=True,
            )

    # --retry-task TASK_ID: reset only the named failed task(s) back to
    # pending, leaving every other [!] marker intact. This is the targeted
    # retry path for a single task whose blocking condition (a missing mapped
    # test, an absent waiver, a stale baseline) has since been cleared, so the
    # operator does not have to un-fail the whole plan with --retry. Runs in
    # the same window as --retry: after the canonical gate, before the
    # interrupt check.
    if retry_tasks:
        reset_ids, missing_ids = _reset_failed_tasks(retry_tasks, plan_path, bugs_path)
        if reset_ids:
            print(
                formatting.system_msg(
                    f"--retry-task: reset {len(reset_ids)} failed task"
                    f"{'s' if len(reset_ids) != 1 else ''} to pending"
                    f" ({', '.join(reset_ids)})"
                ),
                flush=True,
            )
        if missing_ids:
            print(
                formatting.system_msg(
                    f"--retry-task: no failed task found for {', '.join(missing_ids)}"
                ),
                flush=True,
            )

    # Check for interrupted state from a previous Ctrl-C. Pass active files in
    # priority order so bug tasks are marked in BUGS.md and plan tasks in PLAN.md.
    _interrupt_active_paths = [p for p in (bugs_path, plan_path) if p.exists()]
    interrupt_action = _check_interrupted(
        project_dir,
        checklist_path,
        active_paths=_interrupt_active_paths,
    )
    if interrupt_action == "quit":
        _build_and_write_summary(
            project_dir,
            run_start_iso,
            elapsed_seconds=time.monotonic() - run_start_mono,
            mode="plan",
            task_entries=[],
            check_entries=[],
            commit_hashes=[],
            terminal_status="interrupted",
            failure_detail="User quit at interrupt prompt",
        )
        return RunStatus("interrupted", detail="User quit at interrupt prompt")

    reconcile_pending(project_dir)

    rate_state = RateLimitState()
    # Track the model the operator was last told about so an *actual* tier
    # change is announced exactly once (console + Telegram), not on every
    # retry of the same model. Seeded with the starting tier so the run's
    # opening model is never reported as a "switch". ``pending_switch_reason``
    # carries why the previous tier was abandoned to the next transition.
    active_model_notified: str | None = primary_model
    pending_switch_reason = ""

    project_checks = get_check_commands(project_dir)

    # Warn loudly when installed hook scripts have drifted from the packaged
    # copies: a stale hook silently drops policy shipped in newer versions
    # (e.g. the test-routing deny) with no other signal.
    stale_hooks = check_hook_drift()
    if stale_hooks:
        print(formatting.error_msg(hook_drift_warning(stale_hooks)))

    _kill_orphan_sessions(project_dir)
    _ensure_git(project_dir)
    if not display.candidate():
        _checkpoint(project_dir, verbose=True)

        # Ensure the target project has a conftest.py guard that blocks
        # real claude/codex subprocess calls during pytest. Idempotent.
        if ensure_conftest_guard(project_dir):
            _stage_safe(project_dir)
            _checkpoint(project_dir)

        # Ensure pyproject.toml has pytest-xdist parallelism + a timeout so
        # the suite runs in seconds instead of minutes. Idempotent.
        if ensure_pytest_optimizations(project_dir):
            _stage_safe(project_dir)
            _checkpoint(project_dir)

        _push_or_die(project_dir)

    # Ensure BUGS.md exists before anything tries to write to it.
    _ensure_bugs_file(bugs_path)

    # Check for crash errors from previous runs
    diagnosed: list[bytes] = []
    if not _check_errors_json(project_dir, model=primary_model, diagnosed=diagnosed):
        _build_and_write_summary(
            project_dir,
            run_start_iso,
            elapsed_seconds=time.monotonic() - run_start_mono,
            mode="plan",
            task_entries=[],
            check_entries=[],
            commit_hashes=[],
            terminal_status="failure",
            failure_detail="Unresolved errors from previous run",
        )
        return RunStatus("failure", detail="Unresolved errors from previous run")

    # Reviewer integration: enabled by "enabled": true in config
    # OR by --reviewer flag on the command line
    reviewer_config = load_reviewer_config(str(project_dir), force=enable_reviewer)
    reviewer_status = format_reviewer_status(reviewer_config)
    if reviewer_status:
        print(
            formatting.system_msg(f"Reviewer: {reviewer_status}"),
            flush=True,
        )

    # Clean up review files from previous runs
    if reviewer_config:
        _cleanup_stale_reviews(project_dir)
    else:
        _purge_all_reviews(project_dir)

    # Clean up stale pending files from previous runs
    pending_dir = project_dir / ".mcloop" / "pending"
    if pending_dir.exists():
        for f in pending_dir.iterdir():
            if f.is_file():
                f.unlink(missing_ok=True)

    # ---- Plan Ledger Slice D: settings + storage + startup eval ----
    # Imported lazily so projects without bob_tools/duplo on the path
    # do not pay the import cost; the loader returns disabled
    # settings when ledger_dir is absent, so the runtime cost is
    # zero on Plan-Ledger-disabled projects.
    from mcloop.ledger_config import load_plan_ledger_settings
    from mcloop.ledger_emit import (
        TaskOutcome,
        emit_task_lifecycle_events,
        open_mcloop_storage,
        record_phase_id_fallback,
        resolve_phase_id,
    )
    from mcloop.ledger_pause import HardStop, auto_reauthor, evaluate_and_maybe_pause

    _pl_settings = load_plan_ledger_settings(
        project_dir=project_dir,
        plan_path=plan_path,
        cli_no_plan_ledger=no_plan_ledger,
        cli_no_auto_reauthor=no_auto_reauthor,
    )
    _pl_storage = None
    _pl_run_id: str | None = None
    if _pl_settings.enabled:
        print(
            formatting.system_msg(
                "Plan Ledger: enabled "
                f"(auto_reauthor={'on' if _pl_settings.auto_reauthor else 'off'},"
                f" ledger_dir={_pl_settings.ledger_dir})"
            ),
            flush=True,
        )
        _pl_storage = open_mcloop_storage(_pl_settings.ledger_dir)
        _pl_run_id = f"mcloop-{int(time.time())}"
        # One-shot startup eval: catches crossings introduced by
        # actors other than McLoop (Duplo writes, manual edits)
        # since the last McLoop run.
        startup_pause = evaluate_and_maybe_pause(
            storage=_pl_storage,
            run_id=_pl_run_id,
        )
        if startup_pause is not None:
            if _pl_settings.auto_reauthor:
                auto_reauthor(
                    decision=startup_pause,
                    plan_path=_pl_settings.plan_path,
                    ledger_dir=_pl_settings.ledger_dir,
                    project_dir=project_dir,
                )
            else:
                raise HardStop(
                    reason="manual_pause",
                    detail=(
                        "startup ledger evaluation surfaced crossing "
                        f"{startup_pause.crossing_event_id} "
                        f"(rule={startup_pause.rule_id}); auto_reauthor "
                        "is disabled for this run"
                    ),
                )

    # ---- Pre-flight: project dependencies declared but not installed ----
    # ensure_pytest_optimizations() above mutates pyproject.toml to add
    # pytest-xdist + pytest-timeout; declaring them does not install
    # them. If the project venv was provisioned earlier or by a run.sh
    # that fell back to a non-dev install, the first pytest invocation
    # later in the loop fails with "unrecognized arguments: -n" and
    # burns retries that cannot succeed (the venv contents do not
    # change between retries). Catch the mismatch here and fail fast.
    try:
        validate_project_dependencies(project_dir)
    except MissingDependenciesError as exc:
        print(formatting.system_msg(f"Pre-flight: {exc}"), flush=True)
        _build_and_write_summary(
            project_dir,
            run_start_iso,
            elapsed_seconds=time.monotonic() - run_start_mono,
            mode="plan",
            task_entries=[],
            check_entries=[],
            commit_hashes=[],
            terminal_status="failure",
            failure_detail=f"Missing project dependencies: {exc}",
        )
        return RunStatus("failure", detail=f"Missing project dependencies: {exc}")

    def _ledger_settle(task_label: str, outcome: TaskOutcome) -> list[str]:
        """Plan Ledger Slice D per-task settle hook.

        Emits lifecycle events, evaluates thresholds, and either
        auto-reauthors (refresh happens automatically at the next
        outer-loop iteration that re-parses PLAN.md) or raises
        HardStop with reason="manual_pause" when auto_reauthor is
        disabled.

        No-op on projects without Plan Ledger enabled.
        """
        if not _pl_settings.enabled or _pl_storage is None or _pl_run_id is None:
            return []
        resolution = resolve_phase_id(
            plan_path=_pl_settings.plan_path,
            task_label=task_label,
        )
        if resolution.source == "ordinal":
            record_phase_id_fallback(
                storage=_pl_storage,
                task_label=task_label,
                resolution=resolution,
                run_id=_pl_run_id,
            )
        event_ids = emit_task_lifecycle_events(
            storage=_pl_storage,
            task_label=task_label,
            phase_id=resolution.phase_id,
            outcome=outcome,
            project_dir=project_dir,
            run_id=_pl_run_id,
        )
        decision = evaluate_and_maybe_pause(
            storage=_pl_storage,
            run_id=_pl_run_id,
        )
        if decision is None:
            return event_ids
        if _pl_settings.auto_reauthor:
            auto_reauthor(
                decision=decision,
                plan_path=_pl_settings.plan_path,
                ledger_dir=_pl_settings.ledger_dir,
                project_dir=project_dir,
            )
            # Plan refreshed on disk by Slice C's reauthor. The
            # outer `while True:` re-parses bug_tasks and plan_tasks
            # at the top of every iteration, so the refreshed task
            # mapping is picked up automatically (Q3 mandatory
            # refresh contract).
            return event_ids
        raise HardStop(
            reason="manual_pause",
            detail=(
                f"crossing {decision.crossing_event_id} "
                f"(rule={decision.rule_id}, "
                f"action={decision.recommended_action}); "
                "auto_reauthor disabled for this run -- re-author "
                "manually with `duplo reauthor` or re-invoke without "
                "--no-auto-reauthor"
            ),
        )

    notes_snapshot = _snapshot_notes(project_dir)
    ctx = SessionContext()
    run_start = run_start_mono
    completed: list[str] = []
    task_entries: list[TaskEntry] = []
    check_entries: list[CheckEntry] = []
    commit_hashes: list[str] = []

    # KeyboardInterrupt never reaches this frame: lifecycle's signal
    # handler calls os._exit(130) directly. Register a writer with the
    # handler so an interrupted run still lands a run summary
    # (terminal_status "interrupted") in .mcloop/runs/latest.json.
    # _build_and_write_summary clears the hook when the run writes its
    # terminal summary through the normal exit paths.
    _run_mode = "plan"  # refined after bug-only detection below
    _interrupt_detail = ["Interrupted by signal"]
    _interrupt_stuck: list[str] = []

    def _write_interrupt_summary() -> None:
        _build_and_write_summary(
            project_dir,
            run_start_iso,
            elapsed_seconds=time.monotonic() - run_start_mono,
            mode=_run_mode,
            task_entries=task_entries,
            check_entries=check_entries,
            commit_hashes=commit_hashes,
            terminal_status="interrupted",
            failure_detail=_interrupt_detail[0],
            stuck=list(_interrupt_stuck),
        )

    set_interrupt_summary_writer(_write_interrupt_summary)
    failed_task: str | None = None
    failed_reason: str = ""
    terminal_failure: str | None = None  # Set by any fatal failure; gates success path
    stopped_early: str = ""  # "stage" or "one" when a stop flag caused the exit
    completed_stage: str = ""  # Set by phase transition when a phase completes
    batch_exhausted: set[str] = set()
    evidence = PhaseEvidence()
    current_model = primary_model

    for entry in chain:
        if entry.model:
            warn_unknown_model(entry.cli, entry.model)

    # Parse bugs and PLAN.md now so bug-only work can gate the early exit.
    _early_bug_tasks = parse(bugs_path) if bugs_path.exists() else []
    _early_plan_tasks = parse(plan_path) if plan_path.exists() else []
    _early_has_bugs = has_unchecked_bugs(_early_bug_tasks)
    _early_next_phase = _next_plan_phase_name(_early_plan_tasks)

    if (
        _early_next_phase is None
        and not _early_has_bugs
        and not any(t.failed for t in _all_tasks(_early_bug_tasks + _early_plan_tasks))
    ):
        # A failed final audit leaves every task checked. Resume it only
        # against the revision whose suite and build already passed.
        previous = project_dir / ".mcloop/runs/latest.json"
        try:
            last = json.loads(previous.read_text())
        except (OSError, ValueError):
            last = {}
        if (
            not no_audit
            and isinstance(last, dict)
            and last.get("audit_result") == "failed"
            and last.get("full_suite_passed") is True
            and last.get("build_passed") is True
            and isinstance(last.get("commit_hashes"), list)
            and last["commit_hashes"]
            and (head := _get_git_hash(project_dir))
            and last["commit_hashes"][-1] == head
        ):
            print(formatting.system_msg("Retrying failed final audit"), flush=True)
            commit_hashes.append(head)
        else:
            # All phases already complete and no bugs to work.
            total = time.monotonic() - run_start_mono
            _build_and_write_summary(
                project_dir,
                run_start_iso,
                elapsed_seconds=total,
                mode="plan",
                task_entries=[],
                check_entries=[],
                commit_hashes=[],
                terminal_status="success",
            )
            notify("All phases already complete")
            return RunStatus("success", detail="All phases already complete")

    # Bug-only mode: when BUGS.md has unchecked items, work only those
    # tasks. Do not fall through to feature tasks, do not start the
    # next stage, do not run the audit cycle.
    def _has_any_failed(task_list: list[Task]) -> Task | None:
        for t in task_list:
            if t.failed:
                return t
            found = _has_any_failed(t.children)
            if found:
                return found
        return None

    initial_bug_tasks = parse(bugs_path)
    initial_plan_tasks = parse(plan_path) if plan_path.exists() else []
    bug_only = has_unchecked_bugs(initial_bug_tasks)
    _run_mode = "bug-only" if bug_only else "plan"
    if bug_only:
        print(
            formatting.system_msg("Bug-only mode: fixing bugs before continuing"),
            flush=True,
        )
        if stop_after_stage:
            print(
                formatting.system_msg(
                    "Warning: --stop-after-stage ignored in bug-only mode (no stages)"
                ),
                flush=True,
            )
            stop_after_stage = False

    active_phase_name = _next_plan_phase_name(initial_plan_tasks)

    # Count remaining tasks for the startup notification
    remaining_count = count_unchecked(initial_bug_tasks) + count_unchecked(initial_plan_tasks)
    start_msg = f"Starting: {remaining_count} task(s) remaining"
    if active_phase_name:
        start_msg += f" in {active_phase_name}"
    if bug_only:
        start_msg = f"Starting: fixing bugs ({remaining_count} remaining)"
    notify(start_msg)
    print(
        formatting.system_msg(
            "Do not edit PLAN.md or BUGS.md while mcloop is running."
            " Kill mcloop first, make edits, then restart."
        ),
        flush=True,
    )

    while True:
        if candidate := display.candidate():
            candidate.check_review(settled=True)
        # A desktop stop is bound to this execution. Finish the current unit
        # (including its normal checks) and return before selecting another.
        if display.boundary_stop_requested():
            detail = "Stopped at a task boundary by request from Bob."
            print(formatting.system_msg(detail), flush=True)
            _build_and_write_summary(
                project_dir,
                run_start_iso,
                elapsed_seconds=time.monotonic() - run_start,
                mode=_run_mode,
                task_entries=task_entries,
                check_entries=check_entries,
                commit_hashes=commit_hashes,
                terminal_status="stopped",
                stop_reason="desktop_request",
            )
            return RunStatus("interrupted", detail=detail)

        # Check for completed reviews from background reviewer processes
        if reviewer_config:
            _collect_review_findings(project_dir, bugs_path, ctx)

        enforce_milestones(plan_path)

        # Parse both active plan-bearing files.
        bug_tasks = parse(bugs_path)
        plan_tasks = parse(plan_path) if plan_path.exists() else []

        # If any task has failed, stop the entire run.
        # A failed task is fatal: do not attempt other tasks.
        failed = _has_any_failed(bug_tasks) or _has_any_failed(plan_tasks)
        if failed:
            _select_alert_task(failed)
            notify(
                f"Fatal: previously failed task: {format_task_id(failed)}{failed.text}",
                level="error",
            )
            total = time.monotonic() - run_start
            _print_summary(
                completed,
                f"{format_task_id(failed)}{failed.text}",
                "Task failed in a prior attempt",
                bug_tasks + plan_tasks,
                total,
                project_dir,
                notes_snapshot,
            )
            _detail = f"Previously failed task: {failed.text}"
            _build_and_write_summary(
                project_dir,
                run_start_iso,
                elapsed_seconds=total,
                mode=_run_mode,
                task_entries=task_entries,
                check_entries=check_entries,
                commit_hashes=commit_hashes,
                terminal_status="failure",
                failure_detail=_detail,
            )
            return RunStatus("failure", detail=_detail)

        # Find next task: bugs have priority over plan tasks.
        task = find_next(bug_tasks)
        if task is not None:
            tasks = bug_tasks
            active_file = bugs_path
        else:
            next_plan_task = find_next(plan_tasks)
            next_phase = next_plan_task.stage if next_plan_task is not None else None
            phase_advanced = (
                not bug_only and active_phase_name is not None and next_phase != active_phase_name
            )
            if phase_advanced:
                task = None
            else:
                task = next_plan_task
                if task is not None:
                    tasks = plan_tasks
                    active_file = plan_path

        # The task gives a resumed review time to finish within this run.
        if task is not None and reviewer_config:
            _resume_skipped_review(project_dir, reviewer_config)

        # Phase boundary: the first incomplete PLAN.md phase advanced or ended.
        if task is None and not bug_only and active_phase_name is not None:
            if active_phase_name and not evidence.verified(
                active_phase_name, _all_tasks(plan_tasks)
            ):
                terminal_failure = (
                    f"Stage completion lacks executed acceptance evidence: {active_phase_name}"
                )
                print(
                    formatting.error_msg(terminal_failure),
                    flush=True,
                )
                notify(terminal_failure, level="error")
                break
            # Run full test suite at phase boundary
            print(
                formatting.system_msg("Running full test suite (phase boundary)..."),
                flush=True,
            )
            _full_suite_start = time.monotonic()
            full_check = run_checks(project_dir)
            _full_suite_elapsed = _format_elapsed(time.monotonic() - _full_suite_start)
            check_entries.append(
                CheckEntry(
                    command=full_check.command or "full-suite",
                    passed=full_check.passed,
                    elapsed=round(time.monotonic() - _full_suite_start, 2),
                )
            )
            if not full_check.passed:
                print(
                    formatting.error_msg(
                        f"Full suite failed at phase boundary: "
                        f"{full_check.command} [{_full_suite_elapsed}]"
                    ),
                    flush=True,
                )
                _print_error_tail(full_check.output)
                notify(
                    "Run ended with red repo: full suite failed"
                    f" at phase boundary ({full_check.command})",
                    level="error",
                )
                terminal_failure = f"Full suite failed at phase boundary: {full_check.command}"
                break
            print(
                formatting.system_msg(f"Full test suite passed [{_full_suite_elapsed}]"),
                flush=True,
            )
            build_result = _run_build(project_dir)
            if not build_result.passed:
                notify(
                    f"Build failed at phase boundary ({build_result.command})",
                    level="error",
                )
                terminal_failure = f"Build failed at phase boundary: {build_result.command}"
                break

            # Default behavior: advance and continue the outer loop, which
            # re-parses PLAN.md at the top of the next iteration and picks up
            # the next phase's tasks. ``--stop-after-stage`` overrides to break
            # at the boundary; ``next_phase is None`` means all phases are
            # complete and the post-loop audit/summary path runs.
            completed_phase = active_phase_name
            next_phase = _next_plan_phase_name(parse(plan_path))
            completed_stage = completed_phase
            if next_phase is None:
                break
            if stop_after_stage:
                stopped_early = "stage"
                active_phase_name = next_phase
                break
            active_phase_name = next_phase
            print(
                formatting.system_msg(f"Advancing to {next_phase}"),
                flush=True,
            )
            notify(f"Starting {next_phase}")
            continue

        if task is None:
            break

        # In bug-only mode, stop when no more bug tasks remain
        if bug_only and task.stage != "Bugs":
            break

        _select_alert_task(task)
        execution_event(
            project_dir,
            "task_selected",
            task_id=task.task_id or "",
            task_text=task.text,
            plan_path=str(active_file),
        )

        # Never check off the last outstanding item without proof. Otherwise
        # a restart (or --stop-after-one) could bypass the boundary entirely.
        needs_proof = (
            active_file == plan_path
            and bool(active_phase_name)
            and evidence.needs_proof(task, _all_tasks(tasks))
        )
        missing_proof = (
            f"Stage completion lacks executed acceptance evidence: {active_phase_name}. "
            "Add an explicit check or a [USER] verification in this phase."
        )
        # Planfile derives parent completion from children. An independent
        # assertion on a parent would silently disappear on the last child.
        ancestor: Task | None = task
        while ancestor is not None:
            if ancestor.children and (
                is_auto_task(ancestor)
                or is_user_task(ancestor)
                or any(key == "accept" for key, _ in ancestor.annotations)
            ):
                terminal_failure = (
                    f"Move the acceptance check on {format_task_id(ancestor)}"
                    "to its own child task before continuing."
                )
                print(formatting.error_msg(terminal_failure), flush=True)
                break
            ancestor = find_parent(tasks, ancestor)
        if terminal_failure:
            break
        if task.children and all(c.checked for c in task.children):
            if needs_proof:
                terminal_failure = missing_proof
                print(formatting.error_msg(terminal_failure), flush=True)
                break
            check_off(active_file, task)
            continue

        label = _task_label(tasks, task)

        # Handle [AUTO] tasks: automated observation
        if is_auto_task(task):
            has_subtasks = find_parent(tasks, task) is not None
            ctx.update_group(label, has_subtasks)
            action, args = parse_auto_task(task)
            response = _handle_auto_task(label, action, args, project_dir=project_dir)
            auto_verdict, reason = evaluate_auto(task, action, args, response)
            if auto_verdict is Verdict.OBSERVED and needs_proof:
                auto_verdict, reason = Verdict.UNAVAILABLE, missing_proof
            if auto_verdict in (Verdict.FAILED, Verdict.UNAVAILABLE):
                failed_task = f"{label}) {format_task_id(task)}{task.text}"
                failed_reason = reason
                terminal_failure = (
                    f"AUTO task failed: {format_task_id(task)}{task.text} "
                    f"({auto_verdict.name.lower()})" + (f" {reason}" if reason != response else "")
                )
                print(
                    formatting.error_msg(terminal_failure),
                    flush=True,
                )
                ctx.add(label, task.text, "0s", response)
                notify(f"[AUTO:{action}] failed: {args[:60]}", level="error")
                break
            check_off(active_file, task, reason=f"AUTO {action}: {auto_verdict.name} {reason}")
            if active_file == plan_path and auto_verdict is Verdict.PASSED:
                evidence.record(task)
            completed.append(f"{label}) {format_task_id(task)}{task.text}")
            ctx.add(label, task.text, "0s", response)
            notify(f"[AUTO:{action}] {args[:60]}")
            if stop_after_one:
                stopped_early = "one"
                break
            continue

        # Handle [USER] tasks: pause for human observation
        if is_user_task(task):
            _lifecycle._current_phase = "user_prompt"
            _lifecycle._current_task_label = label
            _lifecycle._current_task_text = task.text
            _lifecycle._current_task_id = task.task_id or ""
            _lifecycle._phase_start_time = time.monotonic()
            has_subtasks = find_parent(tasks, task) is not None
            ctx.update_group(label, has_subtasks)
            instructions = user_task_instructions(task)
            decision = None
            if display.operator:
                decision = display.operator.ask(
                    "observe", f"{label} · {instructions}", ["pass", "fail", "pending"]
                )
                response = decision["text"] if decision["choice"] != "pending" else ""
            else:
                response = _handle_user_task(label, instructions)
            if not response.strip():
                failed_task = f"{label}) {format_task_id(task)}{task.text}"
                failed_reason = "User observation and explicit approval are still required."
                terminal_failure = failed_reason
                print(
                    formatting.system_msg(
                        "USER task remains pending. Stopping before dependent work."
                    ),
                    flush=True,
                )
                break
            # Ask user whether the task passed
            try:
                if decision:
                    verdict = "yes" if decision["choice"] == "pass" else "no"
                else:
                    verdict = (
                        input("Did this task pass? [yes/no; Enter leaves pending] ")
                        .strip()
                        .lower()
                    )
            except (EOFError, KeyboardInterrupt):
                verdict = ""
            if verdict not in ("y", "yes", "n", "no"):
                failed_task = f"{label}) {format_task_id(task)}{task.text}"
                failed_reason = "User observation recorded; explicit approval is still required."
                terminal_failure = failed_reason
                ctx.add(label, task.text, "0s", response)
                print(
                    formatting.system_msg(
                        "USER task remains pending. Stopping before dependent work."
                    ),
                    flush=True,
                )
                break
            passed = verdict in ("y", "yes")
            if passed:
                check_off(active_file, task, reason="USER confirmed: yes")
                if active_file == plan_path and active_phase_name:
                    evidence.record(task)
                completed.append(f"{label}) {format_task_id(task)}{task.text}")
                ctx.add(label, task.text, "0s", response)
                notify(f"[USER] {instructions[:80]}")
                if stop_after_one:
                    stopped_early = "one"
                    break
            else:
                # User reported failure: file a bug from the observation
                # and leave the USER task unchecked for re-verification
                # after the bug is fixed. The observation is preserved
                # verbatim as a fenced block under the checkbox header so
                # multi-line context is not flattened or truncated.
                bug_header = (
                    f"- [ ] Fix issue reported during task {label} (see observation below):"
                )
                fenced_obs = "```\n" + response.rstrip("\n") + "\n```"
                _insert_bugs_section(bugs_path, [bug_header + "\n" + fenced_obs])
                print(
                    formatting.system_msg("Bug filed from user observation -> BUGS.md"),
                    flush=True,
                )
                failed_task = f"{label}) {format_task_id(task)}{task.text}"
                failed_reason = response
                terminal_failure = f"User verification failed: {format_task_id(task)}{task.text}"
                notify(
                    f"[USER] FAILED: {format_task_id(task)}{task.text[:60]}",
                    level="error",
                )
                break
            continue

        # A managed checkout has no interactive fallback. Check each task
        # before launching even a batch editor, including after scaffolding.
        if display.candidate():
            project_checks = get_check_commands(project_dir)
            if (
                not project_checks
                and not _is_readonly_task(task.text)
                and not any(key == "accept" for key, _ in task.annotations)
            ):
                terminal_failure = (
                    f"No executable check for {format_task_id(task)}{task.text}. "
                    "Add [accept: command-exit: COMMAND] to the task or configure "
                    "checks in mcloop.json. No editor was started for this task."
                )
                print(formatting.error_msg(terminal_failure), flush=True)
                break

        # Check for [BATCH] on the parent task.
        # If the parent is marked [BATCH], collect all batchable
        # siblings and combine them into a single session.
        # Skipped when config has "batch": false or --stop-after-one.
        parent = find_parent(tasks, task)
        batch_enabled = _load_mcloop_config().get("batch", True)
        parent_label = _task_label(tasks, parent) if parent else ""
        if (
            batch_enabled
            and not stop_after_one
            and parent is not None
            and is_batch_task(parent)
            and parent_label not in batch_exhausted
        ):
            batch_children = get_batch_children(parent)
            # A combined editor run cannot replace individual checks or
            # skip a nested group's remaining requirements.
            if len(batch_children) > 1 and not any(
                child.children or any(key == "accept" for key, _ in child.annotations)
                for child in batch_children
            ):
                batch_handled = "failed"
                batch_prior_errors = ""
                batch_model = current_model
                batch_attempt = 0
                batch_started = time.monotonic()
                timing.start_task()
                # Runaway backstop for the limited path. A genuine limit
                # legitimately cycles many times (a 5-hour cap at 10-min
                # cooldowns is ~30 cycles), so the bound is generous --
                # but it must exist: a session misclassified as limited
                # consumes no attempt, so without a ceiling the loop
                # retries forever, burning a full session per cycle.
                batch_limited_cycles = 0
                while batch_attempt < max_retries:
                    batch_attempt += 1
                    if batch_attempt > 1:
                        print(
                            formatting.system_msg(
                                f"Retrying batch with prior errors"
                                f" (attempt {batch_attempt}/{max_retries})"
                            ),
                            flush=True,
                        )
                    batch_handled, batch_detail = _run_batch(
                        batch_children,
                        tasks,
                        active_file,
                        project_dir,
                        log_dir,
                        description,
                        label,
                        ctx,
                        rate_state,
                        cli,
                        batch_model,
                        max_retries,
                        project_checks,
                        allowed_tools,
                        run_start,
                        completed,
                        notes_snapshot,
                        reviewer_config=reviewer_config,
                        commit_hashes=commit_hashes,
                        prior_errors=batch_prior_errors,
                        task_timeout=task_timeout,
                        task_review_policy=task_review_policy,
                    )
                    if (
                        batch_handled == "review_blocked"
                        and batch_attempt <= RECOVERY.editor_repairs
                        and max_retries > 1
                    ):
                        batch_prior_errors = batch_detail
                        print(
                            formatting.system_msg("Repairing batch review findings once."),
                            flush=True,
                        )
                        continue
                    if batch_handled in {"success", "review_blocked", "review_pending"}:
                        batch_prior_errors = batch_detail
                        break
                    if batch_handled == "limited":
                        # A transient rate/session limit is not a failure
                        # on the merits. Do not consume an attempt and do
                        # not feed the limit noise back as prior errors.
                        # _run_batch already marked the CLI limited, so its
                        # next entry waits for reset. Fall over to the
                        # configured fallback model, mirroring the non-batch
                        # chain-advance path.
                        batch_limited_cycles += 1
                        if batch_limited_cycles >= _MAX_LIMITED_CYCLES:
                            msg = (
                                f"Batch: {batch_limited_cycles} consecutive"
                                " limited cycles; treating as failure"
                                " (runaway-misclassification backstop)."
                            )
                            print(formatting.error_msg(msg), flush=True)
                            notify(msg, level="error")
                            batch_prior_errors = batch_detail
                            continue
                        if fallback_model and batch_model != fallback_model:
                            batch_model = fallback_model
                            print(
                                formatting.system_msg(
                                    f"Batch: falling over to fallback model {fallback_model}"
                                ),
                                flush=True,
                            )
                        batch_attempt -= 1
                        continue
                    # Genuine failure on the merits: carry the error tail
                    # into the next retry as prior_errors, and reset the
                    # limited-cycle counter -- the backstop bounds
                    # CONSECUTIVE limited classifications, and a real
                    # attempt in between proves the loop is not stuck in
                    # the misclassification cycle it guards against.
                    batch_limited_cycles = 0
                    batch_prior_errors = batch_detail
                if batch_handled == "success":
                    task_entries.append(
                        TaskEntry(
                            label=parent_label,
                            text=parent.text,
                            outcome="success",
                            elapsed=round(time.monotonic() - batch_started, 2),
                            model=batch_model or "",
                            attempts=batch_attempt,
                            success=True,
                            task_id=parent.task_id or "",
                        )
                    )
                    if active_file == plan_path and active_phase_name:
                        evidence.record(task)
                    continue
                if batch_handled == "review_pending":
                    failed_task = f"{parent_label}) {format_task_id(parent)}{parent.text}"
                    failed_reason = batch_detail
                    terminal_failure = "Batch requirement review blocked; tasks remain pending."
                    print(
                        formatting.system_msg(
                            "Run mcloop again to resume batch review without repeating editing."
                        ),
                        flush=True,
                    )
                    task_entries.append(
                        TaskEntry(
                            label=parent_label,
                            text=parent.text,
                            outcome="blocked",
                            elapsed=round(time.monotonic() - batch_started, 2),
                            model=batch_model or "",
                            success=False,
                            task_id=parent.task_id or "",
                        )
                    )
                    break
                # Batch exhausted its retries. Mark the parent and every
                # child as failed, record the failure, and stop the run.
                # Falling through to per-subtask execution is wrong: a
                # batch body is written as a coherent unit where some
                # subtasks may be context-only and cannot stand alone.
                print(
                    formatting.error_msg(
                        f"Batch failed after {batch_attempt} attempts: {batch_detail}"
                    ),
                    flush=True,
                )
                batch_exhausted.add(parent_label)
                mark_failed(active_file, parent)
                for child in batch_children:
                    mark_failed(active_file, child)
                task_entries.append(
                    TaskEntry(
                        label=parent_label,
                        text=parent.text,
                        outcome="failed",
                        elapsed=round(time.monotonic() - run_start, 2),
                        model=current_model or "",
                        attempts=batch_attempt,
                        task_id=parent.task_id or "",
                    )
                )
                failed_task = f"{parent_label}) {format_task_id(parent)}{parent.text}"
                failed_reason = batch_prior_errors
                notify(
                    f"Giving up on batch: {format_task_id(parent)}{parent.text}",
                    level="error",
                )
                terminal_failure = f"Batch failed: {format_task_id(parent)}{parent.text}"
                break

        exhausted_chain_indices: set[int] = set()
        active_selection = _select_chain_entry(
            chain,
            rate_state,
            exhausted_chain_indices,
        )
        while active_selection is None and _unexhausted_chain_entries_limited(
            chain,
            rate_state,
            exhausted_chain_indices,
        ):
            released_cli = wait_for_reset(rate_state, notify, enabled_clis=enabled_clis)
            rate_state.limited.pop(released_cli, None)
            if candidate := display.candidate():
                candidate.check_review()
            active_selection = _select_chain_entry(
                chain,
                rate_state,
                exhausted_chain_indices,
            )
        if active_selection is None:
            terminal_failure = "No available model tier in chain"
            break
        _active_chain_idx, active_entry = active_selection
        active_cli = active_entry.cli

        has_subtasks = find_parent(tasks, task) is not None
        ctx.update_group(label, has_subtasks)

        # Pick up any text the user typed while the last task ran
        user_input = _check_user_input()
        if user_input:
            ctx.add_user_input(user_input)
            print(
                formatting.system_msg(f"User input received ({len(user_input)} chars)"),
                flush=True,
            )

        _checkpoint(
            project_dir,
            next_task=f"{label}) {format_task_id(task)}{task.text}",
        )
        print(
            formatting.task_header(
                label,
                f"{format_task_id(task)}{task.text}",
                active_cli,
            ),
            flush=True,
        )

        _lifecycle._current_phase = "task"
        _lifecycle._current_task_label = label
        _lifecycle._current_task_text = task.text
        _lifecycle._current_task_id = task.task_id or ""
        _lifecycle._phase_start_time = time.monotonic()

        eliminated = get_eliminated(tasks, task)
        task_start = time.monotonic()
        timing.start_task()
        review_key = f"{task.task_id or label}\n{task.text}"
        saved_review = review_resume.load(project_dir, task_review_policy, review_key)
        # Capture HEAD after the pre-task checkpoint above so the
        # task-execution window starts at a clean baseline. The
        # rate-limit handler inside the attempt loop also calls
        # _checkpoint, which can commit work the editor produced
        # before being session-limited; that's the cumulative work
        # the no-op verdict must consider (see T-000001 in BUGS.md).
        task_start_sha = saved_review[0] if saved_review else _get_git_hash(project_dir)
        # Persist the pre-edit baseline so the in-session test adapter
        # (`mcloop verify`) can diff the agent's edits against the exact
        # tree the loop scopes against, producing an identical scoped
        # verdict. Best-effort; the adapter fails closed if it's missing.
        _write_task_baseline(project_dir, task_start_sha)
        repair = {}
        if work := display.candidate():
            repair = work.repair
            if repair.get("resumeReview") and not saved_review:
                raise ValueError("Saved review inputs changed. No new editor was started.")
            if repair and repair["task"] != task.task_id:
                raise ValueError("The next task differs from the saved repair.")
            work.remember_task(active_file, task, task_start_sha)
        success = False
        # Reset per-task parity-field locals so the no-success summary
        # entry does not leak the previous task's result or
        # changed_files. ``run_task`` reassigns ``result`` on every
        # attempt; ``changed_files`` is set inside the success branch
        # only, so it must default to an empty list here.
        result: RunResult | None = None
        changed_files = []
        active_model_for_summary = active_entry.model
        last_error = ""
        terminal_task_failure = False
        review_blocked = False
        editor_attempts = 0
        acceptance_repairs = 0
        review_repairs = 0
        rejected_findings: list[str] = []
        acceptance_repair_pending = bool(repair)

        def task_checks(root, **kwargs):
            check = review_resume.checked_stage(
                root,
                task_review_policy,
                review_key,
                "checks:" + repr((project_checks, kwargs)),
                lambda: run_checks(root, **kwargs),
            )
            return require_executed(check)

        def review_completion(checks: CheckResult | None = None) -> bool:
            nonlocal last_error, terminal_task_failure, review_blocked
            nonlocal review_repairs, acceptance_repair_pending
            if result is not None and task_review_policy.enabled:
                review_resume.save(
                    project_dir, task_review_policy, review_key, task_start_sha, task_model, result
                )
            review = review_task(
                project_dir,
                task_review_policy,
                task.text,
                task_start_sha,
                task_model,
                checks=checks,
            )
            if review.passed:
                if task_review_policy.enabled:
                    print(formatting.system_msg(review.output + "\n" + review.receipt), flush=True)
                return True
            last_error = review.output + "\n" + review.receipt
            review_blocked = review.blocked
            if not review.blocked and task_review_policy.enabled:
                review_resume.clear(project_dir, review_key)
            terminal_task_failure = True
            repeated = review.output in rejected_findings
            if not review.blocked:
                rejected_findings.append(review.output)
            if not repeated and RECOVERY.can_repair(review, review_repairs, attempt < max_retries):
                review_repairs += 1
                terminal_task_failure = False
                acceptance_repair_pending = True
                if len(rejected_findings) > 1:
                    last_error += "\nKeep earlier repairs intact:\n" + "\n".join(
                        rejected_findings[:-1]
                    )
                last_error += (
                    "\nRepair the independent review findings in the existing work. "
                    "Preserve accepted contracts and test assertions. "
                    "Update evidence for the repair."
                )
                print(
                    formatting.system_msg(
                        f"Repairing review findings (attempt {attempt + 1}/{max_retries})."
                    ),
                    flush=True,
                )
            print(formatting.error_msg(last_error), flush=True)
            return False

        # Circuit breaker (T-000037): stop a task that keeps failing the
        # SAME WAY instead of thrashing every tier (and its multi-hour
        # limit-waits) on a gate no model can satisfy. The signature is
        # (command head, digest of the normalized failure content), NOT
        # the raw command string: scoped commands embed changed-file
        # paths that vary per attempt (raw equality would reset on every
        # attempt and never trip on exactly the thrash this exists for),
        # while a progressing task failing the same command with
        # shrinking failure content produces a different digest each
        # time and correctly resets the count. Threshold is two tiers'
        # worth of retries, so a single tier's retries never trip it but
        # two tiers failing identically proves it is model-independent.
        gate_failure_signature: tuple[str, str] | None = None
        gate_failure_count = 0
        circuit_breaker_threshold = max_retries * 2
        # Limit-classification backstop for the LAST chain tier. Lower
        # tiers exhaust on a limit hit and the chain advances, but the
        # last tier is deliberately never exhausted on limits (a real
        # quota resets), so a PERSISTENTLY misclassified rate limit on
        # a sole tier looped forever at one session per cooldown. Bound
        # total limit hits per task; 50 waits at >=5-minute cooldowns
        # is 4+ hours of waiting on one task -- past any real reset.
        task_limit_hits = 0
        while True:
            if candidate := display.candidate():
                candidate.check_review()
            active_selection = _select_chain_entry(
                chain,
                rate_state,
                exhausted_chain_indices,
            )
            if active_selection is None:
                if len(exhausted_chain_indices) == len(chain):
                    break
                if _unexhausted_chain_entries_limited(
                    chain,
                    rate_state,
                    exhausted_chain_indices,
                ):
                    released_cli = wait_for_reset(rate_state, notify, enabled_clis=enabled_clis)
                    rate_state.limited.pop(released_cli, None)
                    continue
                break
            active_chain_idx, active_entry = active_selection
            active_cli = active_entry.cli
            task_model = active_entry.model
            active_model_for_summary = task_model
            # Announce only a genuine model change, once per transition. Repeated
            # retries that re-select the same tier leave active_model_notified
            # unchanged and stay silent.
            if task_model != active_model_notified:
                _notify_model_switch(
                    active_model_notified,
                    task_model,
                    pending_switch_reason,
                    task_label=label,
                )
                active_model_notified = task_model
                pending_switch_reason = ""
            attempt = 0
            last_error = ""
            if repair and not repair.get("resumeReview"):
                last_error = (
                    "Repair saved work. Keep completed edits and tests. Update evidence.\n"
                    + repair["reason"]
                )
                print(
                    formatting.system_msg(
                        f"Resuming {task.task_id} from {len(repair['files'])} saved files."
                    ),
                    flush=True,
                )
            limit_hit = False
            # Runaway backstop for the single-chain limit-poll path,
            # mirroring the batch one: a genuine 5-hour cap at 10-min
            # polls is ~30 cycles, so the bound is generous -- but a
            # session MISCLASSIFIED as limited consumes no attempt, and
            # without a ceiling this loop retried forever (the exact
            # unbounded-misclassification bug fixed for batches).
            limited_poll_cycles = 0
            while attempt < max_retries:
                attempt += 1
                execution_event(
                    project_dir,
                    "attempt_started",
                    task_id=task.task_id or "",
                    attempt=attempt,
                    model=task_model,
                    baseline=task_start_sha,
                )
                if saved_review is not None:
                    _, task_model, result = saved_review
                    active_model_for_summary = task_model
                    saved_review = None
                    print(
                        formatting.system_msg(
                            "Resuming requirement review; completed editing is preserved."
                        ),
                        flush=True,
                    )
                else:
                    try:
                        editor_acceptance = acceptance_kind(task)
                    except ValueError as exc:
                        last_error = f"Invalid accept annotation: {exc}"
                        print(formatting.error_msg(last_error), flush=True)
                        terminal_task_failure = True
                        break
                    editor_checks = list(project_checks)
                    if (
                        editor_acceptance is not None
                        and editor_acceptance.kind == "command-exit"
                        and editor_acceptance.command not in editor_checks
                    ):
                        editor_checks.append(editor_acceptance.command)
                    evidence_instruction = prepare_evidence(
                        project_dir,
                        task_review_policy,
                        task.text,
                        preserve_existing=acceptance_repair_pending,
                    )
                    acceptance_repair_pending = False
                    editor_attempts += 1
                    result = run_task(
                        task.text,
                        active_cli,
                        project_dir,
                        log_dir,
                        description,
                        task_label=label,
                        model=task_model,
                        prior_errors=last_error,
                        session_context=_editor_context(ctx, label) + evidence_instruction,
                        check_commands=editor_checks,
                        allowed_tools=allowed_tools,
                        eliminated=eliminated,
                        timeout=task_timeout or DEFAULT_TASK_TIMEOUT,
                        is_bug_task=(active_file == bugs_path),
                        task_id=task.task_id or "",
                        executor_override=active_entry.executor,
                    )

                # Same narrowing as the batch path (_run_batch): a
                # kill-sentinel exit is never a limit, and only the
                # transcript TAIL is scanned, so a task editing
                # rate-limit code cannot misread its own vocabulary
                # as a 429 and cycle without consuming attempts.
                limit_scan = _tail(result.output, 15)
                genuinely_ended = result.exit_code not in _KILL_SENTINELS

                if genuinely_ended and is_session_limited(
                    limit_scan,
                    result.exit_code,
                ):
                    _checkpoint(project_dir)
                    if len(chain) == 1:
                        limited_poll_cycles += 1
                        if limited_poll_cycles >= _MAX_LIMITED_CYCLES:
                            msg = (
                                f"Task {label}: {limited_poll_cycles} consecutive"
                                " session-limit poll cycles; treating as failure"
                                " (runaway-misclassification backstop)."
                            )
                            print(formatting.error_msg(msg), flush=True)
                            notify(msg, level="error")
                            last_error = _tail(result.output, 50)
                            continue
                        notify(
                            "Session limit reached. Polling every 10m.",
                            level="warning",
                        )
                        print(
                            formatting.system_msg(
                                "Session limit reached."
                                f" Polling every {SESSION_LIMIT_POLL // 60}m."
                                " Press Ctrl-C to exit."
                            ),
                            flush=True,
                        )
                        # Ctrl-C during this wait lands in lifecycle's
                        # signal handler, never here as KeyboardInterrupt;
                        # tag the interrupt summary with the wait context
                        # for the duration of the sleep.
                        _interrupt_detail[0] = "User interrupted during session limit wait"
                        _interrupt_stuck.append(f"{format_task_id(task)}{task.text}")
                        time.sleep(SESSION_LIMIT_POLL)
                        _interrupt_detail[0] = "Interrupted by signal"
                        _interrupt_stuck.clear()
                        attempt -= 1
                        continue
                    rate_state.mark_limited(active_entry.cli, cooldown=SESSION_LIMIT_POLL)
                    notify(
                        f"Session limit reached on {active_entry.cli}. Trying next tier.",
                        level="warning",
                    )
                    print(
                        formatting.system_msg(
                            f"Session limit reached on {active_entry.cli}; advancing model tier."
                        ),
                        flush=True,
                    )
                    # Reason carried to the next tier's switch announcement.
                    pending_switch_reason = f"{active_entry.model} session-limited"
                    limit_hit = True
                    break

                if genuinely_ended and is_rate_limited(limit_scan, result.exit_code):
                    rate_state.mark_limited(active_entry.cli)
                    notify(
                        f"Rate-limited on {active_entry.cli}. Trying next tier.",
                        level="warning",
                    )
                    print(
                        formatting.system_msg(
                            f"Rate-limited on {active_entry.cli}; advancing model tier."
                        ),
                        flush=True,
                    )
                    pending_switch_reason = f"{active_entry.model} rate-limited"
                    limit_hit = True
                    break

                # Past both limit branches: this was a genuine attempt,
                # so the consecutive-limited-poll backstop resets (it
                # bounds CONSECUTIVE misclassifications only).
                limited_poll_cycles = 0

                if not result.success:
                    last_error = _tail(result.output, 50)
                    if result.exit_code in (TIMEOUT_EXIT_CODE, IDLE_EXIT_CODE):
                        timeout_m = (task_timeout or DEFAULT_TASK_TIMEOUT) // 60
                        kind = (
                            "timed out"
                            if result.exit_code == TIMEOUT_EXIT_CODE
                            else "was idle-killed (no stream activity)"
                        )
                        notify(
                            f"Task {label} {kind} after up to {timeout_m}m.",
                            level="warning",
                        )
                    elif result.exit_code == STALL_EXIT_CODE:
                        print(
                            formatting.error_msg(
                                f"Task {label} stalled (repeated identical action)."
                            ),
                            flush=True,
                        )
                        notify(
                            f"Task {label} stalled (repeated identical action).",
                            level="warning",
                        )
                    print(
                        formatting.error_msg(f"Task failed (attempt {attempt}/{max_retries})"),
                        flush=True,
                    )
                    print(
                        f"    Exit code: {result.exit_code}",
                        flush=True,
                    )
                    _print_error_tail(result.output)
                    if result.exit_code in _KILL_SENTINELS:
                        last_error = (
                            f"Editor stopped with exit {result.exit_code}; work preserved. "
                            f"No automatic restart. Session log: {result.log_path}\n" + last_error
                        )
                        print(
                            formatting.system_msg(
                                "Editor stopped; work preserved. Resolve the reported cause "
                                "before resuming. No automatic restart."
                            ),
                            flush=True,
                        )
                    if result.exit_code in _KILL_SENTINELS or acceptance_repairs or review_repairs:
                        terminal_task_failure = True
                        break
                    continue

                if task_review_policy.enabled:
                    review_resume.save(
                        project_dir,
                        task_review_policy,
                        review_key,
                        task_start_sha,
                        task_model,
                        result,
                    )
                try:
                    declared_acceptance = acceptance_kind(task)
                except ValueError as exc:
                    last_error = f"Invalid accept annotation: {exc}"
                    print(formatting.error_msg(last_error), flush=True)
                    terminal_task_failure = True
                    break

                if declared_acceptance is None:
                    print(
                        formatting.system_msg(
                            "Task has no declared acceptance; using legacy inference"
                        ),
                        flush=True,
                    )
                else:
                    _lifecycle._current_phase = "checks"
                    acceptance_check: CheckResult
                    pre_check_status = ""

                    # Format-on-exit is mcloop's job, not a model habit:
                    # run the project's auto-fixers for EVERY acceptance
                    # kind, before the acceptance check, so the committed
                    # artifact passes `ruff format --check` regardless of
                    # which model held the editor seat. Previously only
                    # the pytest/coverage branch ran autofix, so a
                    # command-exit or waived acceptance could commit
                    # unformatted code that surfaced a phase late at the
                    # boundary's unscoped format check (T-000034).
                    # Scoped to the session's own edits so a waived task
                    # cannot commit unrelated project-wide reformatting.
                    run_autofix(project_dir, changed_files=_changed_files(project_dir))

                    if declared_acceptance.kind in ("pytest", "coverage"):
                        changed_files = _changed_files(project_dir)
                        pre_check_status = _worktree_status(project_dir)
                        acceptance_check = task_checks(
                            project_dir,
                            changed_files=changed_files,
                        )
                    elif declared_acceptance.kind == "command-exit":
                        changed_files = _changed_files(project_dir)
                        acceptance_check = review_resume.checked_stage(
                            project_dir,
                            task_review_policy,
                            review_key,
                            "command:" + declared_acceptance.command,
                            lambda: run_command_acceptance(
                                project_dir, declared_acceptance.command
                            ),
                        )
                    else:
                        changed_files = _changed_files(project_dir)
                        known_ids = {
                            candidate.task_id
                            for candidate in _all_tasks(tasks)
                            if candidate.task_id is not None
                        }
                        if declared_acceptance.covered_by not in known_ids:
                            last_error = (
                                "Declared acceptance waiver references unknown "
                                f"task id: {declared_acceptance.covered_by}"
                            )
                            print(formatting.error_msg(last_error), flush=True)
                            terminal_task_failure = True
                            break
                        if needs_proof:
                            terminal_failure = missing_proof
                            print(formatting.error_msg(terminal_failure), flush=True)
                            break
                        baseline = _read_task_baseline(project_dir) or task_start_sha
                        record_waiver(
                            project_dir,
                            task_label=task.task_id or label,
                            changed_input=f"accept:{declared_acceptance.covered_by}",
                            baseline_sha=baseline,
                            reason=(
                                declared_acceptance.reason
                                or f"covered by {declared_acceptance.covered_by}"
                            ),
                        )
                        acceptance_check = CheckResult(
                            passed=True,
                            output=(
                                "Declared acceptance waiver covered by "
                                f"{declared_acceptance.covered_by}"
                            ),
                            command=f"accept:waived:{declared_acceptance.covered_by}",
                        )

                    if not acceptance_check.passed:
                        last_error = (
                            f"Declared acceptance failed: {acceptance_check.command}\n"
                            + _tail(acceptance_check.output, 50)
                        )
                        print(
                            formatting.error_msg(
                                f"Declared acceptance failed: {acceptance_check.command}"
                            ),
                            flush=True,
                        )
                        _print_error_tail(acceptance_check.output)
                        if acceptance_repairs == 0 and attempt < max_retries:
                            acceptance_repairs += 1
                            acceptance_repair_pending = True
                            last_error += (
                                "\nRepair this acceptance failure in the existing implementation. "
                                "Preserve completed work and update existing requirement evidence "
                                "only where the repair changes it. Do not weaken the acceptance "
                                "command or remove assertions to obtain a pass."
                            )
                            print(
                                formatting.system_msg(
                                    "One acceptance repair attempt remains; "
                                    "preserving completed work."
                                ),
                                flush=True,
                            )
                            continue
                        terminal_task_failure = True
                        break

                    if declared_acceptance.kind in ("pytest", "coverage"):
                        post = set(_worktree_status(project_dir).splitlines())
                        pre = set(pre_check_status.splitlines()) if pre_check_status else set()
                        if post != pre:
                            last_error = "Checker introduced uncommitted changes"
                            print(
                                formatting.error_msg(
                                    f"Checker introduced uncommitted changes"
                                    f" (attempt {attempt}/{max_retries})"
                                ),
                                flush=True,
                            )
                            continue

                    if not review_completion(acceptance_check):
                        if terminal_task_failure:
                            break
                        continue
                    completion = None
                    if changed_files:
                        completion = Completion.begin(
                            project_dir,
                            active_file,
                            [task],
                            command=str(acceptance_check.command),
                            output=str(acceptance_check.output),
                            baseline=task_start_sha,
                            ledger_dir=str(_pl_settings.ledger_dir)
                            if _pl_settings.enabled
                            else "",
                        )
                        try:
                            task_hash = _commit(
                                project_dir,
                                f"{format_task_id(task)}{task.text}",
                            )
                        except RuntimeError as exc:
                            print(formatting.error_msg(str(exc)), flush=True)
                            task_entries.append(
                                TaskEntry(
                                    label=label,
                                    text=task.text,
                                    outcome="failed",
                                    elapsed=round(time.monotonic() - task_start, 2),
                                    model=task_model or "",
                                    attempts=editor_attempts,
                                    success=False,
                                    exit_code=result.exit_code,
                                    log_path=(str(result.log_path) if result.log_path else ""),
                                    changed_files=list(changed_files),
                                    task_id=task.task_id or "",
                                )
                            )
                            failed_task = f"{label}) {format_task_id(task)}{task.text}"
                            failed_reason = str(exc)
                            terminal_failure = f"Commit failed: {exc}"
                            completion.record_error(str(exc))
                            print(
                                formatting.error_msg("Run `mcloop recover` before retrying."),
                                flush=True,
                            )
                            break
                        completion.advance("commit_returned", commit_hash=task_hash)
                        if task_hash:
                            commit_hashes.append(task_hash)
                        handle_sync(project_dir, task_hash or "", task_label=label)
                        if reviewer_config:
                            _spawn_reviewer(project_dir, reviewer_config)
                        _maybe_auto_wrap(project_dir)
                        _reinject_wrappers(project_dir)
                    check_off(active_file, task)
                    if completion is not None:
                        completion.advance("plan_updated", plan_after=active_file.read_text())
                    if active_file == plan_path and declared_acceptance.kind != "waived":
                        evidence.record(task)
                    elapsed = _format_elapsed(time.monotonic() - task_start)
                    task_entries.append(
                        TaskEntry(
                            label=label,
                            text=task.text,
                            outcome="success",
                            elapsed=round(time.monotonic() - task_start, 2),
                            model=task_model or "",
                            attempts=editor_attempts,
                            commit_hash=task_hash if changed_files else "",
                            success=True,
                            exit_code=result.exit_code,
                            log_path=str(result.log_path) if result.log_path else "",
                            changed_files=list(changed_files or []),
                            task_id=task.task_id or "",
                        )
                    )
                    completed.append(f"{label}) {format_task_id(task)}{task.text}")
                    print(
                        formatting.system_msg(
                            f"Declared acceptance passed: {acceptance_check.command}"
                        ),
                        flush=True,
                    )
                    print(formatting.task_complete(label, elapsed), flush=True)
                    ctx.add(
                        label,
                        task.text,
                        elapsed,
                        result.output,
                        changed_files=changed_files,
                    )
                    settled_event_ids = _ledger_settle(
                        label,
                        TaskOutcome(
                            success=True,
                            abandoned=False,
                            summary=task.text[:200],
                            changed_files=tuple(changed_files or ()),
                        ),
                    )
                    if completion is not None:
                        completion.advance(
                            "settled",
                            ledger_event_ids=settled_event_ids,
                            ledger_run_id=_pl_run_id,
                            ledger_enabled=_pl_settings.enabled,
                        )
                    success = True
                    break

                if not _has_meaningful_changes(project_dir):
                    cumulative_committed = _committed_files_since(
                        project_dir,
                        task_start_sha,
                    )
                    if cumulative_committed:
                        # An earlier attempt of this task committed
                        # work (typically via the rate-limit
                        # checkpoint upstream). The current attempt
                        # correctly observed "task already complete"
                        # and made no further edits. Verify the
                        # cumulative state still passes the gate
                        # before declaring success; this matches
                        # option (b) in BUGS.md T-000001.
                        _lifecycle._current_phase = "checks"
                        cumulative_check = task_checks(
                            project_dir,
                            changed_files=cumulative_committed,
                        )
                        if cumulative_check.passed:
                            if not review_completion(cumulative_check):
                                if terminal_task_failure:
                                    break
                                continue
                            elapsed = _format_elapsed(
                                time.monotonic() - task_start,
                            )
                            check_off(active_file, task)
                            if active_file == plan_path and active_phase_name:
                                evidence.record(task)
                            completed.append(f"{label}) {format_task_id(task)}{task.text}")
                            task_entries.append(
                                TaskEntry(
                                    label=label,
                                    text=task.text,
                                    outcome="success",
                                    elapsed=round(
                                        time.monotonic() - task_start,
                                        2,
                                    ),
                                    model=task_model or "",
                                    attempts=editor_attempts,
                                    success=True,
                                    exit_code=result.exit_code,
                                    log_path=(str(result.log_path) if result.log_path else ""),
                                    changed_files=list(cumulative_committed),
                                    task_id=task.task_id or "",
                                )
                            )
                            print(
                                formatting.system_msg(
                                    "Task already complete from earlier"
                                    " attempt; cumulative commits pass"
                                    " the gate"
                                ),
                                flush=True,
                            )
                            print(
                                formatting.task_complete(label, elapsed),
                                flush=True,
                            )
                            ctx.add(
                                label,
                                task.text,
                                elapsed,
                                result.output,
                                changed_files=cumulative_committed,
                            )
                            _ledger_settle(
                                label,
                                TaskOutcome(
                                    success=True,
                                    abandoned=False,
                                    summary=task.text[:200],
                                    changed_files=tuple(cumulative_committed),
                                ),
                            )
                            success = True
                            break
                        last_error = (
                            "Earlier attempt landed work but the"
                            " cumulative state fails the gate:"
                            f" {cumulative_check.command}"
                        )
                        print(
                            formatting.error_msg(
                                f"Cumulative-commit gate failed: {cumulative_check.command}"
                            ),
                            flush=True,
                        )
                        _print_error_tail(cumulative_check.output)
                        terminal_task_failure = True
                        break
                    if active_file == bugs_path:
                        last_error = (
                            "Bug task produced no file changes. A bug task"
                            " must actually modify code; treating this as"
                            " a failure rather than auto-checking."
                        )
                        print(
                            formatting.error_msg(
                                "Bug task produced no changes - treating as failure"
                            ),
                            flush=True,
                        )
                        terminal_task_failure = True
                        break
                    if _is_zero_diff_check_task(task.text):
                        _lifecycle._current_phase = "checks"
                        zero_diff_check = task_checks(project_dir)
                        if zero_diff_check.passed:
                            if not review_completion(zero_diff_check):
                                if terminal_task_failure:
                                    break
                                continue
                            elapsed = _format_elapsed(
                                time.monotonic() - task_start,
                            )
                            check_off(active_file, task)
                            if active_file == plan_path and active_phase_name:
                                evidence.record(task)
                            completed.append(f"{label}) {format_task_id(task)}{task.text}")
                            task_entries.append(
                                TaskEntry(
                                    label=label,
                                    text=task.text,
                                    outcome="success",
                                    elapsed=round(time.monotonic() - task_start, 2),
                                    model=task_model or "",
                                    attempts=editor_attempts,
                                    success=True,
                                    exit_code=result.exit_code,
                                    log_path=str(result.log_path) if result.log_path else "",
                                    changed_files=[],
                                    task_id=task.task_id or "",
                                )
                            )
                            print(
                                formatting.system_msg(
                                    "Zero-diff verification task passed mcloop checks"
                                ),
                                flush=True,
                            )
                            print(
                                formatting.task_complete(label, elapsed),
                                flush=True,
                            )
                            ctx.add(label, task.text, elapsed, result.output)
                            _ledger_settle(
                                label,
                                TaskOutcome(
                                    success=True,
                                    abandoned=False,
                                    summary=task.text[:200],
                                    changed_files=(),
                                ),
                            )
                            success = True
                            break
                        last_error = (
                            f"Zero-diff verification failed: {zero_diff_check.command}\n"
                            + _tail(zero_diff_check.output, 50)
                        )
                        print(
                            formatting.error_msg(
                                f"Zero-diff verification failed: {zero_diff_check.command}"
                            ),
                            flush=True,
                        )
                        _print_error_tail(zero_diff_check.output)
                        terminal_task_failure = True
                        break
                    if _is_readonly_task(task.text):
                        if needs_proof:
                            terminal_failure = missing_proof
                            print(formatting.error_msg(terminal_failure), flush=True)
                            break
                        if not review_completion(None):
                            if terminal_task_failure:
                                break
                            continue
                        elapsed = _format_elapsed(
                            time.monotonic() - task_start,
                        )
                        check_off(active_file, task)
                        completed.append(f"{label}) {format_task_id(task)}{task.text}")
                        print(
                            formatting.system_msg(
                                "Read-only task complete without acceptance evidence."
                            ),
                            flush=True,
                        )
                        print(
                            formatting.task_complete(label, elapsed),
                            flush=True,
                        )
                        ctx.add(label, task.text, elapsed, result.output)
                        success = True
                        break
                    # A prior session may have produced the requested state.
                    # Run checks and the configured requirement review before
                    # completing a task that made no additional changes.
                    _lifecycle._current_phase = "checks"
                    no_diff_check = task_checks(project_dir)
                    if no_diff_check.passed:
                        if not review_completion(no_diff_check):
                            if terminal_task_failure:
                                break
                            continue
                        elapsed = _format_elapsed(
                            time.monotonic() - task_start,
                        )
                        check_off(active_file, task)
                        if active_file == plan_path and active_phase_name:
                            evidence.record(task)
                        completed.append(f"{label}) {format_task_id(task)}{task.text}")
                        task_entries.append(
                            TaskEntry(
                                label=label,
                                text=task.text,
                                outcome="success",
                                elapsed=round(time.monotonic() - task_start, 2),
                                model=task_model or "",
                                attempts=editor_attempts,
                                success=True,
                                exit_code=result.exit_code,
                                log_path=str(result.log_path) if result.log_path else "",
                                changed_files=[],
                                task_id=task.task_id or "",
                            )
                        )
                        print(
                            formatting.system_msg(
                                "Task produced no diff; project checks pass"
                                ", accepting as already-satisfied"
                            ),
                            flush=True,
                        )
                        print(
                            formatting.task_complete(label, elapsed),
                            flush=True,
                        )
                        ctx.add(label, task.text, elapsed, result.output)
                        _ledger_settle(
                            label,
                            TaskOutcome(
                                success=True,
                                abandoned=False,
                                summary=task.text[:200],
                                changed_files=(),
                            ),
                        )
                        success = True
                        break
                    last_error = (
                        "Session produced no file changes and the project"
                        f" checks fail: {no_diff_check.command}\n"
                        + _tail(no_diff_check.output, 50)
                    )
                    print(
                        formatting.error_msg(
                            f"No-op task and checks fail: {no_diff_check.command}"
                        ),
                        flush=True,
                    )
                    _print_error_tail(no_diff_check.output)
                    terminal_task_failure = True
                    break

                _lifecycle._current_phase = "checks"
                # Scoped to the session's own edits; see run_autofix.
                run_autofix(project_dir, changed_files=_changed_files(project_dir))
                changed_files = _changed_files(project_dir)
                if not changed_files and _has_uncommitted_changes(project_dir):
                    cumulative_committed = _committed_files_since(
                        project_dir,
                        task_start_sha,
                    )
                    if cumulative_committed:
                        _lifecycle._current_phase = "checks"
                        cumulative_check = task_checks(
                            project_dir,
                            changed_files=cumulative_committed,
                        )
                        if cumulative_check.passed:
                            if not review_completion(cumulative_check):
                                if terminal_task_failure:
                                    break
                                continue
                            elapsed = _format_elapsed(
                                time.monotonic() - task_start,
                            )
                            check_off(active_file, task)
                            if active_file == plan_path and active_phase_name:
                                evidence.record(task)
                            completed.append(f"{label}) {format_task_id(task)}{task.text}")
                            task_entries.append(
                                TaskEntry(
                                    label=label,
                                    text=task.text,
                                    outcome="success",
                                    elapsed=round(
                                        time.monotonic() - task_start,
                                        2,
                                    ),
                                    model=task_model or "",
                                    attempts=editor_attempts,
                                    success=True,
                                    exit_code=result.exit_code,
                                    log_path=(str(result.log_path) if result.log_path else ""),
                                    changed_files=list(cumulative_committed),
                                    task_id=task.task_id or "",
                                )
                            )
                            print(
                                formatting.system_msg(
                                    "Task already complete from earlier"
                                    " attempt; cumulative commits pass"
                                    " the gate"
                                ),
                                flush=True,
                            )
                            print(
                                formatting.task_complete(label, elapsed),
                                flush=True,
                            )
                            ctx.add(
                                label,
                                task.text,
                                elapsed,
                                result.output,
                                changed_files=cumulative_committed,
                            )
                            _ledger_settle(
                                label,
                                TaskOutcome(
                                    success=True,
                                    abandoned=False,
                                    summary=task.text[:200],
                                    changed_files=tuple(cumulative_committed),
                                ),
                            )
                            success = True
                            break
                        last_error = (
                            "Earlier attempt landed work but the"
                            " cumulative state fails the gate:"
                            f" {cumulative_check.command}"
                        )
                        print(
                            formatting.error_msg(
                                f"Cumulative-commit gate failed: {cumulative_check.command}"
                            ),
                            flush=True,
                        )
                        _print_error_tail(cumulative_check.output)
                        terminal_task_failure = True
                        break
                    last_error = "Autofix modified metadata-only files"
                    print(
                        formatting.error_msg(
                            f"Autofix modified metadata-only files"
                            f" (attempt {attempt}/{max_retries})"
                        ),
                        flush=True,
                    )
                    continue
                pre_check_status = _worktree_status(project_dir)
                check_result = task_checks(
                    project_dir,
                    changed_files=changed_files,
                )
                if check_result.command == "(none)":
                    last_error = check_result.output
                    print(formatting.error_msg(last_error), flush=True)
                    terminal_task_failure = True
                    break
                if not check_result.passed:
                    salvaged, patched = try_salvage_style_failures(
                        project_dir,
                        check_result.output,
                    )
                    if salvaged:
                        print(
                            formatting.system_msg(
                                "Salvaged minor style failures in: " + ", ".join(patched)
                            ),
                            flush=True,
                        )
                        changed_files = _changed_files(project_dir)
                        pre_check_status = _worktree_status(project_dir)
                        check_result = task_checks(
                            project_dir,
                            changed_files=changed_files,
                        )
                if check_result.passed:
                    post = set(_worktree_status(project_dir).splitlines())
                    pre = set(pre_check_status.splitlines()) if pre_check_status else set()
                    if post != pre:
                        last_error = "Checker introduced uncommitted changes"
                        print(
                            formatting.error_msg(
                                f"Checker introduced uncommitted changes"
                                f" (attempt {attempt}/{max_retries})"
                            ),
                            flush=True,
                        )
                        continue
                    if not review_completion(check_result):
                        if terminal_task_failure:
                            break
                        continue
                    completion = Completion.begin(
                        project_dir,
                        active_file,
                        [task],
                        command=str(check_result.command),
                        output=str(check_result.output),
                        baseline=task_start_sha,
                        ledger_dir=str(_pl_settings.ledger_dir) if _pl_settings.enabled else "",
                    )
                    try:
                        task_hash = _commit(
                            project_dir,
                            f"{format_task_id(task)}{task.text}",
                        )
                    except RuntimeError as exc:
                        print(
                            formatting.error_msg(str(exc)),
                            flush=True,
                        )
                        task_entries.append(
                            TaskEntry(
                                label=label,
                                text=task.text,
                                outcome="failed",
                                elapsed=round(time.monotonic() - task_start, 2),
                                model=task_model or "",
                                attempts=editor_attempts,
                                success=False,
                                exit_code=result.exit_code,
                                log_path=str(result.log_path) if result.log_path else "",
                                changed_files=list(changed_files or []),
                                task_id=task.task_id or "",
                            )
                        )
                        failed_task = f"{label}) {format_task_id(task)}{task.text}"
                        failed_reason = str(exc)
                        terminal_failure = f"Commit failed: {exc}"
                        completion.record_error(str(exc))
                        print(
                            formatting.error_msg("Run `mcloop recover` before retrying."),
                            flush=True,
                        )
                        break
                    completion.advance("commit_returned", commit_hash=task_hash)
                    if task_hash:
                        commit_hashes.append(task_hash)
                    handle_sync(project_dir, task_hash or "", task_label=label)
                    if reviewer_config:
                        _spawn_reviewer(project_dir, reviewer_config)
                    _maybe_auto_wrap(project_dir)
                    _reinject_wrappers(project_dir)
                    check_off(active_file, task)
                    if completion is not None:
                        completion.advance("plan_updated", plan_after=active_file.read_text())
                    if active_file == plan_path and active_phase_name:
                        evidence.record(task)
                    elapsed = _format_elapsed(
                        time.monotonic() - task_start,
                    )
                    task_entries.append(
                        TaskEntry(
                            label=label,
                            text=task.text,
                            outcome="success",
                            elapsed=round(time.monotonic() - task_start, 2),
                            model=task_model or "",
                            attempts=editor_attempts,
                            commit_hash=task_hash,
                            success=True,
                            exit_code=result.exit_code,
                            log_path=str(result.log_path) if result.log_path else "",
                            changed_files=list(changed_files or []),
                            task_id=task.task_id or "",
                        )
                    )
                    completed.append(f"{label}) {format_task_id(task)}{task.text}")
                    print(
                        formatting.task_complete(label, elapsed),
                        flush=True,
                    )
                    ctx.add(
                        label,
                        task.text,
                        elapsed,
                        result.output,
                        changed_files=changed_files,
                    )
                    settled_event_ids = _ledger_settle(
                        label,
                        TaskOutcome(
                            success=True,
                            abandoned=False,
                            summary=task.text[:200],
                            changed_files=tuple(changed_files or ()),
                        ),
                    )
                    if completion is not None:
                        completion.advance(
                            "settled",
                            ledger_event_ids=settled_event_ids,
                            ledger_run_id=_pl_run_id,
                            ledger_enabled=_pl_settings.enabled,
                        )
                    success = True
                    break
                else:
                    signature = _gate_failure_signature(check_result.command, check_result.output)
                    if signature == gate_failure_signature:
                        gate_failure_count += 1
                    else:
                        gate_failure_signature = signature
                        gate_failure_count = 1
                    last_error = f"Command: {check_result.command}\n" + _tail(
                        check_result.output, 50
                    )
                    print(
                        formatting.error_msg(
                            f"Checks failed (attempt"
                            f" {attempt}/{max_retries}):"
                            f" {check_result.command}"
                        ),
                        flush=True,
                    )
                    _print_error_tail(check_result.output)
                    if gate_failure_count >= circuit_breaker_threshold:
                        cb_msg = (
                            f"Circuit breaker: task {label} failed the same check"
                            f" {gate_failure_count} times across model tiers"
                            f" ({check_result.command}). No model can satisfy this"
                            " gate; stopping the task instead of thrashing the chain."
                        )
                        print(formatting.error_msg(cb_msg), flush=True)
                        notify(cb_msg, level="error")
                        terminal_task_failure = True
                        break

            if success:
                break
            if terminal_failure:
                break
            if terminal_task_failure:
                break
            if limit_hit:
                task_limit_hits += 1
                if active_chain_idx < len(chain) - 1:
                    exhausted_chain_indices.add(active_chain_idx)
                elif task_limit_hits >= _MAX_LIMITED_CYCLES:
                    msg = (
                        f"Task {label}: {task_limit_hits} limit-classified"
                        f" sessions on the final tier ({active_entry.model});"
                        " treating the tier as exhausted"
                        " (runaway-misclassification backstop)."
                    )
                    print(formatting.error_msg(msg), flush=True)
                    notify(msg, level="error")
                    exhausted_chain_indices.add(active_chain_idx)
                continue
            # The tier exhausted its retries without a quota/rate limit; record
            # why for the next tier's switch announcement before advancing.
            pending_switch_reason = f"{active_entry.model} failed"
            exhausted_chain_indices.add(active_chain_idx)

        if terminal_failure:
            break

        timing.report()
        if not success:
            elapsed = _format_elapsed(time.monotonic() - task_start)
            # Use the per-iteration sentinels (result, changed_files)
            # set at the top of this task. They are reset at every
            # task boundary so the no-success entry never carries over
            # values from a prior task's run.
            task_entries.append(
                TaskEntry(
                    label=label,
                    text=task.text,
                    outcome="blocked" if review_blocked else "failed",
                    failure_detail=last_error,
                    elapsed=round(time.monotonic() - task_start, 2),
                    model=active_model_for_summary or "",
                    attempts=editor_attempts,
                    success=False,
                    exit_code=result.exit_code if result is not None else 0,
                    log_path=(
                        str(result.log_path) if result is not None and result.log_path else ""
                    ),
                    changed_files=list(changed_files),
                    task_id=task.task_id or "",
                )
            )
            if review_blocked:
                failed_task = f"{label}) {format_task_id(task)}{task.text} [{elapsed}]"
                failed_reason = last_error
                terminal_failure = "Requirement review blocked; task remains pending."
                print(
                    formatting.system_msg(
                        "Run mcloop again to retry evidence and review without repeating editing."
                    ),
                    flush=True,
                )
                break
            if task_review_policy.enabled:
                review_resume.clear(project_dir, review_key)
            mark_failed(active_file, task)
            failed_task = f"{label}) {format_task_id(task)}{task.text} [{elapsed}]"
            failed_reason = last_error
            notify(
                f"Giving up on: {format_task_id(task)}{task.text}",
                level="error",
            )
            terminal_failure = f"Task failed: {format_task_id(task)}{task.text}"
            if (
                rejected_findings
                and terminal_task_failure
                and last_error.startswith(rejected_findings[-1])
            ):
                terminal_failure += "\n" + rejected_findings[-1]
            _ledger_settle(
                label,
                TaskOutcome(
                    success=False,
                    abandoned=True,
                    summary=last_error or "max retries exceeded",
                    changed_files=tuple(changed_files or ()),
                    failure_kind="max_retries_exceeded",
                ),
            )
            break

        if success and task_review_policy.enabled:
            review_resume.clear(project_dir, review_key)

        # --stop-after-one: exit after one successful task
        if stop_after_one and success:
            stopped_early = "one"
            break

    # Bug-only mode: verify the fix by launching the app, then exit.
    # Skip stage transitions, audit cycle, and build.
    if bug_only:
        # Finishing the last diagnosed crash requires a launch even when
        # the user chose one task. Otherwise the next start files it again.
        verify_crash = bool(diagnosed) and not has_unchecked_bugs(parse(bugs_path))
        if terminal_failure is None and stopped_early == "one" and not verify_crash:
            # --stop-after-one: exit cleanly after one bug fix
            _checkpoint(project_dir)
            total = time.monotonic() - run_start
            _stop_msg = "Stopped after one task as requested"
            notify(_stop_msg)
            _print_summary(
                completed,
                None,
                "",
                parse(bugs_path) + (parse(plan_path) if plan_path.exists() else []),
                total,
                project_dir,
                notes_snapshot,
                stop_reason=_stop_msg,
            )
            _build_and_write_summary(
                project_dir,
                run_start_iso,
                elapsed_seconds=total,
                mode=_run_mode,
                task_entries=task_entries,
                check_entries=check_entries,
                commit_hashes=commit_hashes,
                terminal_status="stopped",
                stop_reason="stop_after_one",
            )
            return RunStatus("success", detail=_stop_msg)
        if terminal_failure is None:
            remaining_bugs = has_unchecked_bugs(parse(bugs_path))
            if remaining_bugs:
                print(
                    formatting.error_msg("Bug-only mode: some bugs could not be fixed"),
                    flush=True,
                )
            else:
                print(
                    formatting.system_msg("Bug-only mode: all bug tasks completed"),
                    flush=True,
                )
                purge_completed_bugs(bugs_path)
                # Verify the fix by launching the app
                failure = _launch_app_verification(project_dir)
                errors_path = project_dir / ".mcloop" / "errors.json"
                if failure == LAUNCH_SKIPPED:
                    print(formatting.system_msg(failure), flush=True)
                    if diagnosed:
                        terminal_failure = failure
                elif failure:
                    print(
                        formatting.error_msg(f"Bug verification failed: {failure}"),
                        flush=True,
                    )
                    terminal_failure = f"Bug verification failed: {failure}"
                elif diagnosed and (
                    not errors_path.is_file() or errors_path.read_bytes() != diagnosed[0]
                ):
                    terminal_failure = (
                        "Crash reports changed during repair. Inspect them before continuing."
                    )
                    print(formatting.error_msg(terminal_failure), flush=True)
                else:
                    print(formatting.system_msg("Bug verification passed"), flush=True)
                    if diagnosed:
                        errors_path.unlink()
        _checkpoint(project_dir)
        total = time.monotonic() - run_start
        _print_summary(
            completed,
            failed_task,
            failed_reason,
            parse(bugs_path) + (parse(plan_path) if plan_path.exists() else []),
            total,
            project_dir,
            notes_snapshot,
        )
        if terminal_failure:
            _build_and_write_summary(
                project_dir,
                run_start_iso,
                elapsed_seconds=total,
                mode=_run_mode,
                task_entries=task_entries,
                check_entries=check_entries,
                commit_hashes=commit_hashes,
                terminal_status="failure",
                failure_detail=terminal_failure,
            )
            return RunStatus("failure", detail=terminal_failure)
        stuck = [
            f"{format_task_id(t)}{t.text}"
            for t in parse(bugs_path)
            if t.stage == "Bugs" and not t.checked and not t.failed
        ]
        if stuck:
            notify(f"Bug-only mode: {len(stuck)} bug(s) could not be fixed", level="error")
            _build_and_write_summary(
                project_dir,
                run_start_iso,
                elapsed_seconds=total,
                mode=_run_mode,
                task_entries=task_entries,
                check_entries=check_entries,
                commit_hashes=commit_hashes,
                terminal_status="failure",
                failure_detail="Bug-only mode: unfixed bugs remain",
                stuck=stuck,
            )
            return RunStatus("failure", stuck=stuck, detail="Bug-only mode: unfixed bugs remain")
        else:
            notify("Bug-only mode: all bugs fixed")
            _build_and_write_summary(
                project_dir,
                run_start_iso,
                elapsed_seconds=total,
                mode=_run_mode,
                task_entries=task_entries,
                check_entries=check_entries,
                commit_hashes=commit_hashes,
                terminal_status="success",
            )
            return RunStatus("success")

    # --- Post-loop processing ---
    # terminal_failure may already be set from a task/commit failure above.
    # Phase-boundary full-suite and build checks are handled inside the
    # loop's phase transition block. Post-loop only needs: audit (when
    # all phases are done) and summary generation.

    # --stop-after-one: skip post-loop processing entirely
    if stopped_early == "one" and terminal_failure is None:
        _checkpoint(project_dir)
        total = time.monotonic() - run_start
        _stop_msg = "Stopped after one task as requested"
        notify(_stop_msg)
        _print_summary(
            completed,
            None,
            "",
            parse(bugs_path) + (parse(plan_path) if plan_path.exists() else []),
            total,
            project_dir,
            notes_snapshot,
            stop_reason=_stop_msg,
        )
        _build_and_write_summary(
            project_dir,
            run_start_iso,
            elapsed_seconds=total,
            mode=_run_mode,
            task_entries=task_entries,
            check_entries=check_entries,
            commit_hashes=commit_hashes,
            terminal_status="stopped",
            stop_reason="stop_after_one",
        )
        return RunStatus("success", detail=_stop_msg)

    summary_remaining_tasks: list[Task] = []
    success_msg: str | None = None
    _summary_full_suite: bool | None = None
    _summary_build: bool | None = None
    _summary_audit: str | None = None

    if terminal_failure is None:
        if stopped_early == "stage":
            # Phase completed, full suite + build already ran in-loop.
            summary_remaining_tasks = parse(bugs_path) + (
                parse(plan_path) if plan_path.exists() else []
            )
            _summary_full_suite = True  # Passed in-loop (otherwise terminal_failure would be set)
            _summary_build = True
            msg = f"{completed_stage} complete."
            next_stg = active_phase_name
            if next_stg:
                msg += f" Run mcloop again to start {next_stg}."
            success_msg = msg
        else:
            # All phases done. Full suite + build already ran at last
            # phase boundary. Run audit.
            summary_remaining_tasks = parse(bugs_path) + (
                parse(plan_path) if plan_path.exists() else []
            )
            _summary_full_suite = True
            _summary_build = True

            # Audit: run if enabled
            if not no_audit:
                from mcloop.audit import AuditResult

                _lifecycle._current_phase = "audit"
                if display.operator:
                    display.operator.publish(finalAudit=True, activeTask="")
                _lifecycle._phase_start_time = time.monotonic()
                _audit_start = time.monotonic()
                audit_result = _run_audit_fix_cycle(
                    project_dir,
                    log_dir,
                    # Use the chain's primary model, not the raw run_loop
                    # ``model`` param: the CLI path passes ``chain=`` and
                    # leaves ``model=None``, so forwarding ``model`` here
                    # would silently run the audit on the default model
                    # instead of the configured one.
                    model=primary_model,
                )
                _summary_audit = audit_result.value
                _audit_elapsed = _format_elapsed(time.monotonic() - _audit_start)
                if audit_result == AuditResult.fixed:
                    _audit_hash = _get_git_hash(project_dir)
                    if _audit_hash:
                        commit_hashes.append(_audit_hash)
                if audit_result == AuditResult.failed:
                    print(
                        formatting.error_msg(f"Audit failed [{_audit_elapsed}]"),
                        flush=True,
                    )
                    notify(
                        "Run ended: audit session failed.",
                        level="error",
                    )
                    terminal_failure = "Audit failed before verification finished."
                elif audit_result == AuditResult.deferred:
                    # A rate/session limit is transient and orthogonal to
                    # whether the code passed audit. Deferred is inconclusive,
                    # NOT a failure: do not set terminal_failure, so phase
                    # completion is not blocked by a quota event.
                    print(
                        formatting.system_msg(
                            f"Audit deferred (rate-limited, inconclusive) [{_audit_elapsed}]"
                        ),
                        flush=True,
                    )
                else:
                    print(
                        formatting.system_msg(f"Audit completed [{_audit_elapsed}]"),
                        flush=True,
                    )

            if terminal_failure is None:
                success_msg = "All tasks completed!"
    else:
        # Task/commit failure: show remaining tasks in summary
        summary_remaining_tasks = parse(bugs_path) + (
            parse(plan_path) if plan_path.exists() else []
        )

    # --- Single exit point for all non-bug-only paths ---
    _checkpoint(project_dir)
    total = time.monotonic() - run_start
    # Use success_msg as the summary's stop_reason whenever it is
    # set. Under the phase-transition contract, success_msg may be
    # "All tasks completed!" (loop advanced through every phase and
    # exited via next_phase is None) OR "<phase> complete. Run mcloop
    # again..." (--stop-after-stage). In all
    # cases we want the message to appear verbatim in the summary
    # rather than letting _print_summary fall back to the "Run mcloop
    # again for the next stage" template — which is wrong when the
    # run actually finished every stage.
    _stop_reason = success_msg or ""
    _print_summary(
        completed,
        failed_task,
        failed_reason,
        summary_remaining_tasks,
        total,
        project_dir,
        notes_snapshot,
        completed_stage="" if terminal_failure else completed_stage or "",
        stop_reason=_stop_reason,
    )
    if terminal_failure:
        _terminal_status = "failure"
    elif stopped_early == "stage":
        _terminal_status = "stopped"
    else:
        _terminal_status = "success"
    _summary_stop_reason = (
        "stop_after_stage" if stopped_early == "stage" and not terminal_failure else ""
    )
    _stuck = [
        f"{format_task_id(t)}{t.text}"
        for t in summary_remaining_tasks
        if not t.checked and not t.failed
    ]
    _build_and_write_summary(
        project_dir,
        run_start_iso,
        elapsed_seconds=total,
        mode=_run_mode,
        task_entries=task_entries,
        check_entries=check_entries,
        commit_hashes=commit_hashes,
        terminal_status=_terminal_status,
        failure_detail=terminal_failure or "",
        stop_reason=_summary_stop_reason,
        stuck=_stuck if terminal_failure else [],
        full_suite_passed=_summary_full_suite,
        build_passed=_summary_build,
        audit_result=_summary_audit,
    )
    if terminal_failure:
        return RunStatus("failure", detail=terminal_failure)
    if success_msg:
        notify(success_msg)
    return RunStatus("success")


def _prescan_maintain_parent_flags(argv: list[str]) -> str | None:
    """Return a moved flag name if it appears before the literal
    ``maintain`` token in *argv*, else ``None``.

    Narrow scope by design: only the three flags moved onto the maintain
    subparser, only the long-option forms, only when they appear BEFORE
    the ``maintain`` subcommand. Stops at ``--`` (option separator).

    The post-parse loop-flag gate cannot detect this case for these
    flags because argparse's subparser-vs-parent scoping silently
    overwrites the parent value with the subparser's default. Surface
    the old pre-subcommand spelling here so the user gets a clear
    error instead of running maintain with config/default CLI.
    """
    if "maintain" not in argv:
        return None
    maintain_idx = argv.index("maintain")
    forbidden = {"--cli", "--model", "--stop-after-one"}
    for i in range(maintain_idx):
        tok = argv[i]
        if tok == "--":
            return None
        flag = tok.split("=", 1)[0]
        if flag in forbidden:
            return flag
    return None


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Loop: grind through a markdown checklist")
    parser.add_argument("--file", default="PLAN.md", help="Checklist file (default: PLAN.md)")
    parser.add_argument("--dry-run", action="store_true", help="Parse and show what would run")
    parser.add_argument("--max-retries", type=int, default=3, help="Max retries per task")
    parser.add_argument("--model", default=None, help="Model to use (e.g., fable, opus, gpt-5.4)")
    parser.add_argument(
        "--cli",
        default=None,
        choices=["claude", "codex"],
        help="CLI backend (default: claude, or set in ~/.mcloop/config.json)",
    )
    parser.add_argument(
        "--fallback-model",
        default=None,
        help="Model to use when the primary model is rate-limited",
    )
    parser.add_argument(
        "--no-audit", action="store_true", help="Skip the post-completion bug audit cycle"
    )
    parser.add_argument(
        "--reviewer",
        action="store_true",
        help="Enable background code reviewer (requires OPENROUTER_API_KEY)",
    )
    parser.add_argument(
        "--allow-web-tools",
        action="store_true",
        help="Enable WebFetch and WebSearch tools for sessions",
    )
    parser.add_argument(
        "--stop-after-stage",
        action="store_true",
        help="Stop after completing the current stage instead of advancing",
    )
    parser.add_argument(
        "--stop-after-one",
        action="store_true",
        help="Run exactly one task then exit (bypasses batching)",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=None,
        help="Per-task timeout in seconds (default: 3600 = 60 minutes)",
    )
    parser.add_argument(
        "--retry",
        action="store_true",
        help=(
            "Reset failed-task markers ([!] back to [ ]) in"
            " PLAN.md and BUGS.md before starting the loop"
        ),
    )
    parser.add_argument(
        "--retry-task",
        dest="retry_task",
        action="append",
        metavar="TASK_ID",
        help=(
            "Reset only the named failed task ([!] back to [ ]) to pending"
            " before starting the loop, leaving other failed markers intact."
            " Repeatable. Use to retry one task whose blocking condition has"
            " been cleared."
        ),
    )
    parser.add_argument(
        "--no-plan-ledger",
        dest="no_plan_ledger",
        action="store_true",
        help=(
            "Disable Plan Ledger (Slice D) emission and threshold "
            "evaluation for this run. Mirrors MCLOOP_NO_PLAN_LEDGER=1."
        ),
    )
    parser.add_argument(
        "--no-auto-reauthor",
        dest="no_auto_reauthor",
        action="store_true",
        help=(
            "Emit Plan Ledger events and evaluate thresholds, but do "
            "NOT auto-invoke duplo's re-author when a crossing fires. "
            "Hard-stop instead. Mirrors MCLOOP_NO_AUTO_REAUTHOR=1."
        ),
    )
    subparsers = parser.add_subparsers(dest="command")
    sync_parser = subparsers.add_parser("sync", help="Sync PLAN.md with the codebase")
    sync_parser.add_argument(
        "--dry-run", action="store_true", help="Show changes without modifying PLAN.md"
    )
    subparsers.add_parser("audit", help="Audit the codebase for bugs")
    subparsers.add_parser("wrap", help="Instrument source files with error-catching hooks")
    install_parser = subparsers.add_parser("install", help="Install mcloop into the project")
    install_parser.add_argument(
        "--dry-run", action="store_true", help="Show what would be installed without doing it"
    )
    uninstall_parser = subparsers.add_parser("uninstall", help="Remove mcloop from the project")
    uninstall_parser.add_argument(
        "--dry-run", action="store_true", help="Show what would be removed without doing it"
    )
    inv_parser = subparsers.add_parser("investigate", help="Investigate a bug in a worktree")
    inv_parser.add_argument(
        "description", nargs="?", default=None, help="Short description of the bug"
    )
    inv_parser.add_argument("--log", default=None, help="Path to a log file with error output")
    idea_parser = subparsers.add_parser("idea", help="Append an idea to IDEAS.md")
    idea_parser.add_argument("text", help="The idea text to record")
    maintain_parser = subparsers.add_parser(
        "maintain", help="Check and enforce invariants from MAINTAIN.md"
    )
    maintain_parser.add_argument(
        "--cli",
        default=None,
        choices=["claude", "codex"],
        help="CLI backend (default: claude, or set in ~/.mcloop/config.json)",
    )
    maintain_parser.add_argument(
        "--model",
        default=None,
        help="Model to use (e.g., fable, opus, gpt-5.4)",
    )
    maintain_parser.add_argument(
        "--stop-after-one",
        action="store_true",
        help="Run exactly one maintain task then exit",
    )
    subparsers.add_parser(
        "verify",
        help=(
            "Run the sanctioned scoped test verdict against the current "
            "task's edits (in-session adapter; exits non-zero on no-signal)"
        ),
    )
    revision_parser = subparsers.add_parser(
        "revise-plan", help="Stage or apply an explicit plan revision"
    )
    revision_mode = revision_parser.add_mutually_exclusive_group(required=True)
    revision_mode.add_argument("--candidate", type=Path)
    revision_mode.add_argument("--apply", dest="apply_revision", type=Path)
    recover_parser = subparsers.add_parser(
        "recover",
        help="Inspect unresolved completion evidence without replaying work",
    )
    recover_parser.add_argument("--acknowledge", metavar="ID", help="Record manual reconciliation")
    recover_parser.add_argument("--reason", help="Describe Git, plan, and ledger reconciliation")
    subparsers.add_parser(
        "ack-orchestra-override",
        help=(
            "Acknowledge the project-local .orchestra/config.json so the "
            "override banner is silenced until the file changes"
        ),
    )
    waive_parser = subparsers.add_parser(
        "waive",
        help=(
            "Record an explicit, logged test-verification waiver for a "
            "changed input that cannot be coverage-proven (appends to "
            ".mcloop/test-verification-waivers.jsonl)"
        ),
    )
    waive_parser.add_argument(
        "--input",
        required=True,
        dest="waive_input",
        help="The changed input (file path) being waived",
    )
    waive_parser.add_argument(
        "--reason",
        required=True,
        dest="waive_reason",
        help="Why the change cannot be verified by a test / coverage",
    )
    moved = _prescan_maintain_parent_flags(sys.argv[1:])
    if moved is not None:
        parser.error(
            f"{moved} belongs to the maintain subcommand. "
            f"Write `mcloop maintain {moved} ...` instead."
        )
    args = parser.parse_args()

    # Parent-level loop flags configure the bare-loop action. They
    # are ignored by every subcommand. Reject them when a subcommand
    # is present so users don't get silent acceptance of flags that
    # do nothing.
    _LOOP_ONLY_FLAGS: dict[str, tuple[str, object]] = {
        # attr_name: (cli_form, default_value)
        "dry_run": ("--dry-run", False),
        "max_retries": ("--max-retries", 3),
        "model": ("--model", None),
        "cli": ("--cli", None),
        "fallback_model": ("--fallback-model", None),
        "no_audit": ("--no-audit", False),
        "reviewer": ("--reviewer", False),
        "allow_web_tools": ("--allow-web-tools", False),
        "stop_after_stage": ("--stop-after-stage", False),
        "stop_after_one": ("--stop-after-one", False),
        "timeout": ("--timeout", None),
        "retry": ("--retry", False),
        "retry_task": ("--retry-task", None),
        "no_plan_ledger": ("--no-plan-ledger", False),
        "no_auto_reauthor": ("--no-auto-reauthor", False),
    }
    # `investigate` is excluded transitionally: _cmd_investigate
    # forwards parent-level --model / --fallback-model to the spawned
    # child mcloop process until those flags move onto the investigate
    # subparser in a follow-up.
    _TRANSITIONAL_PARENT_FLAG_CONSUMERS = {"investigate"}
    # Flags now declared on a subparser are owned by that subparser;
    # the pre-subcommand spelling is rejected upstream by the argv
    # prescan, so post-parse values for these attrs reflect the
    # canonical (subparser-level) form and must not trip the gate.
    _SUBPARSER_OWNED: dict[str, set[str]] = {
        "maintain": {"cli", "model", "stop_after_one"},
    }
    if args.command is not None and args.command not in _TRANSITIONAL_PARENT_FLAG_CONSUMERS:
        owned = _SUBPARSER_OWNED.get(args.command, set())
        bad: list[str] = []
        for attr, (cli_form, default) in _LOOP_ONLY_FLAGS.items():
            if attr in owned:
                continue
            if getattr(args, attr, default) != default:
                bad.append(cli_form)
        # The sync/install/uninstall subparsers declare their OWN
        # --dry-run, which is the canonical scope. argparse stores
        # the subcommand's value at args.dry_run after dispatch, so
        # presence of a subcommand-level --dry-run is indistinguishable
        # from a parent-level one. Drop --dry-run from `bad` when the
        # active subcommand legitimately supports it.
        if args.command in ("sync", "install", "uninstall") and "--dry-run" in bad:
            bad.remove("--dry-run")
        if bad:
            parser.error(
                f"the following flags only apply to the bare-loop "
                f"action and are not valid with subcommand "
                f"{args.command!r}: " + ", ".join(sorted(bad))
            )

    return args


def _cmd_ack_orchestra_override(project_dir: Path) -> None:
    """Acknowledge the project-local Orchestra config override.

    Computes the sha256 fingerprint of
    ``<project_dir>/.orchestra/config.json`` and writes it to
    ``<project_dir>/.mcloop/orchestra-override-ack``. Subsequent mcloop
    runs suppress the override banner as long as the local config
    bytes match the recorded fingerprint. An edit to the local config
    invalidates the ack and the banner returns until the user re-runs
    this subcommand.

    Exits non-zero if the project does not have a local override file
    (there is nothing to acknowledge).
    """
    from mcloop.orchestra_override import (
        fingerprint,
        project_orchestra_config_path,
        write_ack,
    )

    config_path = project_orchestra_config_path(project_dir)
    if not config_path.is_file():
        print(
            "ack-orchestra-override: no project-local "
            ".orchestra/config.json found; nothing to acknowledge",
            file=sys.stderr,
        )
        sys.exit(1)
    digest = fingerprint(config_path)
    written = write_ack(project_dir, digest)
    print(
        f"Acknowledged {config_path}. Banner silenced until the file changes. Ack file: {written}"
    )


def _cmd_verify(project_dir: Path) -> None:
    """Run the sanctioned in-session scoped test verdict.

    Thin dispatch to ``verify_cmd.run_verify``: prints the message and
    exits with its status code so the inner agent cannot reinterpret raw
    pytest output. Exits 0 only on a valid passing scoped run; non-zero
    on any failure, no-signal, or fail-closed condition.
    """
    from mcloop.verify_cmd import run_verify

    exit_code, message = run_verify(project_dir)
    stream = sys.stdout if exit_code == 0 else sys.stderr
    print(message, file=stream, flush=True)
    sys.exit(exit_code)


def _cmd_waive(project_dir: Path, *, changed_input: str, reason: str) -> None:
    """Record an explicit test-verification waiver and report it.

    Resolves the task label from ``MCLOOP_TASK_LABEL`` (set by the loop
    when a task session runs) and the pre-edit baseline SHA from
    ``.mcloop/task-baseline``. The waiver is keyed on the input plus that
    baseline so it applies only to the snapshot it was granted for. The
    record is appended to ``.mcloop/test-verification-waivers.jsonl`` so
    every gate bypass leaves an auditable trail.
    """
    import os

    from mcloop.git_ops import _read_task_baseline
    from mcloop.waivers import record_waiver

    task_label = os.environ.get("MCLOOP_TASK_LABEL", "")
    baseline = _read_task_baseline(project_dir)
    record = record_waiver(
        project_dir,
        task_label=task_label,
        changed_input=changed_input,
        baseline_sha=baseline,
        reason=reason,
    )
    print(
        formatting.system_msg(
            "Recorded test-verification waiver for "
            f"{record['changed_input']} (baseline {record['baseline_sha'][:12] or 'none'})"
        ),
        flush=True,
    )


def _cmd_wrap(project_dir: Path) -> None:
    """Instrument the project's source files with error-catching hooks."""
    from mcloop.wrap import wrap_project

    try:
        language, entry = wrap_project(project_dir)
    except ValueError as exc:
        print(f"wrap: {exc}", file=sys.stderr)
        sys.exit(1)
    print(f"Instrumented {entry.relative_to(project_dir)} ({language})")
    print("Canonical wrappers saved to .mcloop/wrap/")


def _cmd_audit(checklist_path: Path, model: str | None = None) -> None:
    """Launch a Claude Code session to audit the codebase."""
    from mcloop.audit import AUDIT_REPORT_FILE

    project_dir = checklist_path.parent
    _kill_orphan_sessions(project_dir)
    _ensure_git(project_dir)
    log_dir = project_dir / "logs"
    report_path = project_dir / AUDIT_REPORT_FILE
    report_path.parent.mkdir(parents=True, exist_ok=True)
    existing = report_path.read_text() if report_path.exists() else ""
    result = run_audit(project_dir, log_dir, model=model, existing_bugs=existing)
    if not result.success:
        print(f"audit: session exited with code {result.exit_code}", file=sys.stderr)
        sys.exit(result.exit_code)
    if report_path.exists():
        print(report_path.read_text())
    else:
        print("audit: audit report was not written", file=sys.stderr)


def _cmd_maintain(
    project_dir: Path,
    cli: str | None = None,
    model: str | None = None,
    stop_after_one: bool = False,
) -> None:
    """Run maintain mode: check and enforce MAINTAIN.md invariants."""
    from mcloop.install_cmd import _load_mcloop_config

    maintain_path = project_dir / "MAINTAIN.md"
    if not maintain_path.exists():
        print("MAINTAIN.md not found", file=sys.stderr)
        sys.exit(1)
    resolved_cli = cli or _load_mcloop_config().get("cli", "claude")
    summary = run_maintain(
        maintain_path, cli=resolved_cli, model=model, stop_after_one=stop_after_one
    )
    if summary.failed > 0:
        sys.exit(1)


def _check_user_input() -> str:
    """Non-blocking check for user input typed between tasks.

    Reads any lines the user typed while a task was running.
    Returns the collected text, or empty string if nothing was typed.
    """
    if not sys.stdin.isatty():
        return ""
    lines: list[str] = []
    try:
        while select.select([sys.stdin], [], [], 0)[0]:
            line = sys.stdin.readline()
            if not line:
                break
            lines.append(line.rstrip("\n"))
    except (OSError, ValueError):
        return ""
    return "\n".join(lines).strip()


def _run_build(project_dir: Path) -> BuildResult:
    """Run the auto-detected or configured build command."""
    build_cmd = detect_build(project_dir)
    if not build_cmd:
        return BuildResult(ran=False, passed=True)
    print(
        formatting.system_msg(f"Building: {build_cmd}"),
        flush=True,
    )
    try:
        parts = shlex.split(build_cmd)
    except ValueError:
        print(formatting.error_msg(f"Malformed build command: {build_cmd}"), flush=True)
        return BuildResult(ran=True, passed=False, command=build_cmd)
    try:
        result = subprocess.run(
            parts,
            cwd=project_dir,
            capture_output=True,
            text=True,
            timeout=600,
        )
        combined_output = result.stdout + result.stderr
        if result.returncode == 0:
            print(formatting.system_msg("Build succeeded"), flush=True)
            return BuildResult(ran=True, passed=True, command=build_cmd)
        else:
            print(
                formatting.error_msg(f"Build failed (exit {result.returncode})"),
                flush=True,
            )
            _print_error_tail(combined_output)
            return BuildResult(ran=True, passed=False, command=build_cmd, output=combined_output)
    except Exception as e:
        print(formatting.error_msg(f"Build error: {e}"), flush=True)
        return BuildResult(ran=True, passed=False, command=build_cmd, output=str(e))


def _maybe_auto_wrap(project_dir: Path) -> None:
    """Auto-inject crash handlers after first task producing a runnable app.

    Triggered once: when detect_run() returns a command and no canonical
    wrappers exist yet in .mcloop/wrap/.
    """
    if display.candidate():
        return
    from mcloop.wrap import wrap_project

    # Already wrapped — canonical wrappers exist
    wrap_dir = project_dir / ".mcloop" / "wrap"
    if wrap_dir.is_dir() and any(wrap_dir.iterdir()):
        return

    # Not a runnable app (yet)
    run_cmd = detect_run(project_dir)
    if not run_cmd:
        return

    try:
        wrap_project(project_dir)
    except ValueError:
        return

    print("Injected crash handlers.", flush=True)

    _stage_safe(project_dir, label="auto-wrap")
    _git(
        ["git", "commit", "-m", "Inject mcloop crash handlers"],
        cwd=project_dir,
        label="auto-wrap commit",
    )
    remote_result = _git(
        ["git", "remote"],
        cwd=project_dir,
        label="auto-wrap remote check",
    )
    from mcloop.display import publish_enabled

    if publish_enabled() and remote_result.stdout.strip():
        push_result = _git(
            ["git", "push"],
            cwd=project_dir,
            label="auto-wrap push",
            silent=True,
        )
        if push_result.returncode != 0:
            print(
                formatting.error_msg("Push after auto-wrap failed"),
                flush=True,
            )


def _reinject_wrappers(project_dir: Path) -> None:
    """Re-inject crash handler wrappers if markers were stripped.

    Called after each task commit. Checks whether .mcloop/wrap/
    canonical wrappers exist and the entry point still has intact
    markers. If markers are missing or damaged, re-injects from
    the canonical source and commits the fix.
    """
    if display.candidate():
        return
    from mcloop.wrap import (
        find_entry_point,
        has_markers,
        inject,
    )

    wrap_dir = project_dir / ".mcloop" / "wrap"
    if not wrap_dir.is_dir():
        return

    # Determine language from which canonical wrapper exists
    if (wrap_dir / "swift_wrapper.swift").exists():
        language = "swift"
    elif (wrap_dir / "python_wrapper.py").exists():
        language = "python"
    else:
        return

    entry = find_entry_point(project_dir, language)
    if entry is None:
        return

    try:
        content = entry.read_text()
    except OSError:
        return

    if has_markers(content, language):
        return

    # Markers missing — re-inject
    print(
        formatting.system_msg("Re-injecting crash handler wrappers"),
        flush=True,
    )
    if entry.resolve() != entry.absolute():
        raise ValueError("Cannot reinject through a symbolic link.")
    restored = inject(content, language, depth=len(entry.relative_to(project_dir).parts) - 1)
    entry.write_text(restored)
    _stage_safe(project_dir, label="reinject")
    _git(
        ["git", "commit", "-m", "Re-inject mcloop crash handlers"],
        cwd=project_dir,
        label="reinject commit",
    )
    remote_result = _git(
        ["git", "remote"],
        cwd=project_dir,
        label="reinject remote check",
    )
    from mcloop.display import publish_enabled

    if publish_enabled() and remote_result.stdout.strip():
        push_result = _git(
            ["git", "push"],
            cwd=project_dir,
            label="reinject push",
            silent=True,
        )
        if push_result.returncode != 0:
            print(
                formatting.error_msg("Push after re-injection failed"),
                flush=True,
            )
