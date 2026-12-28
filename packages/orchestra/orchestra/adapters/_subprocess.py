"""Subprocess invocation, output capture, and logging helpers.

Orchestra, McLoop and Duplo share the environment and provider rules here.

- minimal environment via ``PASSTHROUGH_VARS`` plus billing-mode
  injection (``api``, ``openrouter``) and third-party model provider
  routing (deepseek, kimi, openai, etc.) per ``_apply_provider_env``,
- stream-json line-by-line output capture with head-and-tail
  truncation,
- monotonic-clock timeout that exit-codes TIMEOUT_KILL_EXIT and kills
  the process group,
- ``.mcloop/active-pid`` publishing plus a watchdog subprocess that
  kills the inner CLI if mcloop dies,
- ``.mcloop/pending`` Telegram-approval polling with a ``denied``
  short-circuit that returns exit code 1,
- a per-invocation log file with the same prologue mcloop writes.

The orchestra executor enforces its own per-state timeout above this
layer; the wall-clock cap inside ``run_session`` is a defence in depth
matching mcloop's invariants.
"""

from __future__ import annotations

import collections
import json as _json
import os
import queue
import re
import shlex
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from bob_tools.timing import approval_waiting, observe_approvals

from orchestra import billing

# Shared with McLoop and Duplo. Never inherit the whole parent environment.
PASSTHROUGH_VARS: frozenset[str] = frozenset(
    {
        "PATH",
        "HOME",
        "TERM",
        "LANG",
        "LC_ALL",
        "TMPDIR",
        "USER",
        "LOGNAME",
        "SHELL",
        "XDG_CACHE_HOME",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "COLORTERM",
        "FORCE_COLOR",
        "NO_COLOR",
        "RTK_DB_PATH",
        "RTK_TEE",
        "RTK_TEE_DIR",
        # The vendor's own setting for which signed-in account a client uses.
        # A folder path, not a credential. Without it a run would silently
        # use a different account from the one its caller chose.
        "CODEX_HOME",
        "CLAUDE_CONFIG_DIR",
        # Standard proxy environment. Not a credential in the excluded
        # sense: in a proxied environment (a sandboxed agent session, a
        # corporate network) the child CLI has NO network at all without
        # these, and every call surfaces as an opaque ConnectionRefused
        # after retries (the 2026-07-02 writer draft run). Hosts that need
        # no proxy simply ignore them.
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "no_proxy",
        "all_proxy",
    }
)

# Short third-party model aliases.
MODEL_PROVIDERS: dict[str, str] = {
    "deepseek-v4-pro": "deepseek",
    "deepseek-v4-flash": "deepseek",
    "kimi-k3.1-pro": "moonshotai",
    "kimi-k3": "moonshotai",
    "kimi-k2.7-code": "moonshotai",
    "kimi-k2.6": "moonshotai",
}

# Provider prefixes recognized in fully-qualified model slugs.
THIRD_PARTY_PREFIXES: tuple[str, ...] = ("deepseek/", "moonshotai/", "openai/", "anthropic/", "z-ai/")

DEFAULT_PROVIDER_BASE_URL: str = "https://openrouter.ai/api"

DEFAULT_TIMEOUT_S: int = 3600
"""Hard wall-clock cap. Defense against runaway sessions that produce
output but never finish. Substantive editor/verify tasks routinely
cross 30 minutes of real work; the idle timeout below is the actual
"stuck or alive" detector."""

IDLE_TIMEOUT_S: float = 600.0
"""Kill the session if no stream event has arrived in this many
seconds. The reader thread sees every line the inner CLI emits, so
no progress on that channel is a true "stuck" signal — distinct from
"working slowly". Prevents the wall-clock cap from punishing
legitimate long-but-progressing work."""

PERMISSION_KILL_EXIT: int = -104
TIMEOUT_KILL_EXIT: int = -102
"""Sentinel exit code for a run_session wall-clock kill. Deliberately
outside the kernel signal range (Popen reports a signal-killed child as
``-signum``, and no platform defines a signal anywhere near 102), so a
child that dies from a REAL SIGINT (-2) or SIGQUIT (-3) can never be
mistaken for one of our own kills. The old -2/-3 sentinels collided
with exactly those signals, misclassifying externally-killed runs as
timeouts and retrying deliberately-cancelled work."""

IDLE_KILL_EXIT: int = -103
"""Sentinel exit code for a run_session idle-timeout kill. Same
non-signal-range rationale as :data:`TIMEOUT_KILL_EXIT`."""


