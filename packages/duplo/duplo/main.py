from __future__ import annotations

# mcloop:wrap:begin
import hashlib as _mcloop_hashlib
import json as _mcloop_json
import logging as _mcloop_logging
import signal as _mcloop_signal
import sys as _mcloop_sys
import traceback as _mcloop_traceback
from datetime import datetime as _mcloop_datetime, timezone as _mcloop_tz
from pathlib import Path as _mcloop_Path
from typing import Any


class _McloopState:
    _providers: list[Any] = []
    _last_action = ""

    @classmethod
    def register(cls, provider):
        cls._providers.append(provider)

    @classmethod
    def record_action(cls, action):
        cls._last_action = str(action)

    @classmethod
    def snapshot(cls):
        result = {}
        for provider in cls._providers:
            try:
                result.update(provider())
            except Exception:
                pass
        return result

    @classmethod
    def last_action(cls):
        return cls._last_action


def _mcloop_setup_crash_handlers():
    error_dir = _mcloop_Path(".mcloop")
    error_path = error_dir / "errors.json"

    def _write_error(report):
        entries = []
        if error_path.exists():
            try:
                entries = _mcloop_json.loads(error_path.read_text())
            except (ValueError, OSError):
                pass
        trace = report.get("stack_trace", "")
        sig = report.get("signal", report.get("exception_type", ""))
        raw = f"{trace}{sig}".encode()
        report["id"] = _mcloop_hashlib.md5(raw).hexdigest()[:8]
        entries.append(report)
        try:
            error_dir.mkdir(parents=True, exist_ok=True)
            error_path.write_text(_mcloop_json.dumps(entries, indent=2) + "\n")
        except OSError:
            pass

    def _excepthook(exc_type, exc_value, exc_tb):
        frames = _mcloop_traceback.extract_tb(exc_tb)
        last = frames[-1] if frames else None
        local_vars = {}
        if exc_tb is not None:
            tb = exc_tb
            while tb.tb_next:
                tb = tb.tb_next
            local_vars = {
                k: repr(v) for k, v in tb.tb_frame.f_locals.items() if not k.startswith("_")
            }
        state = _McloopState.snapshot()
        state.update(local_vars)
        report = {
            "timestamp": _mcloop_datetime.now(_mcloop_tz.utc).isoformat(),
            "exception_type": exc_type.__name__,
            "description": str(exc_value),
            "stack_trace": "".join(
                _mcloop_traceback.format_exception(exc_type, exc_value, exc_tb)
            ),
            "source_file": last.filename if last else "",
            "line": last.lineno if last else 0,
            "app_state": state,
            "last_action": _McloopState.last_action(),
            "fix_attempts": 0,
        }
        _write_error(report)
        _loc = f"{last.filename}:{last.lineno}" if last else "unknown"
        _mcloop_sys.stderr.write(
            f"[McLoop] Crash captured: {exc_type.__name__} in {_loc}."
            f" Run mcloop from /Users/mhcoen/proj/duplo"
            f" to fix this bug.\n"
        )
        _mcloop_sys.__excepthook__(exc_type, exc_value, exc_tb)

    _mcloop_sys.excepthook = _excepthook

    def _signal_handler(signum, frame):
        source = ""
        lineno = 0
        if frame is not None:
            source = frame.f_code.co_filename
            lineno = frame.f_lineno
        # Avoid calling provider closures in signal context
        # (they may hold locks or do I/O). Read raw state only.
        try:
            state = dict(_McloopState.snapshot())
        except Exception:
            state = {}
        report = {
            "timestamp": _mcloop_datetime.now(_mcloop_tz.utc).isoformat(),
            "signal": signum,
            "exception_type": "Signal",
            "description": f"Received signal {signum}",
            "stack_trace": "".join(_mcloop_traceback.format_stack(frame)),
            "source_file": source,
            "line": lineno,
            "app_state": state,
            "last_action": _McloopState.last_action(),
            "fix_attempts": 0,
        }
        try:
            _write_error(report)
        except Exception:
            pass
        _loc = f"{source}:{lineno}" if source else "unknown"
        try:
            _mcloop_sys.stderr.write(
                f"[McLoop] Crash captured: Signal {signum} in {_loc}."
                f" Run mcloop from /Users/mhcoen/proj/duplo"
                f" to fix this bug.\n"
            )
        except Exception:
            pass
        _mcloop_signal.signal(signum, _mcloop_signal.SIG_DFL)
        import os

        os.kill(os.getpid(), signum)

    for _sig in (
        _mcloop_signal.SIGSEGV,
        _mcloop_signal.SIGABRT,
    ):
        try:
            _mcloop_signal.signal(_sig, _signal_handler)
        except OSError:
            pass

    class _McloopLogHandler(_mcloop_logging.Handler):
        def emit(self, record):
            if record.exc_info and record.exc_info[1] is not None:
                exc_type, exc_value, exc_tb = record.exc_info
                frames = _mcloop_traceback.extract_tb(exc_tb)
                last = frames[-1] if frames else None
                local_vars = {}
                if exc_tb is not None:
                    tb = exc_tb
                    while tb.tb_next:
                        tb = tb.tb_next
                    local_vars = {
                        k: repr(v)
                        for k, v in tb.tb_frame.f_locals.items()
                        if not k.startswith("_")
                    }
                state = _McloopState.snapshot()
                state.update(local_vars)
                report = {
                    "timestamp": _mcloop_datetime.now(_mcloop_tz.utc).isoformat(),
                    "exception_type": exc_type.__name__,
                    "description": str(exc_value),
                    "stack_trace": "".join(
                        _mcloop_traceback.format_exception(exc_type, exc_value, exc_tb)
                    ),
                    "source_file": last.filename if last else "",
                    "line": last.lineno if last else 0,
                    "app_state": state,
                    "last_action": _McloopState.last_action(),
                    "fix_attempts": 0,
                }
                _write_error(report)

    handler = _McloopLogHandler()
    handler.setLevel(_mcloop_logging.ERROR)
    _mcloop_logging.getLogger().addHandler(handler)


