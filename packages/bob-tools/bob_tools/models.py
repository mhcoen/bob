"""Native Claude defaults shared by Bob's subprocess callers."""

FABLE_MODEL = "claude-fable-5-2[1m]"


def resolve_claude_model(model: str | None) -> str:
    """Pin the default and Fable alias; preserve explicit model choices."""
    if model in (None, "", "fable", "fable[1m]"):
        return FABLE_MODEL
    return model


def subscription(cli, stdout, stderr="", returncode=0):
    """One strict interpretation for both chat and engine preflights."""
    import json

    if returncode:
        return False
    if cli == "codex":
        import re

        lines = [s.strip() for s in (stdout + "\n" + stderr).splitlines() if s.strip()]
        warning = (
            r"WARNING: proceeding, even though we could not "
            r"(?:update PATH|create PATH aliases): "
            r"(?:Operation not permitted|Permission denied)"
            r"(?: \(os error (?:1|13)\))?"
        )
        return [s for s in lines if not re.fullmatch(warning, s)] == [
            "Logged in using ChatGPT"
        ]
    if cli != "claude":
        return False
    try:
        info = json.loads(stdout)
    except (ValueError, TypeError):
        return False
    return (
        isinstance(info, dict)
        and info.get("loggedIn") is True
        and info.get("authMethod") == "claude.ai"
        and info.get("apiProvider") == "firstParty"
        and not info.get("apiKeySource")
        and info.get("subscriptionType") in ("max", "pro", "team", "enterprise")
    )


def review_provider(role):
    """Only native text routes have authority in a subscription review."""
    import re

    model = role.model or ""
    if role.adapter == "claude_code_text" and re.fullmatch(
        r"(?:claude-[a-zA-Z0-9.-]+|opus|sonnet|haiku|fable)(?:\[1m\])?", model
    ):
        return "anthropic"
    if role.adapter == "codex_text" and re.fullmatch(
        r"gpt-[a-zA-Z0-9.-]+|o[134](-[a-zA-Z0-9.-]+)?|codex", model
    ):
        return "openai"
    raise ValueError(
        "Review requires a native subscription model. Check role settings."
    )


def independent(author, reviewer, judge=None):
    provider = review_provider(reviewer)
    for role in (author, judge):
        if role is not None and review_provider(role) == provider:
            raise ValueError(
                "The reviewer must use a different provider from author and judge."
            )
