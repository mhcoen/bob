"""Honor an application's provider switches immediately before a model request.

Set BOB_PROVIDER_POLICY to a JSON file with this outline. Without it, nothing changes.

{"version": 1, "revision": 4, "rules": [
  {"provider": "openai", "model": null, "start": null, "until": 1800000000,
   "soft": false, "reason": "OpenAI is off."}]}

The engine reads the file again for every request, so a switch also applies to
retries and later tasks in a running process.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from urllib.parse import urlsplit

VARIABLE = "BOB_PROVIDER_POLICY"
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


class ProviderPaused(ValueError):
    """No request was sent. The saved work can continue after the provider returns."""


def rules() -> list[dict]:
    path = os.environ.get(VARIABLE)
    if not path:
        return []
    try:
        with open(path, encoding="utf-8") as stream:
            data = json.load(stream)
        if data["version"] != 1 or not isinstance(data["rules"], list):
            raise ValueError("Unsupported provider policy")
        return data["rules"]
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
        blocked = rule.get("model")
        if blocked and model is None:
            continue
        if not blocked or same_model(blocked, model or ""):
            return rule["reason"]
        if not model:
            return rule["reason"] + " Choose an exact model for this client."
    if provider == "unknown" and any(not rule.get("model") for rule in current):
        return "Cannot confirm which provider receives this request."
    return ""


def check(provider: str, model: str | None = "") -> None:
    """Hold before dispatch. model=None defers model rules to the caller's own check."""

    # A damaged or missing file holds a supervised run too, instead of ending it.
    def current() -> str:
        try:
            return restriction(provider, model)
        except ProviderPaused:
            return UNREADABLE

    while reason := current():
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