# mcloop:wrap:end

"""Duplo CLI entry point.

The heavy lifting lives in :mod:`duplo.pipeline` (orchestration) and
:mod:`duplo.status` (display).  This module is only argument parsing,
subcommand dispatch, and signal/crash handler wiring.
"""

import argparse
import os
import signal
import sys
from pathlib import Path

from duplo import call_log
from duplo import pipeline as _pipeline
from duplo.diagnostics import print_summary as diagnostics_print_summary
from duplo.migration import _check_migration
from duplo.screenshotter import save_reference_screenshots  # noqa: F401  # legacy re-export
from duplo.selector import select_features, select_issues  # noqa: F401  # legacy re-export

_DUPLO_JSON = ".duplo/duplo.json"
# Files that are project artifacts, not user-provided reference materials.
_PROJECT_FILES = {
    "PLAN.md",
    "CLAUDE.md",
    "README.md",
    "ISSUES.md",
    "NOTES.md",
    "SPEC.md",
    "SOFTWARE_DESIGN.md",
}


def main() -> None:
    _mcloop_setup_crash_handlers()
    from orchestra.billing import BillingError, cli_billing

    try:
        with cli_billing():
            _cli_main()
    except BillingError as exc:
        raise SystemExit(str(exc)) from exc


def _cli_main() -> None:
    """Run duplo from the current directory.

    First run (no ``.duplo/duplo.json``): scan for reference materials,
    fetch URLs, extract features, generate roadmap and plan, build.

    Subsequent runs: resume interrupted phases or advance to the next one.
    """
    if len(sys.argv) > 1 and sys.argv[1] == "recover":
        from duplo.file_ops import recover

        recovery_parser = argparse.ArgumentParser(prog="duplo recover")
        recovery_parser.add_argument("--acknowledge", metavar="ID")
        recovery_parser.add_argument("--reason")
        recovery_args = recovery_parser.parse_args(sys.argv[2:])
        from bob_tools.json_state import StateError

        try:
            recover(Path.cwd(), recovery_args.acknowledge, recovery_args.reason)
        except (StateError, OSError) as exc:
            print(str(exc), file=sys.stderr)
            sys.exit(6)
        return

    # Establish the per-run log directory (.duplo/logs/<run_id>/) at process
    # start so every LLM call this process makes is recorded.
    call_log.start_run()

    if len(sys.argv) > 1 and sys.argv[1] == "revise-plan":
        from duplo.plan_revision import DEFAULT_OBJECTIVE, generate_revision
        from bob_tools.json_state import StateError
        from bob_tools.planfile import PlanValidationError
        from orchestra.errors import OrchestraError

        revision_parser = argparse.ArgumentParser(prog="duplo revise-plan")
        revision_parser.add_argument("--objective", default=DEFAULT_OBJECTIVE)
        revision_parser.add_argument("--new-attempt", action="store_true")
        revision_parser.add_argument("--max-input-bytes", type=int, default=200_000)
        revision_parser.add_argument("--timeout", type=int, default=300)
        try:
            generate_revision(Path.cwd(), **vars(revision_parser.parse_args(sys.argv[2:])))
        except (StateError, PlanValidationError, OrchestraError, OSError, ValueError) as exc:
            print(f"duplo revise-plan: {exc}", file=sys.stderr)
            sys.exit(1)
        return

    if len(sys.argv) > 1 and sys.argv[1] == "design":
        from duplo.design_command import run_design
        from duplo.claude_cli import ClaudeCliError
        from duplo.plan_author_adapter import PlanAuthorError
        from bob_tools.json_state import StateError
        from bob_tools.planfile import PlanValidationError
        from orchestra.errors import OrchestraError

        design_parser = argparse.ArgumentParser(prog="duplo design")
        design_parser.add_argument(
            "--refresh", action="store_true", help="Review a new design revision."
        )
        design_parser.add_argument(
            "--discard-snapshots",
            action="store_true",
            help="Allow --refresh to drop previously approved desktop snapshots.",
        )
        design_parser.add_argument(
            "--plan",
            action="store_true",
            help="Generate or resume the phased implementation plan after design review.",
        )
        design_parser.add_argument(
            "--new-review-budget",
            action="store_true",
            help="Start a new call allowance while retaining previous review receipts.",
        )
        try:
            run_design(design_parser.parse_args(sys.argv[2:]))
        except (
            StateError,
            OrchestraError,
            OSError,
            ClaudeCliError,
            PlanAuthorError,
            PlanValidationError,
        ) as exc:
            print(f"duplo design: {exc}", file=sys.stderr)
            sys.exit(1)
        return

    # Check for subcommands before parsing, since the default
    # mode uses a positional 'url' arg that would eat 'fix'/'investigate'/'init'.
    if len(sys.argv) > 1 and sys.argv[1] == "init":
        from duplo.init import run_init

        init_parser = argparse.ArgumentParser(
            prog="duplo init",
            description="Initialize a new duplo project (writes SPEC.md and ref/).",
        )
        init_parser.add_argument(
            "url",
            nargs="?",
            default=None,
            help="Product URL (must start with http:// or https://).",
        )
        init_parser.add_argument(
            "--from-description",
            dest="from_description",
            default=None,
            metavar="PATH",
            help="Path to a prose description file, or - for stdin.",
        )
        init_parser.add_argument(
            "--deep",
            action="store_true",
            default=False,
            help="Opt in to deep scraping during init.",
        )
        init_parser.add_argument(
            "--force",
            action="store_true",
            default=False,
            help="Overwrite an existing SPEC.md.",
        )
        init_args = init_parser.parse_args(sys.argv[2:])
        init_args.command = "init"
        # Defer URL validation to run_init when --from-description is
        # also set, so run_init can stack errors (invalid URL AND
        # missing description file) per INIT-design.md § "Both init
        # arguments invalid".
        if (
            init_args.url is not None
            and init_args.from_description is None
            and not init_args.url.startswith(("http://", "https://"))
        ):
            print(
                f"Error: {init_args.url!r} is not a valid URL.\n"
                "  URLs must start with http:// or https://.\n"
                "  To set up without a URL, run `duplo init` (no arguments)."
            )
            sys.exit(2)
        run_init(init_args)
        diagnostics_print_summary()
        return

    if len(sys.argv) > 1 and sys.argv[1] == "logs":
        from duplo.logs import LogsError, print_run_report

        logs_parser = argparse.ArgumentParser(
            prog="duplo logs",
            description=(
                "Summarize a duplo run's LLM-call log: each call_site in "
                "order with model, path, duration, and token counts, plus "
                "a run total. Read-only over .duplo/logs/<run_id>/."
            ),
        )
        logs_parser.add_argument(
            "run_id",
            nargs="?",
            default=None,
            metavar="RUN_ID",
            help="Run id to summarize (default: the most recent run).",
        )
        logs_parser.add_argument(
            "--dir",
            dest="target_dir",
            default=".",
            metavar="PATH",
            help="Project directory holding .duplo/logs (default: cwd).",
        )
        logs_args = logs_parser.parse_args(sys.argv[2:])
        try:
            print_run_report(target_dir=logs_args.target_dir, run_id=logs_args.run_id)
        except LogsError as exc:
            print(f"duplo logs: {exc}", file=sys.stderr)
            sys.exit(1)
        return

    if len(sys.argv) > 1 and sys.argv[1] == "reauthor":
        from duplo.reauthor import (
            LineageValidationError,
            ReauthorError,
            default_ledger_dir,
            reauthor_plan,
        )

        reauthor_parser = argparse.ArgumentParser(
            prog="duplo reauthor",
            description=(
                "Re-author PLAN.md against the Plan Ledger when a "
                "threshold crossing warrants reframing."
            ),
        )
        reauthor_parser.add_argument(
            "--plan",
            dest="plan",
            default="PLAN.md",
            metavar="PATH",
            help="Path to existing PLAN.md (default: ./PLAN.md).",
        )
        reauthor_parser.add_argument(
            "--ledger-dir",
            dest="ledger_dir",
            default=None,
            metavar="PATH",
            help=("Path to the Plan Ledger directory (default: ./.duplo/ledger)."),
        )
        reauthor_parser.add_argument(
            "crossing_event_id",
            metavar="EVENT_ID",
            help=("event_id of the threshold_crossed event that triggered this re-author."),
        )
        reauthor_parser.add_argument(
            "--out",
            dest="out",
            default=None,
            metavar="PATH",
            help="Write the new plan to PATH (default: overwrite --plan).",
        )
        reauthor_parser.add_argument(
            "--council-config",
            dest="council_config",
            default=None,
            metavar="PATH",
            help=("Optional .orchestra/config.json forwarded to the council invocation."),
        )
        reauthor_args = reauthor_parser.parse_args(sys.argv[2:])

        plan_path = Path(reauthor_args.plan)
        ledger_dir = (
            Path(reauthor_args.ledger_dir)
            if reauthor_args.ledger_dir
            else default_ledger_dir(Path.cwd())
        )
        out_path = Path(reauthor_args.out) if reauthor_args.out else None
        council_config_path = (
            Path(reauthor_args.council_config) if reauthor_args.council_config else None
        )

        try:
            result = reauthor_plan(
                plan_path=plan_path,
                ledger_dir=ledger_dir,
                crossing_event_id=reauthor_args.crossing_event_id,
                out_path=out_path,
                council_config_path=council_config_path,
            )
        except (ReauthorError, LineageValidationError) as exc:
            print(f"reauthor failed: {exc}", file=sys.stderr)
            sys.exit(1)

        print(f"Wrote {result.new_plan_path}")
        print(f"Lifecycle events emitted: {len(result.lifecycle_event_ids)}")
        print(f"plan_reauthored event_id: {result.plan_reauthored_event_id}")
        diagnostics_print_summary()
        return

    if len(sys.argv) > 1 and sys.argv[1] in ("fix", "investigate"):
        subcmd = sys.argv[1]
        fix_parser = argparse.ArgumentParser(
            prog=f"duplo {subcmd}",
            description=(
                "Diagnose uncertain causes, observed wrongness without a captured crash."
                if subcmd == "investigate"
                else "Append fix tasks to PLAN.md for known bugs or failures."
            ),
        )
        fix_parser.add_argument(
            "bugs",
            nargs="*",
            help="Bug descriptions (one per argument). Use quotes for multi-word.",
        )
        fix_parser.add_argument(
            "--file",
            "-f",
            dest="bug_file",
            default=None,
            help="Read bug descriptions from a file (one per paragraph, blank-line separated).",
        )
        fix_parser.add_argument(
            "--screenshot",
            "-s",
            action="store_true",
            default=False,
            help="Capture a screenshot of the running app for context.",
        )
        fix_parser.add_argument(
            "--images",
            nargs="+",
            default=None,
            metavar="PATH",
            help="User-supplied screenshot files showing the bug.",
        )
        args = fix_parser.parse_args(sys.argv[2:])
        args.command = subcmd
        # 'duplo investigate' implies --investigate.
        if subcmd == "investigate":
            args.investigate = True
    else:
        parser = argparse.ArgumentParser(
            description=(
                "Duplicate an app from reference materials or a product URL. "
                "Without a subcommand, duplo resumes the current project or "
                "prompts for `duplo init` if none exists."
            ),
            formatter_class=argparse.RawDescriptionHelpFormatter,
            epilog=(
                "subcommands:\n"
                "  init [URL]            Initialize a new project: writes SPEC.md and ref/.\n"
                "                        Flags: --from-description PATH, --deep, --force.\n"
                "  fix [BUGS...]         Append fix tasks for known bugs/failures.\n"
                "                        Flags: --file/-f PATH, --screenshot/-s,\n"
                "                        --images PATH...\n"
                "  investigate [OBS...]  Diagnose uncertain causes (no crash needed).\n"
                "                        Flags: --file/-f PATH, --screenshot/-s,\n"
                "                        --images PATH...\n"
                "  revise-plan          Generate a reviewed revision of pending work.\n"
                "  reauthor EVENT_ID     Re-author PLAN.md against the Plan Ledger.\n"
                "                        EVENT_ID is the threshold_crossed event id.\n"
                "                        Flags: --plan PATH, --ledger-dir PATH,\n"
                "                        --out PATH, --council-config PATH.\n"
                "  recover               Inspect interrupted file operations.\n"
                "                        Flags: --acknowledge ID --reason TEXT.\n"
                "  logs [RUN_ID]         Summarize a run's LLM-call log (per call_site:\n"
                "                        model, path, duration, tokens; with a total).\n"
                "                        Flags: --dir PATH.\n"
                "\n"
                "Run `duplo <subcommand> --help` for full per-subcommand help."
            ),
        )
        parser.add_argument(
            "url",
            nargs="?",
            default=None,
            help="Product URL to duplicate (e.g. https://numi.app)",
        )
        council_group = parser.add_mutually_exclusive_group()
        council_group.add_argument(
            "--use-council",
            dest="use_council",
            action="store_true",
            default=None,
            help=(
                "Author plans via Orchestra's council_four workflow "
                "(framer + 4 proposers + synthesizer). Roughly 6 LLM "
                "calls per phase plan; 3-4x wall-clock vs the legacy "
                "single-actor mode."
            ),
        )
        council_group.add_argument(
            "--no-council",
            dest="use_council",
            action="store_false",
            help=(
                "Force the legacy single-actor plan-author path even "
                "when DUPLO_USE_COUNCIL is set in the environment."
            ),
        )
        parser.add_argument(
            "--council-config",
            dest="council_config",
            default=None,
            metavar="PATH",
            help=(
                "Path to an alternate .orchestra/config.json used "
                "only by the council path. Implies --use-council."
            ),
        )
        args = parser.parse_args()
        args.command = None
        if args.council_config is not None and args.use_council is None:
            args.use_council = True
        from duplo import council as _council

        if args.use_council is not None:
            _council.set_enabled(args.use_council)
        if args.council_config is not None:
            _council.set_config_path(args.council_config)

    def _handle_signal(signum, frame):
        print("\nInterrupted.", flush=True)
        os._exit(130)

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTSTP, _handle_signal)

    from duplo.file_ops import project_owner, require_reconciled

    require_reconciled(Path.cwd())

    # A fresh directory remains a read-only invitation to initialize.
    if (
        args.command not in ("fix", "investigate")
        and not Path(_DUPLO_JSON).exists()
        and not Path("SPEC.md").exists()
    ):
        _check_migration(Path.cwd())
        print("No SPEC.md found. Run `duplo init` first to create SPEC.md.")
        sys.exit(0)

    with project_owner(Path.cwd()):
        duplo_path = Path(_DUPLO_JSON)

        if args.command in ("fix", "investigate"):
            if not duplo_path.exists():
                print("No duplo project found. Run duplo first to initialize.")
                sys.exit(1)
            _pipeline._fix_mode(args)
        else:
            _check_migration(Path.cwd())
            spec_path = Path.cwd() / "SPEC.md"
            if spec_path.exists():
                if args.url:
                    print("Project already initialized. URL argument ignored.")
                from duplo.software_design import SoftwareDesignError

                try:
                    _pipeline._subsequent_run()
                except SoftwareDesignError as exc:
                    print(f"duplo: {exc}", file=sys.stderr)
                    sys.exit(1)
            elif not duplo_path.exists():
                print("No SPEC.md found. Run `duplo init` first to create SPEC.md.")
                sys.exit(0)
            else:
                # duplo.json exists but SPEC.md does not - migration check
                # should have caught this. Defensive fallback in case the
                # migration signals ever diverge.
                print(
                    "No SPEC.md found. Run `duplo init` first to create SPEC.md.",
                    file=sys.stderr,
                )
                sys.exit(1)

    diagnostics_print_summary()
