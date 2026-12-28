"""User-only billing choices shared by Bob's CLI launchers."""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from urllib.parse import urlsplit

PROVIDERS = {"claude": "anthropic", "codex": "openai"}
# Set only around a top-level CLI invocation. Worker threads share this choice.
# An environment variable or a project file must never grant permission.
_run_provider: str | None = None


# Set by the trusted worker bootstrap only. Never read from project settings or PATH.
_desktop_launcher: str | None = None


def use_desktop_launcher(script: str) -> None:
    global _desktop_launcher
    if not os.path.isabs(script) or not os.path.isfile(script):
        raise ValueError("Desktop subscription launcher is unavailable.")
    _desktop_launcher = script


class BillingError(ValueError):
    """Stop before dispatch when the selected route cannot be honored."""


@contextmanager
def billing_args(args: list[str]) -> Iterator[list[str]]:
    """Consume only a leading, explicit CLI switch, never text inside a prompt."""
    global _run_provider
    if args[:1] != ["--api-for-run"]:
        yield args
        return
    if len(args) < 2 or args[1] not in PROVIDERS.values() or _run_provider is not None:
        raise SystemExit("Expected --api-for-run openai or --api-for-run anthropic")
    print(f"API billing authorized for {args[1]} for this run, including retries.", file=sys.stderr)
    _run_provider = args[1]
    try:
        yield args[2:]
    finally:
        _run_provider = None


@contextmanager
def cli_billing() -> Iterator[None]:
    original = sys.argv
    with billing_args(original[1:]) as args:
        try:
            sys.argv = [original[0], *args]
            yield
        finally:
            sys.argv = original


def mode(config: dict[str, Any], provider: str) -> str:
    if _run_provider == provider:
        return "api"
    value = config.get("billing", "subscription")
    if isinstance(value, dict):
        value = value.get(provider, "subscription")
    if value not in ("subscription", "api", "openrouter"):
        raise BillingError(f"Unknown billing choice for {provider}")
    return value


def check_routed_model(
    config: dict[str, Any], model: str, base_url: str = "", key_name: str = ""
) -> None:
    """Check the actual provider, including known REST and intermediary routes."""
    name = model.strip().lower()
    host = urlsplit(base_url).hostname
    for provider, domain, prefixes in (
        ("openai", "api.openai.com", ("openai/", "gpt-", "o1-", "o3-", "o4-")),
        ("anthropic", "api.anthropic.com", ("anthropic/", "claude-")),
    ):
        direct = host == domain
        choice = mode(config, provider)
        if (direct and choice != "api") or (name.startswith(prefixes) and choice == "subscription"):
            raise BillingError(f"Metered {provider} model requires explicit API authorization")
    if key_name.upper().startswith(("OPENAI_", "ANTHROPIC_", "CODEX_", "CLAUDE_")):
        expected = {"OPENAI_API_KEY": "api.openai.com", "ANTHROPIC_API_KEY": "api.anthropic.com"}
        if (
            key_name not in expected
            or host != expected[key_name]
            or urlsplit(base_url).scheme != "https"
        ):
            raise BillingError("Provider credentials cannot be forwarded to this route")


def credential(*keys: str) -> str:
    for key in keys:
        value = os.environ.get(key, "")
        if value.strip():
            return value
    raise BillingError(f"Missing {' or '.join(keys)} for the selected billing route")


def client_command(cmd: list[str], env: dict[str, str]) -> list[str]:
    """Keep native Codex on OpenAI and pin subscription calls to ChatGPT."""
    if _desktop_launcher and os.path.basename(cmd[0]) == "claude":
        if any(env.get(k) for k in ("ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")):
            raise BillingError("Desktop review requires a native subscription.")
        return [sys.executable, "-IB", _desktop_launcher, "--review", *cmd[1:]]
    if os.path.basename(cmd[0]) != "codex":
        return cmd
    options = ["-c", 'model_provider="openai"']
    if not env.get("CODEX_API_KEY"):
        options.extend(["-c", 'forced_login_method="chatgpt"'])
    return [cmd[0], *options, *cmd[1:]]


def check_policy(cmd: list[str], env: dict[str, str]) -> None:
    """Check the named model as well as its provider. verify_login repeats the provider check."""
    from bob_tools import provider_policy

    try:
        provider_policy.check_client(cmd[0], env, provider_policy.command_model(cmd))
    except provider_policy.ProviderPaused as exc:
        raise BillingError(str(exc)) from None


def check_endpoint(base_url: str, model: str) -> None:
    from bob_tools import provider_policy

    try:
        provider_policy.check(provider_policy.destination(base_url, model), model)
    except provider_policy.ProviderPaused as exc:
        raise BillingError(str(exc)) from None


def verify_login(cli: str, env: dict[str, str], cwd: str | os.PathLike[str] | None = None) -> None:
    """Verify the same native subscription environment immediately before dispatch."""
    from orchestra.adapters._subprocess import _load_mcloop_config

    cli = os.path.basename(cli)
    if cli not in PROVIDERS:
        return
    from bob_tools import provider_policy

    try:
        provider_policy.check_client(cli, env, None)
    except provider_policy.ProviderPaused as exc:
        raise BillingError(str(exc)) from None
    # Prepared calls can outlive a CLI authorization. Recheck before each launch.
    config = _load_mcloop_config()
    choice = mode(config, PROVIDERS[cli])
    if cli == "claude" and env.get("ANTHROPIC_BASE_URL"):
        if not env.get("ANTHROPIC_AUTH_TOKEN"):
            raise BillingError("Missing credentials for the selected model provider")
        model = env.get("ANTHROPIC_MODEL", "")
        if not model and choice != "openrouter":
            raise BillingError("OpenRouter authorization expired")
        check_routed_model(config, model, env["ANTHROPIC_BASE_URL"])
        return
    api_key = "CODEX_API_KEY" if cli == "codex" else "ANTHROPIC_API_KEY"
    if choice == "api" and env.get(api_key):
        return
    if choice != "subscription" or env.get(api_key):
        raise BillingError("Billing choice changed before dispatch")
    if cli == "codex":
        args = ["codex", "login", "status"]
    else:
        args = client_command(["claude", "auth", "status", "--json"], env)
    try:
        result = subprocess.run(
            args,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        from bob_tools.models import subscription

        if subscription(cli, result.stdout, getattr(result, "stderr", ""), result.returncode):
            return
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    raise BillingError(f"{cli} subscription login unverified. No model request sent.")
