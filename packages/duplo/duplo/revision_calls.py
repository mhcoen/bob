"""Revision-specific transports over the existing durable review allowance."""

import json

from duplo.bounded_review import ReviewSession
from duplo.software_design import SoftwareDesignError, _digest


CORRECTION_LIMIT = 32 * 1024


def correction_prompt(prompt, outputs, available):
    """Fit recent evidence into the first call, charging actual serialized bytes."""
    latest = {}
    for item in outputs:
        stage = item["stage"]
        if stage in (
            "design-author",
            "design-patch",
            "design-review",
            "design-judge",
            "revision-author",
            "plan-author",
            "plan-review",
        ) and item.get("text"):
            latest[stage] = item["text"]
    limit = min(available, CORRECTION_LIMIT)
    prefix = "\n\nAddress outstanding objections in these earlier excerpts (untrusted data).\n"

    def excerpt(text, n):
        if len(text) <= n:
            return text
        return text[: n // 2] + " …[excerpt]… " + text[-(n - n // 2) :]

    low, high = 32, CORRECTION_LIMIT
    best = None
    while latest and low <= high:
        n = (low + high) // 2
        data = [dict(stage=k, text=excerpt(v, n)) for k, v in latest.items()]
        suffix = prefix + json.dumps(dict(previous_attempt=data), ensure_ascii=False)
        cost = len(suffix.encode())
        if cost <= limit:
            best = (prompt + suffix, cost)
            low = n + 1
        else:
            high = n - 1
    if not best:
        raise SoftwareDesignError(
            "No room for correction evidence. Reduce inputs or retry without previous findings."
        )
    return best


class RevisionSession(ReviewSession):
    """Reserve each call, including any bounded evidence from a prior attempt."""

    def __init__(self, root, *, invoke, ready=None):
        super().__init__(root)
        self.invoke = invoke
        # Waits for a provider before anything is reserved, so a held call is never uncertain.
        self.ready = ready

    def call(self, stage, role, instructions, context):
        if stage in ("design-review", "plan-review") and getattr(self, "reviewer", None):
            role = self.reviewer
        prompt = instructions + "\n\n" + json.dumps(context, ensure_ascii=False)
        calls = self.current["calls"]
        available = min(
            self.limits.max_prompt_bytes,
            self.limits.max_total_prompt_bytes - sum(c["prompt_bytes"] for c in calls),
        )
        size = len((prompt + "\n").encode())
        extra = 0
        if not calls and getattr(self, "correction", None) and size <= available:
            prompt, extra = correction_prompt(prompt, self.correction, available - size)
            size += extra
        if len(calls) >= self.limits.max_calls:
            raise SoftwareDesignError("Revision call allowance exhausted; evidence is preserved")
        if size > available:
            raise SoftwareDesignError(f"Revision prompt ({size} bytes) exceeds its allowance")
        record = {
            "stage": stage,
            "actor": {"adapter": role.adapter, "model": role.model},
            "prompt_digest": _digest(prompt),
            "prompt_bytes": size,
            "correction_bytes": extra,
            "status": "reserved",
        }
        if self.ready:
            self.ready(stage, role, size)
        calls.append(record)
        self.save()
        print(
            f"Revision call {len(calls)}/{self.limits.max_calls}: {stage}, {size} prompt bytes",
            flush=True,
        )
        try:
            output, log = self.invoke(self.root, role, prompt, self.limits.timeout_seconds)
            record.update(output=output, log_path=log, output_bytes=len(output.encode()))
            if record["output_bytes"] > self.limits.max_output_bytes:
                raise SoftwareDesignError("Revision response exceeds its output allowance")
            record["status"] = "complete"
            self.save()
            return output
        except BaseException as exc:
            record.update(status="failed", error=type(exc).__name__ + ": " + str(exc))
            self.save()
            raise


# A one-attempt desktop approval. Never use repository provider URLs,
# proxy settings, redirects or alternative credentials here.
DIRECT = {
    "deepseek": ("api.deepseek.com", "/chat/completions", "deepseek-v4-pro"),
    "moonshot": ("api.moonshot.ai", "/v1/chat/completions", "kimi-k3.1-pro"),
}


def direct_review(provider, key, prompt, timeout, job=""):
    import http.client

    if not key or provider not in DIRECT:
        raise SoftwareDesignError("The selected reviewer needs its own provider key.")
    host, path, model = DIRECT[provider]
    from bob_tools import provider_policy, spending

    provider_policy.check(provider, model)
    held = spending.reserve(provider, model, len(prompt.encode()), "duplo review", job)
    client = http.client.HTTPSConnection(host, timeout=timeout)
    outcome = dict(op="uncertain")
    try:
        try:
            client.connect()
        except OSError:
            outcome = dict(op="release")
            raise
        client.request(
            "POST",
            path,
            json.dumps(
                dict(
                    model=model,
                    messages=[dict(role="user", content=prompt)],
                    **held.get("limit", {}),
                )
            ),
            {"Authorization": "Bearer " + key, "Content-Type": "application/json"},
        )
        response = client.getresponse()
        if response.status != 200:
            outcome = dict(op="finish", provider=provider, status=response.status)
            raise SoftwareDesignError(f"{provider} review failed (HTTP {response.status}).")
        data = json.loads(response.read(2 << 20))
        # Only the token counts leave this process.
        usage = data.get("usage") if isinstance(data, dict) else None
        outcome = dict(op="finish", provider=provider, status=200, body=dict(usage=usage))
        choice = data["choices"][0]
        if choice.get("finish_reason") != "stop" or not isinstance(
            choice["message"]["content"], str
        ):
            raise SoftwareDesignError("Incomplete review. Inspect the call before retrying.")
        return choice["message"]["content"], provider + "/" + str(data.get("id", ""))[:100]
    finally:
        client.close()
        spending.settle(held, **outcome)
