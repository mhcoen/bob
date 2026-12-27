"""Run vision queries through the Codex CLI with images attached.

``codex exec --image`` sends each file to the model as image input, so
the model sees the pixels instead of a path it has to open itself.
"""

from __future__ import annotations

import os
import tempfile
import time
from pathlib import Path

from orchestra import billing
from orchestra.adapters._subprocess import build_session_env, run_session
from orchestra.registry.registry import BUILTIN_MODEL_IDENTIFIERS

from duplo import call_log

_TIMEOUT_SECONDS = 600
_ERROR_TAIL_CHARS = 400


class CodexCliError(Exception):
    """Raised when the codex CLI cannot return an answer."""


def default_model() -> str:
    """The model behind the shared ``codex`` identifier."""
    return str(BUILTIN_MODEL_IDENTIFIERS["codex"].model)


def query_with_images(
    prompt: str,
    image_paths: list[Path],
    *,
    system: str = "",
    model: str | None = None,
    call_site: str = "",
) -> str:
    """Send a prompt with attached images to ``codex exec``.

    Args:
        prompt: The analysis instructions.
        image_paths: Image files to attach. Each must exist.
        system: Optional instructions placed ahead of the prompt.
        model: Model name. Defaults to the shared ``codex`` identifier.
        call_site: Label recorded in the ``call_log`` record.

    Returns:
        The model's final message, stripped.

    Raises:
        CodexCliError: If an image is missing, the CLI is not installed,
            the call is refused or fails, or no answer comes back.
    """
    model = model or default_model()
    paths = [Path(p).resolve() for p in image_paths]
    full_prompt = f"{system}\n\n{prompt}" if system else prompt
    start = time.perf_counter()
    extra = {"image_paths": [str(p) for p in paths]}
    try:
        response = _run(full_prompt, paths, model)
    except CodexCliError as err:
        call_log.log_call(
            provider="codex_cli",
            call_site=call_site,
            model=model,
            prompt=prompt,
            system=system,
            error=str(err),
            outcome="timeout" if "timed out" in str(err) else "error",
            attempt=1,
            duration_seconds=time.perf_counter() - start,
            extra=extra,
        )
        raise
    call_log.log_call(
        provider="codex_cli",
        call_site=call_site,
        model=model,
        prompt=prompt,
        system=system,
        response=response,
        outcome="ok",
        attempt=1,
        duration_seconds=time.perf_counter() - start,
        extra=extra,
    )
    return response


def _run(full_prompt: str, paths: list[Path], model: str) -> str:
    missing = [str(p) for p in paths if not p.is_file()]
    if missing:
        raise CodexCliError(f"image file not found: {', '.join(missing)}")
    if not paths:
        raise CodexCliError("no image files given")

    fd, last_message_path = tempfile.mkstemp(prefix="codex_last_", suffix=".txt")
    os.close(fd)
    # Sandbox and approval flags precede ``exec``. The prompt goes in on
    # stdin. One ``--image=`` per file keeps the flag from swallowing
    # anything that follows it.
    cmd = [
        "codex",
        "--ask-for-approval",
        "never",
        "--sandbox",
        "read-only",
        "exec",
        "--skip-git-repo-check",
        "--model",
        model,
        "--output-last-message",
        last_message_path,
        *[f"--image={p}" for p in paths],
    ]
    try:
        env = build_session_env(cli="codex", model=model)
        output, exit_code = run_session(
            cmd,
            Path.cwd(),
            env=env,
            timeout=_TIMEOUT_SECONDS,
            idle_timeout_s=_TIMEOUT_SECONDS,
            silent=True,
            stdin_bytes=full_prompt.encode("utf-8"),
        )
        try:
            last_message = Path(last_message_path).read_text(encoding="utf-8").strip()
        except OSError:
            last_message = ""
    except FileNotFoundError:
        raise CodexCliError("codex CLI not found") from None
    except billing.BillingError as err:
        raise CodexCliError(str(err)) from None
    finally:
        try:
            os.unlink(last_message_path)
        except OSError:
            pass

    if exit_code < -100:
        raise CodexCliError(f"codex timed out after {_TIMEOUT_SECONDS} seconds")
    if exit_code != 0:
        tail = output.strip()[-_ERROR_TAIL_CHARS:]
        raise CodexCliError(f"codex exited with code {exit_code}: {tail}")
    if not last_message:
        raise CodexCliError("codex returned no answer")
    return last_message
