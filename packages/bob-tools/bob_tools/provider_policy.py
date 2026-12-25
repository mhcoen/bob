"""Honor an application's provider switches immediately before a model request.

Set BOB_PROVIDER_POLICY to a JSON file with this outline. Without it, nothing changes.

{"version": 1, "revision": 4, "rules": [
  {"provider": "openai", "model": null, "start": null, "until": 1800000000,
   "soft": false, "reason": "OpenAI is off."}]}

The engine reads the file again for every request, so a switch also applies to
retries and later tasks in a running process. A rule with "family": true names a
model family such as "Fable" and covers each of its versions.

"allowed": [{"run": "...", "provider": "anthropic"}] lets one run pass a rule marked
"soft". A supervised worker names its run in BOB_PROVIDER_RUN. Every other rule for
that provider still applies, and no other run is covered.

If the file has "watch": true, the engine runs the JSON command in BOB_PROVIDER_USAGE
before a request, at most every five minutes. The application may then update the file.
The request waits only a few seconds for it, and a stop request ends that wait.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from collections.abc import Callable
from urllib.parse import urlsplit

# An application reads this line to confirm that the engine follows its switches.
# 1 follows the rules. 2 also follows "allowed". 3 also keeps the chosen account's folder
# (CODEX_HOME, CLAUDE_CONFIG_DIR) for every client a run starts.
CONTRACT = 3
VARIABLE = "BOB_PROVIDER_POLICY"
USAGE = "BOB_PROVIDER_USAGE"
RUN = "BOB_PROVIDER_RUN"
USAGE_EVERY = 300.0
USAGE_WAIT = 5.0  # A late reading still applies to the next request.
USAGE_LIMIT = 120.0
CLIENTS = {"claude": "anthropic", "codex": "openai"}
HOSTS = {
    "api.openai.com": "openai",
    "api.anthropic.com": "anthropic",
    "api.moonshot.ai": "moonshot",
    "api.moonshot.cn": "moonshot",
    "api.deepseek.com": "deepseek",
    "generativelanguage.googleapis.com": "google",
}
# An intermediary names the organization in the model. The client name does not matter.
PREFIXES = (
    ("openai", ("openai/", "gpt-", "o1", "o3", "o4")),
    ("anthropic", ("anthropic/", "claude-")),
    ("moonshot", ("moonshotai/", "moonshot/", "kimi")),
    ("deepseek", ("deepseek",)),
    ("google", ("google/", "gemini")),
)
UNREADABLE = "Cannot read the provider settings."
ALIASES = ("fable", "opus", "sonnet", "haiku")
# A supervised process can wait for a decision here instead of failing the run.
pause: Callable[[str, Callable[[], str]], None] | None = None
# It raises when the person has asked this process to stop.
stopping: Callable[[], None] | None = None


class ProviderPaused(ValueError):
    """No request was sent. The saved work can continue after the provider returns."""


def rules() -> list[dict]:
    return policy()["rules"]


def policy() -> dict:
    path = os.environ.get(VARIABLE)
    if not path:
        return {"rules": []}
    try:
        with open(path, encoding="utf-8") as stream:
            data = json.load(stream)
        if data["version"] != 1 or not isinstance(data["rules"], list):
            raise ValueError("Unsupported provider policy")
        return data
    except (OSError, ValueError, KeyError, TypeError):
        raise ProviderPaused(UNREADABLE + " No model request sent.") from None


def destination(base_url: str, model: str = "") -> str:
    host = urlsplit(base_url).hostname or ""
    if host in HOSTS:
        return HOSTS[host]
    if host in ("localhost", "127.0.0.1", "::1"):
        return "local"
    name = model.strip().lower()
    return next((key for key, starts in PREFIXES if name.startswith(starts)), "unknown")


def same_model(blocked: str, requested: str) -> bool:
    blocked = blocked.lower()
    requested = requested.lower().rpartition("/")[2].split("[")[0]
    return requested == blocked or (
        requested in ALIASES and f"-{requested}-" in f"{blocked}-"
    )


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def in_family(family: str, requested: str) -> bool:
    name = requested.rpartition("/")[2].split("[")[0]
    return f"-{slug(family)}-" in f"-{slug(name)}-"


_asked: list[float] = []
_reading: list[subprocess.Popen] = []


def update_usage(wait: float = 0) -> None:
    """Let the application refresh a usage reading that one of its rules needs.

    It runs apart from this process. Only this short wait depends on it.
    """
    command = os.environ.get(USAGE)
    try:
        if not command or not policy().get("watch"):
            return
    except ProviderPaused:
        return  # The caller's own check reports an unreadable file.
    now = time.monotonic()
    if _reading and _reading[0].poll() is None:
        if now - _asked[0] > USAGE_LIMIT:
            _reading[0].kill()
        return
    if _asked and now - _asked[0] < USAGE_EVERY:
        return
    _asked[:] = [now]
    try:
        _reading[:] = [
            subprocess.Popen(
                json.loads(command),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        ]
    except (OSError, ValueError, TypeError, IndexError, subprocess.SubprocessError):
        return  # Without a new reading, the current rules still apply.
    while _reading[0].poll() is None and time.monotonic() - now < wait:
        if stopping:
            stopping()
        time.sleep(0.05)


def allowed(provider: str) -> bool:
    """Whether the person chose this provider for this run. Only soft rules yield."""
    run = os.environ.get(RUN)
    rows = policy().get("allowed") if run else None
    return isinstance(rows, list) and any(
        isinstance(row, dict)
        and row.get("run") == run
        and row.get("provider") == provider
        for row in rows
    )


def restriction(provider: str, model: str | None = "", now: float | None = None) -> str:
    """Return the reason to hold this request, or an empty string."""
    now = time.time() if now is None else now
    current = [
        rule
        for rule in rules()
        if now >= (rule.get("start") or 0)
        and (rule.get("until") is None or now < rule["until"])
    ]
    for rule in current:
        if rule["provider"] not in (provider, "*"):
            continue
        if (
            rule.get("soft") is True
            and rule["provider"] == provider
            and allowed(provider)
        ):
            continue
        blocked = rule.get("model")
        if blocked and model is None:
            continue
        matches = in_family if rule.get("family") else same_model
        if not blocked or matches(blocked, model or ""):
            return rule["reason"]
        if not model:
            return rule["reason"] + " Choose an exact model for this client."
    if provider == "unknown" and any(not rule.get("model") for rule in current):
        return "Cannot confirm which provider receives this request."
    return ""


def check(provider: str, model: str | None = "") -> None:
    """Hold before dispatch. model=None defers model rules to the caller's own check."""

    # A damaged or missing file holds a supervised run too, instead of ending it.
    def current(wait: float = 0) -> str:
        update_usage(wait)
        try:
            return restriction(provider, model)
        except ProviderPaused:
            return UNREADABLE

    # Only the first look waits for a reading. A held run must see its stop request.
    # The rules are read after that wait, so a switch made meanwhile applies.
    wait = USAGE_WAIT
    while reason := current(wait):
        wait = 0
        if pause is None:
            raise ProviderPaused(reason + " No model request sent.")
        pause(reason, current)


def command_model(cmd: list[str]) -> str:
    for index, value in enumerate(cmd[:-1]):
        if value in ("--model", "-m"):
            return cmd[index + 1]
    for value in cmd:
        if value.startswith("--model="):
            return value.partition("=")[2]
    return ""


def check_client(cli: str, env: dict[str, str], model: str | None) -> None:
    """Name the organization behind the client, including routed third-party models."""
    name = os.path.basename(cli)
    if name not in CLIENTS or not os.environ.get(VARIABLE):
        return
    if name == "claude" and env.get("ANTHROPIC_BASE_URL"):
        routed = env.get("ANTHROPIC_MODEL", "") or model or ""
        check(destination(env["ANTHROPIC_BASE_URL"], routed), routed)
        return
    check(CLIENTS[name], model)