def timeout_s_from_ms(timeout_ms: int | None, default_s: int) -> int:
    """Convert a request's ``timeout_ms`` to whole seconds for ``run_session``.

    Ceil-divides so a sub-second cap can never truncate to 0, and
    floors any explicit cap at 1s (``run_session`` rejects a
    non-positive timeout outright; "no wall-clock cap" is spelled
    ``None``). Returns *default_s* when no cap was requested. Shared by
    every adapter's ``prepare`` so the conversion cannot drift per
    adapter.
    """
    if timeout_ms is None:
        return default_s
    return max(1, (timeout_ms + 999) // 1000)


def verdict_for_exit_code(exit_code: int) -> str:
    """Map a run_session exit code to a runner verdict.

    Shared by all four real adapters (it interprets sentinels that
    ``run_session`` owns, so it lives beside them): ``complete`` on
    zero; ``timeout`` on either of run_session's own kill sentinels
    (:data:`TIMEOUT_KILL_EXIT` wall-clock, :data:`IDLE_KILL_EXIT`
    idle) — both are genuine timeouts because the session did not
    finish on its own and a retry is reasonable; ``error`` on any other
    nonzero, including ``130`` (a deliberate caller-initiated interrupt
    via ``set_interrupted`` — not a stuck session, so upstream retry
    logic must not relaunch a run the caller asked to abort) and
    negative signal codes from a child killed externally.
    """
    if exit_code == 0:
        return "complete"
    if exit_code in (TIMEOUT_KILL_EXIT, IDLE_KILL_EXIT):
        return "timeout"
    return "error"


PROGRESS_QUEUE_INTERVAL: float = 3.0
"""How long the reader thread blocks before checking the timeout."""

PROGRESS_DOT_INTERVAL: float = 3.0
"""Seconds between progress dots when the inner process is silent."""

_MAX_HEAD_LINES = 5_000
_MAX_TAIL_LINES = 45_000
_SENTINEL = object()

_MCLOOP_CONFIG_PATH: Path = Path.home() / ".mcloop" / "config.json"


# --------------------------------------------------------------------
# Live-activity surfacing
#
# The orchestra ``actor_progress`` ticker only knows elapsed time. For
# agent-routed sessions, the inner CLI emits ``tool_use`` blocks on the
# stream-json channel that describe what the agent is currently doing
# (Read /path/x, Edit /path/y, Bash some-cmd). The reader thread parses
# each line it consumes and updates the module-global activity string so
# the stateful progress reporter can surface it as a second line under
# the elapsed-time ticker without coupling the reporter to the
# subprocess module.
# --------------------------------------------------------------------


_activity_lock: threading.Lock = threading.Lock()
_current_activity: str = ""
_activity_at: float | None = None


def _clear_current_activity() -> None:
    global _current_activity, _activity_at
    with _activity_lock:
        _current_activity = ""
        _activity_at = None


def get_current_activity() -> str:
    """Return the most recent ``tool_use`` summary from the active
    session, or ``""`` if no session is running or no tool_use has been
    observed yet.

    Safe to call from any thread. The stateful progress reporter calls
    this from its watchdog-driven ``actor_progress`` handler to surface
    "currently doing X" beneath the elapsed-time line.
    """
    with _activity_lock:
        return _current_activity


def get_activity_with_age() -> tuple[str, float]:
    with _activity_lock:
        age = max(0.0, time.perf_counter() - _activity_at) if _activity_at is not None else 0.0
        return _current_activity, age


def _set_current_activity(summary: str) -> None:
    global _current_activity, _activity_at
    with _activity_lock:
        _current_activity = summary
        _activity_at = time.perf_counter()


def _format_tool_use_summary(block: dict[str, Any]) -> str:
    """Render a stream-json ``tool_use`` block as a short activity
    description.

    Picks the most useful single-line representation per known tool
    name (path for Read/Edit/Write/Glob, command for Bash, pattern for
    Grep). Unknown tools fall back to the bare tool name. Returns ``""``
    if the block has no usable name.
    """
    name = block.get("name")
    if not isinstance(name, str) or not name:
        return ""
    raw_input = block.get("input")
    inp: dict[str, Any] = raw_input if isinstance(raw_input, dict) else {}

    def _first(*keys: str) -> str:
        for key in keys:
            value = inp.get(key)
            if isinstance(value, str) and value:
                return value
        return ""

    if name in ("Read", "Edit", "Write", "NotebookEdit"):
        detail = _first("file_path", "notebook_path", "path")
    elif name == "Bash":
        detail = _first("command")
    elif name in ("Grep", "Glob"):
        detail = _first("pattern", "path")
    elif name == "WebFetch":
        detail = _first("url")
    elif name == "WebSearch":
        detail = _first("query")
    elif name == "TodoWrite":
        detail = ""
    else:
        detail = _first("command", "file_path", "path", "query", "pattern", "url")
    return f"{name} {detail}".strip() if detail else name


def _record_activity_from_line(line: str) -> None:
    """Parse one stream-json line and, if it announces a new tool_use,
    update the module-global current activity.

    Tolerant of non-JSON lines and unexpected shapes; never raises.
    """
    line = line.strip()
    if not line or not line.startswith("{"):
        return
    try:
        data = _json.loads(line)
    except (_json.JSONDecodeError, ValueError):
        return
    if not isinstance(data, dict):
        return
    if data.get("type") in (
        "item.started",
        "item.updated",
        "item.completed",
        "error",
        "turn.failed",
    ):
        from orchestra.adapters.activity import activity

        action = activity(line)
        if action is not None:
            _set_current_activity(action[1])
        return
    # Two shapes Claude Code emits for the same event:
    # - top-level ``{"type": "assistant", "message": {"content": [...]}}``
    # - ``{"type": "stream_event", "event": {"type": "content_block_start",
    #   "content_block": {"type": "tool_use", ...}}}``
    if data.get("type") == "assistant":
        message = data.get("message")
        if isinstance(message, dict):
            content = message.get("content")
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "tool_use":
                        summary = _format_tool_use_summary(block)
                        if summary:
                            _set_current_activity(summary)
                            return
    if data.get("type") == "stream_event":
        event = data.get("event")
        if isinstance(event, dict) and event.get("type") == "content_block_start":
            block = event.get("content_block")
            if isinstance(block, dict) and block.get("type") == "tool_use":
                summary = _format_tool_use_summary(block)
                if summary:
                    _set_current_activity(summary)


# --------------------------------------------------------------------
# Environment construction
# --------------------------------------------------------------------


_MCLOOP_ROLES: frozenset[str] = frozenset({"executor", "sync", "reviewer"})


def _load_mcloop_config() -> dict[str, Any]:
    """Load ``~/.mcloop/config.json``. Returns empty dict on missing
    or malformed file. Mirrors mcloop's ``_load_mcloop_config``."""
    if not _MCLOOP_CONFIG_PATH.exists():
        return {}
    try:
        loaded = _json.loads(_MCLOOP_CONFIG_PATH.read_text())
    except (_json.JSONDecodeError, OSError):
        return {}
    if not isinstance(loaded, dict):
        return {}
    return loaded


def load_role_config(role: str, source: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Return the per-role config block from ``~/.mcloop/config.json``.

    Lifted from mcloop ``load_role_config``. ``role`` must be one of
    ``executor``, ``sync``, ``reviewer``. The block typically carries
    ``base_url`` and ``auth_token_env`` overrides that
    ``apply_provider_env`` honors when routing third-party model
    aliases. Returns ``None`` when the role section is absent so
    callers can fall back to defaults.
    """
    if role not in _MCLOOP_ROLES:
        raise ValueError(f"unknown role: {role}")
    data = source if source is not None else _load_mcloop_config()
    block = data.get(role)
    if not isinstance(block, dict):
        return None
    return dict(block)


def provider_for_model(model: str) -> str | None:
    """Return third-party provider name for ``model`` or ``None``.

    Recognizes both fully-qualified slugs (``deepseek/deepseek-v4-pro``)
    and the short aliases listed in ``MODEL_PROVIDERS``. Lifted from
    mcloop's ``_provider_for_model``.
    """
    if not model:
        return None
    if model in MODEL_PROVIDERS:
        return MODEL_PROVIDERS[model]
    for prefix in THIRD_PARTY_PREFIXES:
        if model.startswith(prefix):
            return prefix.rstrip("/")
    return None


def provider_model_slug(model: str) -> str:
    """Expand a short alias (``kimi-k3.1-pro``) to its provider slug.

    """
    provider = MODEL_PROVIDERS.get(model)
    if provider and not model.startswith(provider + "/"):
        return f"{provider}/{model}"
    return model


def apply_provider_env(
    env: dict[str, str],
    model: str,
    executor: dict[str, Any] | None,
) -> None:
    """Mutate ``env`` with third-party provider variables for ``model``.

    No-op when ``model`` is empty or refers to a native Anthropic or
    Codex model.

    The ``executor`` config dict supports these keys:

    - ``base_url`` (str): provider base URL. Default OpenRouter.
    - ``auth_token_env`` (str): env var name to read the bearer token
      from. Default ``OPENROUTER_API_KEY``.
    - ``use_slug_model`` (bool): when True (default), the model name
      written into the subprocess env is prefixed with the provider
      slug (``moonshotai/kimi-k3.1-pro``). OpenRouter requires the prefix.
      Direct provider routing (Moonshot's anthropic-compat endpoint,
      DeepSeek's anthropic-compat endpoint) requires the bare model
      name; set ``use_slug_model: False`` for those.
    - ``claude_config_dir`` (str): path written into ``CLAUDE_CONFIG_DIR``
      so the subprocess uses an isolated config dir per provider.
      ``~`` is expanded. Optional. Direct-routing bindings set this to
      ``~/.claude-kimi`` or ``~/.claude-deepseek`` to prevent
      cross-contamination of conversation history, MCP configs, and
      permissions state across providers.
    - ``env_overrides`` permits tool search, thinking settings and a third-party profile.
    """
    config = executor or {}
    routed = provider_for_model(model) is not None
    overrides = config.get("env_overrides") or {}
    if isinstance(overrides, dict):
        allowed = {"ENABLE_TOOL_SEARCH", "DISABLE_INTERLEAVED_THINKING", "MAX_THINKING_TOKENS"}
        if routed:
            allowed.add("CLAUDE_CONFIG_DIR")
        if set(overrides) - allowed:
            raise billing.BillingError("Unsupported executor environment override")
    else:
        overrides = {}
    if not routed:
        env.update({k: str(v) for k, v in overrides.items()})
        return
    base_url = config.get("base_url") or DEFAULT_PROVIDER_BASE_URL
    auth_token_env = config.get("auth_token_env", "OPENROUTER_API_KEY")
    billing.check_routed_model(_load_mcloop_config(), model, base_url)
    if not isinstance(auth_token_env, str) or auth_token_env.upper().startswith(
        ("OPENAI_", "ANTHROPIC_", "CODEX_", "CLAUDE_")
    ):
        raise billing.BillingError("Use the third-party provider's own credential")
    auth_token = os.environ.get(auth_token_env, "")
    use_slug_model = config.get("use_slug_model", True)
    slug = provider_model_slug(model) if use_slug_model else model
    env["ANTHROPIC_BASE_URL"] = base_url
    if auth_token:
        env["ANTHROPIC_AUTH_TOKEN"] = auth_token
    env["ANTHROPIC_API_KEY"] = ""
    env["ANTHROPIC_MODEL"] = slug
    env["ANTHROPIC_DEFAULT_OPUS_MODEL"] = slug
    env["ANTHROPIC_DEFAULT_SONNET_MODEL"] = slug
    env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] = slug
    env["CLAUDE_CODE_SUBAGENT_MODEL"] = slug
    env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
    # Load tool definitions upfront for endpoints without deferred-tool support.
    env["ENABLE_TOOL_SEARCH"] = "false"
    claude_config_dir = config.get("claude_config_dir")
    if claude_config_dir:
        env["CLAUDE_CONFIG_DIR"] = os.path.expanduser(str(claude_config_dir))
    env.update({k: str(v) for k, v in overrides.items()})


def base_session_env(config: dict[str, Any], cli: str, task_label: str = "") -> dict[str, str]:
    """Select at most one native credential from an explicit user decision."""
    env = {k: os.environ[k] for k in PASSTHROUGH_VARS if k in os.environ}
    for key in ("CODEX_HOME", "CLAUDE_CONFIG_DIR"):
        if key in env and not os.path.isabs(env[key]):
            del env[key]  # Never resolve account folders relative to the project.
    if task_label:
        env["MCLOOP_TASK_LABEL"] = task_label
    if cli not in billing.PROVIDERS:
        return env
    choice = billing.mode(config, billing.PROVIDERS[cli])
    if choice == "api":
        if cli == "codex":
            env["CODEX_API_KEY"] = billing.credential("CODEX_API_KEY", "OPENAI_API_KEY")
        else:
            env["ANTHROPIC_API_KEY"] = billing.credential("ANTHROPIC_API_KEY")
    elif choice == "openrouter":
        if cli != "claude":
            raise billing.BillingError("Use a routed Claude Code model for OpenRouter")
        env["ANTHROPIC_BASE_URL"] = DEFAULT_PROVIDER_BASE_URL
        env["ANTHROPIC_AUTH_TOKEN"] = billing.credential("OPENROUTER_API_KEY")
        env["ANTHROPIC_API_KEY"] = ""
    return env


def build_session_env(
    *,
    task_label: str = "",
    cli: str = "claude",
    model: str | None = None,
    executor_config: dict[str, Any] | None = None,
) -> dict[str, str]:
    """Resolve the actual provider before selecting any credential."""
    routed = cli == "claude" and provider_for_model(model or "") is not None
    env = base_session_env(_load_mcloop_config(), "provider" if routed else cli, task_label)
    if model and cli == "claude":
        # Mirror mcloop's runner: when the caller has not supplied an
        # explicit executor_config, fall back to the executor section
        # of ~/.mcloop/config.json so DeepSeek, Kimi, OpenRouter, and
        # any other provider routing the user has configured actually
        # takes effect on the env passed to the subprocess.
        provider_cfg = (
            executor_config if executor_config is not None else load_role_config("executor")
        )
        apply_provider_env(env, model, provider_cfg)
    return env


# --------------------------------------------------------------------
# Process lifecycle helpers (PID file + watchdog) lifted from
# mcloop's ``_run_session``
# --------------------------------------------------------------------


def _publish_active_pid(cwd: Path, pid: int, pgid: int, cmd: list[str]) -> Path:
    pid_dir = cwd / ".mcloop"
    pid_dir.mkdir(exist_ok=True)
    pid_file = pid_dir / "active-pid"
    pid_file.write_text(
        _json.dumps(
            {
                "pid": pid,
                "pgid": pgid,
                "cmd": shlex.join(cmd),
                "started": datetime.now().isoformat(),
            }
        )
        + "\n"
    )
    return pid_file


def _start_watchdog(parent_pid: int, pgid: int, pid_file: Path) -> subprocess.Popen[bytes]:
    """Spawn a tiny shell watchdog that kills the inner CLI's process
    group when mcloop's PID disappears, then removes the PID file.

    Survives ``kill -9`` on the parent because it lives in its own
    session. Polls every two seconds. Lifted from mcloop's runner.
    """
    return subprocess.Popen(
        [
            "sh",
            "-c",
            f"while kill -0 {parent_pid} 2>/dev/null; do sleep 2; done; "
            f"kill -9 -{pgid} 2>/dev/null; "
            f"rm -f {shlex.quote(str(pid_file))}",
        ],
        start_new_session=True,
        env={"PATH": os.defpath},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _live_pending_approvals(pending_dir: Path) -> list[Path]:
    """Return pending-approval files whose hook process is still alive.

    The permission hook writes ``<pid>`` files into ``.mcloop/pending``
    while it waits for a Telegram response, and removes them on exit. A
    SIGKILL of the session's process group kills the hook before its
    cleanup runs, orphaning the file; honoring an orphan would freeze
    the idle clock forever, so stale entries (named by a dead pid) are
    pruned here. Files not named by a pid (except ``denied``, handled
    by the caller) are treated as live.
    """
    live: list[Path] = []
    try:
        entries = list(pending_dir.iterdir())
    except OSError:
        return live
    for pf in entries:
        if pf.name == "denied":
            continue
        try:
            pid = int(pf.name)
        except ValueError:
            live.append(pf)
            continue
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            try:
                pf.unlink(missing_ok=True)
            except OSError:
                pass
            continue
        except OSError:
            pass
        live.append(pf)
    return live


def _kill_watchdog(watchdog: subprocess.Popen[bytes] | None) -> None:
    if watchdog is None:
        return
    try:
        watchdog.kill()
        watchdog.wait()
    except OSError:
        pass


def _remove_pid_file(pid_file: Path) -> None:
    try:
        pid_file.unlink(missing_ok=True)
    except OSError:
        pass


# --------------------------------------------------------------------
# Output capture
# --------------------------------------------------------------------


def extract_final_text(stream_json_output: str) -> str:
    """Pull the assistant's final text out of a stream-json transcript.

    Claude Code is invoked with ``--output-format stream-json --verbose
    --include-partial-messages``, which emits one JSON record per
    line: hook events, init events, message_start, content_block_delta
    deltas, content_block_stop, message_stop, rate_limit events, and
    finally a ``{"type":"result","subtype":"success",...}`` record
    whose ``result`` field carries the final assistant text.

    Resolution order:

    1. The most recent record with ``type == "result"`` and a
       string-typed ``result`` field. Wins when the run completed
       cleanly and Claude Code emitted the canonical summary record.
       When an explicit ``max_tokens`` continuation ends with a result
       containing only the last fragment, include its preceding fragments.
    2. Concatenated ``text_delta`` text fields from every
       ``content_block_delta`` event in order. Used when the run
       crashed mid-stream and never produced a result record but did
       emit incremental text.
    3. The raw ``stream_json_output`` unchanged. Last resort when the
       output is not stream-json at all (e.g. an early subprocess
       failure that printed a traceback before any JSON).
    """
    if not stream_json_output:
        return ""
    last_result_text: str | None = None
    deltas: list[str] = []
    message_deltas: list[str] = []
    continuation_prefix: list[str] = []
    stop_reason: str | None = None
    saw_stream_json_record = False
    for line in stream_json_output.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = _json.loads(line)
        except _json.JSONDecodeError:
            continue
        if not isinstance(record, dict):
            continue
        saw_stream_json_record = True
        rtype = record.get("type")
        if rtype == "result":
            result = record.get("result")
            # Claude may continue a response after max_tokens and put only
            # its final fragment in result. Join that explicit continuation
            # chain without including narration from earlier tool calls.
            if continuation_prefix and stop_reason == "end_turn":
                final_fragment = "".join(message_deltas)
                if final_fragment and result in ("", final_fragment):
                    fragments = [*continuation_prefix, final_fragment]
                    result = "".join(fragments)
                    # A model may restart an unfinished JSON document after
                    # max_tokens. Only consider complete documents beginning
                    # at message boundaries; preserve ordinary prose prefixes.
                    if result.lstrip().startswith(("{", "[")):
                        for start in range(len(fragments) - 1, 0, -1):
                            candidate = "".join(fragments[start:])
                            try:
                                parsed = _json.loads(candidate)
                            except _json.JSONDecodeError:
                                continue
                            if isinstance(parsed, (dict, list)):
                                result = candidate
                                break
            # Empty result.result is treated as "no result" and falls
            # through to the text_delta fallback. Some Claude Code
            # vendors (e.g. kimi via moonshot/Parasail) emit
            # result.result == "" when the response includes thinking
            # blocks; the actual answer text only reaches the consumer
            # via content_block_delta events.
            if isinstance(result, str) and result:
                last_result_text = result
            continuation_prefix = []
            message_deltas = []
            stop_reason = None
        else:
            event = record.get("event") if rtype == "stream_event" else record
            if not isinstance(event, dict):
                continue
            if event.get("type") == "message_start":
                if stop_reason == "max_tokens":
                    continuation_prefix.append("".join(message_deltas))
                else:
                    continuation_prefix = []
                message_deltas = []
                stop_reason = None
            elif event.get("type") == "message_delta":
                delta = event.get("delta")
                if isinstance(delta, dict) and isinstance(delta.get("stop_reason"), str):
                    stop_reason = delta["stop_reason"]
            elif event.get("type") == "content_block_delta":
                delta = event.get("delta")
                if isinstance(delta, dict) and delta.get("type") == "text_delta":
                    text = delta.get("text")
                    if isinstance(text, str):
                        deltas.append(text)
                        message_deltas.append(text)
    if last_result_text is not None:
        return last_result_text
    if deltas:
        return "".join(deltas)
    # Neither a result record nor text deltas appeared. If the output WAS
    # stream-json (we parsed at least one record, e.g. only a session-init or
    # other control record), the run produced no answer text -- return empty so
    # CLI control chrome (a {"type":"system","subtype":"init",...} handshake)
    # never leaks downstream as if it were the model's answer. Only when the
    # output was not stream-json at all (a traceback before any JSON) do we fall
    # back to the raw text, which is the genuine debugging last resort.
    if saw_stream_json_record:
        return ""
    return stream_json_output


def write_log(
    log_dir: Path,
    task_text: str,
    cmd: list[str],
    output: str,
    exit_code: int,
    *,
    state_id: str | None = None,
    attempt: int | None = None,
) -> Path:
    """Persist a captured session to ``log_dir`` and return the path.

    Format mirrors mcloop's ``_write_log`` so existing tooling reads
    both. The slug is bounded to 50 characters to keep filenames sane.

    Filenames include ``state_id`` and ``attempt`` when supplied so
    concurrent fan-out children sharing a task_label (and therefore a
    slug) and finishing in the same wall-clock second do not collide
    on the same path. The (state_id, attempt) pair is unique per
    invocation within a run, and the timestamp prefix discriminates
    across runs. A monotonic nanosecond suffix is appended as a final
    tiebreaker for the rare case where two distinct adapters land on
    the same (timestamp, state_id, attempt) tuple (e.g., manual
    write_log calls in tests, or two different adapters writing for
    the same state).
    """
    # Pass-9 fix: transcript files are debug convenience; they hold
    # raw model stdout/stderr including any secret, customer data,
    # internal doc excerpt, or tool output the model emitted. The
    # default umask 022 leaves them 0644 on a multi-user POSIX host,
    # readable by every other local user. Tighten the directory
    # tree to 0700 and the file to 0600. Mirrors the pass-8
    # discipline that locked down the run directory and prompt
    # snapshots.
    log_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        log_dir.chmod(0o700)
    except OSError:
        pass
    # Tighten the .mcloop parent too when log_dir lives under it.
    # The convention is project_dir/.mcloop/logs; chmod that parent
    # so a stale 0755 left over from earlier mcloop runs is closed.
    parent = log_dir.parent
    if parent.name == ".mcloop":
        try:
            parent.chmod(0o700)
        except OSError:
            pass
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    slug = _slugify(task_text)
    parts: list[str] = [timestamp, slug]
    if state_id is not None:
        parts.append(_slugify(state_id, max_length=40))
    if attempt is not None:
        parts.append(f"a{int(attempt)}")
    parts.append(str(time.monotonic_ns()))
    log_path = log_dir / ("_".join(parts) + ".log")
    log_path.write_text(
        f"Task: {task_text}\n"
        f"Command: {' '.join(cmd)}\n"
        f"Exit code: {exit_code}\n"
        f"{'=' * 60}\n"
        f"{output}\n"
    )
    try:
        log_path.chmod(0o600)
    except OSError:
        pass
    return log_path


def _assemble(
    head_lines: list[str],
    tail_lines: deque[str],
    dropped: int,
) -> str:
    if not tail_lines:
        return "".join(head_lines)
    if dropped == 0:
        return "".join(head_lines) + "".join(tail_lines)
    marker = (
        f"\n... [truncated {dropped} line(s) "
        f"between head ({_MAX_HEAD_LINES}) and tail "
        f"({_MAX_TAIL_LINES})] ...\n"
    )
    return "".join(head_lines) + marker + "".join(tail_lines)


def _slugify(text: str, *, max_length: int = 50) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower())
    return slug.strip("-")[:max_length]


# --------------------------------------------------------------------
# Session runner (mcloop's _run_session, faithful)
# --------------------------------------------------------------------


_last_output_lines: collections.deque[str] = collections.deque(maxlen=20)


@dataclass
class SessionState:
    """Per-call state for one ``run_session`` invocation.

    Each ``run_session`` call allocates one ``SessionState`` and
    registers it as the thread-local current session for the duration
    of the call. Mcloop signal handlers operate on the current session
    or on an explicitly passed handle.

    Carrying state per call avoids the module-global races where two
    in-flight sessions would overwrite each other's active process or
    where ``set_interrupted(False)`` at the top of one ``run_session``
    would clear an interrupt aimed at a different session.
    """

    process: subprocess.Popen[str] | None = None
    interrupted: bool = False
    pid_file: Path | None = None
    watchdog: subprocess.Popen[bytes] | None = None


# Thread-local "current session" pointer. Mcloop's signal handler runs
# on the same thread as run_session (signal delivery in CPython is
# main-thread only), so a thread-local fits the slice 1 serial model
# while still scoping state correctly when the same process happens to
# run multiple threads.
_current: threading.local = threading.local()


def _current_session() -> SessionState | None:
    return getattr(_current, "session", None)


def _set_current_session(s: SessionState | None) -> None:
    if s is None:
        if hasattr(_current, "session"):
            del _current.session
    else:
        _current.session = s


# --------------------------------------------------------------------
# Public lifecycle API
#
# Mcloop installs signal handlers (SIGINT and friends) that need to
# kill the inner CLI process and break out of run_session's wait loop.
# Mcloop's old runner kept ``_active_process`` and ``_interrupted`` as
# module globals on ``mcloop.runner``. With the integration the
# inner-process state lives on the orchestra side, so mcloop needs a
# stable handle into it. The five functions below are that handle.
# Orchestra is the single source of truth; mcloop's signal handlers
# call these without importing private names.
#
# Each function accepts an optional ``session`` argument. When
# omitted, it operates on the thread-local current session that
# ``run_session`` registers for the duration of its call.
# --------------------------------------------------------------------


def register_active_process(
    proc: subprocess.Popen[str], *, session: SessionState | None = None
) -> None:
    """Record ``proc`` as the running inner CLI process for ``session``.

    ``run_session`` calls this on the per-call ``SessionState`` it
    allocated. External callers may pass an explicit ``session`` to
    address a specific run, or omit it to address the thread-local
    current session.
    """
    target = session if session is not None else _current_session()
    if target is None:
        target = SessionState()
        _set_current_session(target)
    target.process = proc


def clear_active_process(*, session: SessionState | None = None) -> None:
    """Drop the active-process reference. Called by ``run_session``
    when the subprocess exits, including on timeout and exception
    paths."""
    target = session if session is not None else _current_session()
    if target is not None:
        target.process = None


def get_active_process(*, session: SessionState | None = None) -> subprocess.Popen[str] | None:
    """Return the running inner CLI process for ``session``, or
    ``None``."""
    target = session if session is not None else _current_session()
    return target.process if target is not None else None


def is_interrupted(*, session: SessionState | None = None) -> bool:
    """Return whether an external interrupt (typically a SIGINT
    handler) has asked the wait loop to bail out."""
    target = session if session is not None else _current_session()
    return target.interrupted if target is not None else False


def set_interrupted(value: bool = True, *, session: SessionState | None = None) -> None:
    """Flag the wait loop for early exit on ``session``.

    Mcloop's signal handler sets this to ``True`` on whichever session
    is currently running. ``run_session`` allocates a fresh
    ``SessionState`` per call so a later run always starts with a
    clean interrupted flag without needing an explicit reset.
    """
    target = session if session is not None else _current_session()
    if target is None:
        target = SessionState()
        _set_current_session(target)
    target.interrupted = bool(value)


@observe_approvals
def run_session(
    cmd: list[str],
    cwd: Path,
    env: dict[str, str],
    timeout: int | None = DEFAULT_TIMEOUT_S,
    *,
    silent: bool = False,
    stdin_bytes: bytes | None = None,
    idle_timeout_s: float | None = None,
) -> tuple[str, int]:
    """Run ``cmd`` in ``cwd``, stream output, return ``(output, exit_code)``.

    Mirrors mcloop's ``_run_session``: launches the inner CLI in its
    own session, publishes ``.mcloop/active-pid``, spawns a watchdog,
    streams stdout (with stderr merged), polls ``.mcloop/pending`` for
    Telegram approvals, returns exit 1 on a ``denied`` file, returns
    exit TIMEOUT_KILL_EXIT and kills the process group on timeout, and bounds the
    captured output with a head-plus-tail buffer.

    Allocates a per-call ``SessionState`` and registers it as the
    thread-local current session for the duration of the run so the
    public signal API (``set_interrupted``, ``get_active_process``)
    operates on this session by default. The previously-current
    session is restored on exit.

    ``silent`` suppresses the four user-facing prints (progress dots,
    permission-denied banner, Telegram-waiting banner). Control flow
    is unchanged. Adapters consumed by structured callers (the
    orchestra REPL, McLoop's invoke_code_edit) pass ``silent=True``
    so progress noise does not bleed into captured output.

    ``stdin_bytes`` (when provided) is written to the subprocess's
    stdin and the pipe is closed. Adapters use this to feed the
    rendered prompt to the inner CLI without putting the prompt text
    in argv, where it would otherwise leak into ``ps`` output, the
    .mcloop/active-pid file, transcript logs, and the prepare()
    summary. Callers that have no prompt (mock adapters, codex
    smoke probes) can leave it ``None`` and the stdin pipe falls
    back to /dev/null.

    ``timeout`` is a whole-second wall-clock cap. Pass ``None`` to
    disable the wall-clock cap entirely (the idle timeout still
    applies); this is the only supported way to spell "no timeout".
    A value ``<= 0`` is rejected with ``ValueError``: 0 used to be an
    undocumented falsy sentinel for "no timeout", which let a
    sub-second cap that floored to 0 silently disable the guard and
    truncate a session. Callers converting a millisecond budget must
    go through ``timeout_s_from_ms``, which floors any explicit cap at
    1s.

    ``idle_timeout_s`` overrides the stream-inactivity limit for this call.
    The default uses ``IDLE_TIMEOUT_S``. Clients with long silent responses
    can set it to their total timeout; the wall-clock cap still applies.
    """
    if timeout is not None and timeout <= 0:
        raise ValueError(
            f"timeout must be a positive number of seconds or None, got {timeout}; "
            "pass None to disable the wall-clock cap"
        )
    idle_limit = IDLE_TIMEOUT_S if idle_timeout_s is None else idle_timeout_s
    if idle_limit <= 0:
        raise ValueError("idle_timeout_s must be positive")
    # Decode the prompt BEFORE spawning anything: a non-UTF-8 byte
    # raises here, in the caller's frame, while there is no child
    # process, watchdog, or pid file to leak. (Previously the decode
    # sat after those resources were live, so a bad byte stranded a
    # running child.)
    stdin_text: str | None = None
    if stdin_bytes is not None:
        stdin_text = stdin_bytes.decode("utf-8")
    billing.check_policy(cmd, env)
    billing.verify_login(cmd[0], env, cwd)
    cmd = billing.client_command(cmd, env)
    session = SessionState()
    previous = _current_session()
    _set_current_session(session)
    process = subprocess.Popen(
        cmd,
        cwd=cwd,
        stdin=(subprocess.PIPE if stdin_bytes is not None else subprocess.DEVNULL),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
        env=env,
        start_new_session=True,
    )
    register_active_process(process, session=session)
    _last_output_lines.clear()
    _clear_current_activity()
    try:
        pgid = os.getpgid(process.pid)
    except OSError:
        pgid = process.pid
    pid_file: Path = _publish_active_pid(cwd, process.pid, pgid, cmd)
    session.pid_file = pid_file
    watchdog: subprocess.Popen[bytes] | None = _start_watchdog(os.getpid(), pgid, pid_file)
    session.watchdog = watchdog

    if process.stdout is None:
        _kill_watchdog(watchdog)
        _remove_pid_file(pid_file)
        clear_active_process(session=session)
        _set_current_session(previous)
        raise RuntimeError("stdout is None despite stdout=PIPE")

    line_q: queue.Queue[Any] = queue.Queue()

    def _reader() -> None:
        assert process.stdout is not None
        try:
            for line in process.stdout:
                line_q.put(line)
        except Exception:
            # Decoding errors, closed pipe, etc. should not strand the
            # main loop waiting for a SENTINEL that will never arrive.
            pass
        finally:
            line_q.put(_SENTINEL)

    reader_thread = threading.Thread(target=_reader, daemon=True)
    reader_thread.start()

    # Feed stdin from a dedicated thread that runs concurrently with the
    # reader above. Writing the whole prompt inline before the reader
    # started could deadlock: a prompt larger than the OS pipe buffer
    # blocks the parent on write() while the child blocks writing to its
    # own full stdout pipe, and no timeout in the loop below could break
    # it because the loop had not been reached yet.
    if stdin_text is not None and process.stdin is not None:
        stdin_stream = process.stdin
        prompt_text = stdin_text

        def _writer() -> None:
            try:
                stdin_stream.write(prompt_text)
                stdin_stream.flush()
            except (BrokenPipeError, OSError):
                # The CLI may close stdin early after consuming the
                # prompt header. That is not an error condition; drop
                # the remainder and let the regular timeout/output path
                # finish.
                pass
            finally:
                try:
                    stdin_stream.close()
                except (BrokenPipeError, OSError):
                    pass

        threading.Thread(target=_writer, daemon=True).start()

    head_lines: list[str] = []
    tail_lines: deque[str] = deque(maxlen=_MAX_TAIL_LINES)
    dropped = 0

    pending_dir = cwd / ".mcloop" / "pending"
    # A `denied` file present BEFORE this session ever ran is by
    # definition stale — an orphaned hook from a previous session that
    # was denied after its session already returned. Consuming it here
    # would kill this session's first silent stretch with a
    # "Permission denied" that belongs to a dead session. Clear it.
    try:
        (pending_dir / "denied").unlink(missing_ok=True)
    except OSError:
        pass
    shown_waiting = False
    last_dot = time.monotonic()
    started = time.monotonic()
    last_event_time = time.monotonic()

    try:
        while True:
            if is_interrupted(session=session):
                try:
                    os.killpg(os.getpgid(process.pid), 9)
                except OSError:
                    process.kill()
                process.wait()
                return _assemble(head_lines, tail_lines, dropped), 130
            if timeout is not None and (time.monotonic() - started) > timeout:
                try:
                    os.killpg(os.getpgid(process.pid), 9)
                except OSError:
                    process.kill()
                process.wait()
                return _assemble(head_lines, tail_lines, dropped), TIMEOUT_KILL_EXIT
            if (time.monotonic() - last_event_time) > idle_limit:
                if not silent:
                    elapsed_min = (time.monotonic() - last_event_time) / 60.0
                    print(
                        f"\n!!! No stream activity for {elapsed_min:.1f} min "
                        f"(idle timeout={idle_limit:.0f}s). Killing session.",
                        flush=True,
                    )
                try:
                    os.killpg(os.getpgid(process.pid), 9)
                except OSError:
                    process.kill()
                process.wait()
                return _assemble(head_lines, tail_lines, dropped), IDLE_KILL_EXIT
            # Bailout: if the reader thread is gone AND no buffered
            # lines remain AND the subprocess has exited, return now.
            # Covers the case where the reader crashed in the for-line
            # loop and never queued a SENTINEL.
            if not reader_thread.is_alive() and line_q.empty() and process.poll() is not None:
                exit_code = process.returncode if process.returncode is not None else 1
                return _assemble(head_lines, tail_lines, dropped), exit_code
            try:
                line = line_q.get(timeout=PROGRESS_QUEUE_INTERVAL)
            except queue.Empty:
                # Silence. Check for pending approvals.
                if pending_dir.exists():
                    denied_file = pending_dir / "denied"
                    if denied_file.exists():
                        try:
                            reason = denied_file.read_text()[:200]
                        except OSError:
                            reason = "unknown"
                        try:
                            denied_file.unlink(missing_ok=True)
                        except OSError:
                            pass
                        if not silent:
                            print(
                                f"\n!!! Permission denied, killing session: {reason}",
                                flush=True,
                            )
                        try:
                            process.kill()
                        except ProcessLookupError:
                            pass
                        process.wait()
                        return _assemble(
                            head_lines, tail_lines, dropped
                        ) + "\nPermission stopped: " + reason, PERMISSION_KILL_EXIT
                    pending = _live_pending_approvals(pending_dir)
                    approval_waiting(bool(pending))
                    if pending and process.poll() is None:
                        # A human approval is in flight AND the child is
                        # still alive. This is a wait, not idleness:
                        # freeze the idle clock so the session is not
                        # killed mid-approval. The hook itself times out
                        # (POLL_TIMEOUT) and responds deny, which
                        # removes the pending file and resumes the
                        # stream, so this cannot wait forever. Stale
                        # files from killed hook processes are pruned by
                        # the helper. The poll() guard keeps a pending
                        # file from ANOTHER live session on the same
                        # project from freezing the clock for a child
                        # that already exited. The liveness bailout
                        # below then reaps it promptly.
                        last_event_time = time.monotonic()
                        if not shown_waiting:
                            count = len(pending)
                            try:
                                desc = pending[0].read_text()[:80]
                            except OSError:
                                desc = "unknown"
                            extra = f" ({count} pending)" if count > 1 else ""
                            if not silent:
                                print(
                                    f"\n>>> Waiting for Telegram approval{extra}\n    {desc}",
                                    flush=True,
                                )
                            _set_current_activity(f"waiting for Telegram approval: {desc}"[:120])
                            shown_waiting = True
                        continue
                now = time.monotonic()
                if now - last_dot >= PROGRESS_DOT_INTERVAL:
                    if not silent:
                        print(".", end="", flush=True)
                    last_dot = now
                # Liveness check: if the subprocess has exited but the
                # reader thread is stuck (stdout buffer never returned
                # EOF — can happen when the CLI dies early), reap and
                # bail out with whatever we collected. Without this the
                # main loop waits forever for a SENTINEL that never
                # arrives. Kill the PROCESS GROUP first: a grandchild
                # (permission hook, daemonized helper) can hold the
                # write end of the merged pipe, and stdout.close() from
                # here blocks on the reader thread's lock until that
                # writer exits — which escaped every timeout above
                # (verified: a held pipe stretched an 8s timeout to the
                # grandchild's full lifetime and masked the kill
                # sentinel). Group-killing forces pipe EOF, so the
                # reader unblocks and close() cannot hang.
                if process.poll() is not None:
                    # poll() has reaped the child, so getpgid(pid) would
                    # fail; the child was spawned with
                    # start_new_session=True, making the group id equal
                    # to its pid — kill the group by that id directly
                    # (raises ProcessLookupError once the group is
                    # empty, which is the good case).
                    try:
                        os.killpg(process.pid, 9)
                    except OSError:
                        pass
                    reader_thread.join(timeout=2.0)
                    try:
                        if process.stdout is not None:
                            process.stdout.close()
                    except OSError:
                        pass
                    reader_thread.join(timeout=2.0)
                    exit_code = process.returncode if process.returncode is not None else 1
                    return _assemble(head_lines, tail_lines, dropped), exit_code
                continue
            last_event_time = time.monotonic()
            if line is _SENTINEL:
                break
            if len(head_lines) < _MAX_HEAD_LINES:
                head_lines.append(line)
            else:
                if len(tail_lines) == _MAX_TAIL_LINES:
                    dropped += 1
                tail_lines.append(line)
            _last_output_lines.append(line.rstrip("\n"))
            _record_activity_from_line(line)
            shown_waiting = False
            approval_waiting(False)
            now = time.monotonic()
            if now - last_dot >= PROGRESS_DOT_INTERVAL:
                if not silent:
                    print(".", end="", flush=True)
                last_dot = now

        reader_thread.join(timeout=5)
        process.wait()
        return _assemble(head_lines, tail_lines, dropped), process.returncode
    except BaseException:
        # A Python interrupt must stop the child before removing its watchdog.
        try:
            os.killpg(pgid, 9)
        except OSError:
            process.kill()
        process.wait()
        reader_thread.join(timeout=2)
        raise
    finally:
        _kill_watchdog(watchdog)
        _remove_pid_file(pid_file)
        clear_active_process(session=session)
        _set_current_session(previous)
        _clear_current_activity()
