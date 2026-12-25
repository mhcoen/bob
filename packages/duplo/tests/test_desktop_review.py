import json
import os

import pytest

from duplo import desktop_review as dr, review_status
from test_design_plan import BODY
from test_software_design import install, sample_design, verdict

SPEC = """## Purpose
Build local dictation with recoverable recordings and explicit delivery ownership.
## Architecture
- platform: macos
  language: swift
  build: spm
## Scope
include:
  - Dictation
"""


def prepare(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    root = tmp_path / "app"
    root.mkdir()
    (root / "SPEC.md").write_text(SPEC)
    install(monkeypatch, [sample_design()], [verdict()])
    return root


def stage(tmp_path, root, kind, invoke=None):
    job = tmp_path / kind
    job.mkdir()
    summary = dr.capture(root, job / "preview", kind)[0]
    result = dr.generate(root, job, summary, invoke=invoke or dr.bounded_review._invoke)
    return job, result


def plans(work, role, prompt, timeout):
    if prompt.startswith("Write the complete"):
        return BODY, "author"
    keys = dr.PLAN_CHECKS + [x["id"] for x in dr.design_plan.PLAN_AUTHOR_CRITERIA]
    return json.dumps(
        dict(decision="accept", checks=dict.fromkeys(keys, True), feedback="Complete plan.")
    ), "review"


def test_real_review_without_publication_before_approval(tmp_path, monkeypatch):
    root = prepare(tmp_path, monkeypatch)
    for kind in ("design", "plan", "adopt"):
        job, result = stage(
            tmp_path if kind != "adopt" else tmp_path / "plan",
            root,
            "plan" if kind == "adopt" else kind,
            None if kind == "design" else plans,
        )
        if kind != "adopt":
            assert not (root / result["document"]).exists()
        dr.apply(root, job, result, result["confirm"])
        fd = os.open(root, os.O_RDONLY)
        try:
            assert review_status.inspect(fd, root)["state"] == (
                "design" if kind == "design" else "current"
            )
        finally:
            os.close(fd)


@pytest.mark.parametrize("existing", [False, True])
def test_plan_review_rechecks_inputs_at_preview_and_generation(tmp_path, monkeypatch, existing):
    root = prepare(tmp_path, monkeypatch)
    job, result = stage(tmp_path, root, "design")
    dr.apply(root, job, result, result["confirm"])
    if existing:
        job, result = stage(tmp_path, root, "plan", plans)
        dr.apply(root, job, result, result["confirm"])
    paths = [root / dr.PLAN, root / dr.RECEIPT]
    before = [path.read_bytes() if path.exists() else None for path in paths]
    job = tmp_path / "review"
    job.mkdir()
    summary = dr.capture(root, job / "preview", "plan")[0]
    spec = root / "SPEC.md"
    spec.write_text(SPEC.replace("local dictation", "offline dictation"))
    with pytest.raises(dr.software_design.SoftwareDesignError, match="stale"):
        dr.capture(root, job / "stale", "plan")
    spec.write_text(SPEC)

    # Change the staged input after capture, before either plan author can run.
    capture = dr.capture

    def change_after_capture(root, stage, *args):
        result = capture(root, stage, *args)
        (stage / "SPEC.md").write_text("Changed during review")
        return result

    monkeypatch.setattr(dr, "capture", change_after_capture)
    with pytest.raises(dr.software_design.SoftwareDesignError, match="stale"):
        dr.generate(root, job, summary, invoke=lambda *args: pytest.fail("Started a stale review"))
    assert [path.read_bytes() if path.exists() else None for path in paths] == before


def test_reject_stale_apply(tmp_path, monkeypatch):
    root = prepare(tmp_path, monkeypatch)
    job, result = stage(tmp_path, root, "design")
    (root / "SPEC.md").write_text(SPEC + "revision")
    with pytest.raises(ValueError, match="SPEC.md changed"):
        dr.apply(root, job, result, result["confirm"])
    assert not (root / "SOFTWARE_DESIGN.md").exists()


def test_preview_rejects_implicit_model_call(tmp_path, monkeypatch):
    root = prepare(tmp_path, monkeypatch)
    (root / "SPEC.md").write_text(SPEC.replace("- platform: macos", "custom architecture"))
    monkeypatch.setattr("duplo.build_prefs.query", lambda *a, **k: pytest.fail("Called model"))
    with pytest.raises(ValueError, match="structured stack"):
        dr.capture(root, tmp_path / "draft", "design")


def test_recover_interrupted_install_without_call(tmp_path, monkeypatch):
    root = prepare(tmp_path, monkeypatch)
    design = root / dr.DESIGN
    design.write_text("My original")
    job, result = stage(tmp_path, root, "design")
    key = "a" * 32
    result.update(state="applying", swaps={dr.DESIGN: key, dr.STATE: "b" * 32})
    design.rename(root / (".review-old-" + key))
    (root / (".review-new-" + key)).write_bytes((job / "candidate" / dr.DESIGN).read_bytes())
    dr.apply(root, job, result, result["confirm"])
    assert design.read_bytes() == (job / "candidate" / dr.DESIGN).read_bytes()
    assert (job / "original" / dr.DESIGN).read_text() == "My original"


def test_abandon_partial_apply_preserves_external_save(tmp_path, monkeypatch):
    root = prepare(tmp_path, monkeypatch)
    design = root / dr.DESIGN
    design.write_text("Hand written")
    job, result = stage(tmp_path, root, "design")
    real = dr.replace_exact

    def fail(root, name, *args, **kwargs):
        if name == dr.STATE:
            raise ValueError("stop between writes")
        return real(root, name, *args, **kwargs)

    monkeypatch.setattr(dr, "replace_exact", fail)
    with pytest.raises(ValueError, match="stop between"):
        dr.apply(root, job, result, result["confirm"])
    (root / "SPEC.md").write_text(SPEC + "edit")
    (root / dr.STATE).write_text("Intervening save")
    with pytest.raises(ValueError, match="changed"):
        dr.apply(root, job, result, result["confirm"])
    dr.apply(root, job, result, result["confirm"], abandon=True)
    assert result["state"] == "abandoned"
    assert design.read_text() == "Hand written"
    assert (root / dr.STATE).read_text() == "Intervening save"


def test_cli_reconstructs_accepted_snapshots(tmp_path, monkeypatch):
    root = prepare(tmp_path, monkeypatch)
    (root / dr.DESIGN).write_text("Existing idea")
    selected = [dict(name="notes", text="local context", version="id")]
    job = tmp_path / "job"
    job.mkdir()
    request = dr.capture(root, job / "preview", "design", selected=selected)[0]
    result = dr.generate(
        root, job, dict(request, selected=selected), invoke=dr.bounded_review._invoke
    )
    dr.apply(root, job, result, result["confirm"])
    inputs = dr.prepare_inputs(root)[1]
    assert inputs["desktop_snapshots"] == selected
    from duplo import pipeline
    from types import SimpleNamespace
    from duplo.questioner import BuildPreferences

    recovered = pipeline.design_inputs(
        root,
        inputs["specification"],
        [SimpleNamespace(**item) for item in inputs["requirements"]],
        [BuildPreferences(**item) for item in inputs["preferences"]],
    )
    assert recovered == inputs
    assert (
        pipeline.ensure_design(root, recovered)["id"]
        == pipeline.require_design(root, recovered)["id"]
    )
    assert "desktop_snapshots" not in dr.prepare_inputs(root, reuse_supplements=False)[1]
    assert dr.software_design.require_design(root, inputs)["accepted"]
    (root / "SPEC.md").write_text(SPEC + " change")
    assert "desktop_snapshots" not in dr.prepare_inputs(root)[1]


@pytest.mark.parametrize("provider", ["deepseek", "moonshot"])
def test_per_review_consent(tmp_path, monkeypatch, provider):
    root = prepare(tmp_path, monkeypatch)
    approval = dr.capture(root, tmp_path / "preview", "design", provider=provider)[0]

    def invoke(work, role, prompt, timeout):
        actors.append(role.adapter)
        return dr.bounded_review._invoke(work, role, prompt, timeout)

    actors = []
    (tmp_path / "unauthorized").mkdir()
    with pytest.raises(ValueError, match="Confirm the project"):
        dr.generate(root, tmp_path / "unauthorized", approval, invoke)
    assert not actors
    job = tmp_path / "authorized"
    job.mkdir()
    result = dr.generate(root, job, dict(approval, paidApproval=approval["token"]), invoke)
    assert actors == ["claude_code_text", provider, "claude_code_text"]
    assert result["state"] == "ready"
    record = json.loads((job / "candidate" / dr.STATE).read_text())["attempts"][-1]
    assert record["actors"]["reviewer"]["adapter"] == provider


def test_stop_prevents_next_call_and_publication(tmp_path, monkeypatch):
    root = prepare(tmp_path, monkeypatch)
    summary = dr.capture(root, tmp_path / "preview", "design")[0]
    job = tmp_path / "private"
    job.mkdir()
    hits = []

    def stop(work, role, prompt, timeout):
        hits.append(role.adapter)
        (job / "stop").touch()
        return dr.bounded_review._invoke(work, role, prompt, timeout)

    with pytest.raises(ValueError, match="stopped"):
        dr.generate(root, job, summary, stop)
    assert len(hits) == 1
    assert not (root / dr.DESIGN).exists()


def test_abandon_after_first_marker_and_reopen(tmp_path, monkeypatch):
    root = prepare(tmp_path, monkeypatch)
    job, result = stage(tmp_path, root, "design")
    dr.apply(root, job, result, result["confirm"])
    job, result = stage(tmp_path, root, "plan", plans)
    original = dr.replace_exact

    def fail(root, name, *args, **kwargs):
        original(root, name, *args, **kwargs)
        if name == dr.MARKER:
            raise RuntimeError("after marker")

    with monkeypatch.context() as patch:
        patch.setattr(dr, "replace_exact", fail)
        with pytest.raises(RuntimeError, match="after marker"):
            dr.apply(root, job, result, result["confirm"])
    saved = json.loads((job / "result.json").read_text())
    assert (root / dr.MARKER).exists()
    dr.apply(root, job, saved, result["confirm"], abandon=True)
    assert not (root / dr.MARKER).exists()
    assert not (root / dr.RECEIPT).exists()
    assert dr.capture(root, tmp_path / "fresh", "plan")[0]["token"]


def test_large_retry_reserves_excerpts_once(tmp_path):
    from duplo.revision_calls import RevisionSession
    from duplo.software_design import SoftwareDesignError
    from orchestra.config import RoleBinding

    sent = []
    (tmp_path / ".duplo").mkdir()
    (tmp_path / ".duplo/review-limits.json").write_text(
        json.dumps(dict(max_prompt_bytes=5000, max_total_prompt_bytes=5300))
    )
    session = RevisionSession(
        tmp_path, invoke=lambda r, a, p, t: (sent.append(p) or "done", "log")
    )
    session.correction = [
        dict(stage="design-author", text="old"),
        dict(stage="design-author", text="candidate" + "💡" * 50000 + "end"),
        dict(stage="design-review", text="objection" + ' "\n' * 50000 + "fix"),
    ]
    role = RoleBinding(adapter="codex_text", model="test")
    session.call("design-author", role, "draft", {})
    session.call("design-review", role, "review", {})
    assert all(word in sent[0] for word in ("candidate", "end", "objection", "fix", "excerpt"))
    assert "old" not in sent[0] and "previous_attempt" not in sent[1]
    calls = session.current["calls"]
    assert [c["prompt_bytes"] for c in calls] == [len((p + "\n").encode()) for p in sent]
    assert 0 < calls[0]["correction_bytes"] <= 5000 and calls[1]["correction_bytes"] == 0
    with pytest.raises(SoftwareDesignError, match="allowance"):
        session.call("design-judge", role, "x" * 500, {})
    assert len(sent) == 2
    small = tmp_path / "small"
    (small / ".duplo").mkdir(parents=True)
    (small / ".duplo/review-limits.json").write_text('{"max_prompt_bytes":50}')
    other = RevisionSession(small, invoke=session.invoke)
    other.correction = session.correction
    with pytest.raises(SoftwareDesignError, match="correction evidence"):
        other.call("design-author", role, "draft", {})
    assert not other.current["calls"] and len(sent) == 2


@pytest.mark.parametrize(
    "provider,host,path,model",
    [
        ("deepseek", "api.deepseek.com", "/chat/completions", "deepseek-v4-pro"),
        ("moonshot", "api.moonshot.ai", "/v1/chat/completions", "kimi-k3.1-pro"),
    ],
)
def test_direct_review_transport(monkeypatch, provider, host, path, model):
    from unittest.mock import Mock
    from duplo.revision_calls import direct_review
    from duplo.software_design import SoftwareDesignError

    connection = Mock()
    monkeypatch.setattr("http.client.HTTPSConnection", connection)
    client = connection.return_value
    response = client.getresponse.return_value
    response.status = 200
    response.read.return_value = (
        b'{"id":"abc","choices":[{"finish_reason":"stop","message":{"content":"ok"}}]}'
    )
    assert direct_review(provider, "synthetic", "sample", 17) == ("ok", provider + "/abc")
    connection.assert_called_once_with(host, timeout=17)
    method, url, body, headers = client.request.call_args.args
    assert (method, url, headers["Authorization"]) == ("POST", path, "Bearer synthetic")
    assert json.loads(body) == dict(model=model, messages=[dict(role="user", content="sample")])
    for code in (302, 429):
        response.status = code
        with pytest.raises(SoftwareDesignError, match=str(code)):
            direct_review(provider, "synthetic", "sample", 17)
    assert connection.call_count == client.close.call_count == client.request.call_count == 3


def test_paused_reviewer_opens_no_connection(monkeypatch, tmp_path):
    import http.client

    from bob_tools.provider_policy import ProviderPaused

    from duplo.revision_calls import direct_review

    policy = tmp_path / "policy.json"
    rule = dict(provider="moonshot", model=None, reason="Kimi is off.")
    policy.write_text(json.dumps(dict(version=1, revision=1, rules=[rule])))
    monkeypatch.setenv("BOB_PROVIDER_POLICY", str(policy))
    opened = []
    monkeypatch.setattr(http.client, "HTTPSConnection", lambda *a, **k: opened.append(a))
    with pytest.raises(ProviderPaused, match="Kimi is off"):
        direct_review("moonshot", "key", "prompt", 1)
    assert not opened


def test_provider_off_holds_before_reserving_a_call(tmp_path, monkeypatch):
    from functools import partial
    from bob_tools import provider_policy

    root = prepare(tmp_path, monkeypatch)
    path = tmp_path / "policy.json"
    monkeypatch.setenv(provider_policy.VARIABLE, str(path))

    def switch(*providers):
        rows = [dict(provider=p, model=None, reason=p + " is off.") for p in providers]
        path.write_text(json.dumps(dict(version=1, revision=1, rules=rows)))

    job = tmp_path / "design"
    seen = []

    def restore(_):
        budget = json.loads((job / "candidate/.duplo/review-budget.json").read_text())
        calls = budget["sessions"][-1]["calls"]
        seen.append((json.loads((job / "held.json").read_text())["reason"], len(calls)))
        switch()

    monkeypatch.setattr(dr.time, "sleep", restore)
    monkeypatch.setattr(provider_policy, "pause", partial(dr.hold, job))
    switch("openai", "anthropic")
    _, result = stage(tmp_path, root, "design")
    assert result["state"] == "ready"
    assert len(seen) == 1 and seen[0][1] == 0
    assert not (job / "held.json").exists()

    # Stopping while held spends nothing and leaves no uncertain call.
    switch("openai", "anthropic")
    (tmp_path / "again").mkdir()
    job = tmp_path / "again/design"
    monkeypatch.setattr(provider_policy, "pause", partial(dr.hold, job))
    monkeypatch.setattr(dr.time, "sleep", lambda _: (job / "stop").touch())
    with pytest.raises(ValueError, match="No further calls"):
        stage(tmp_path / "again", root, "design")
    budget = json.loads((job / "candidate/.duplo/review-budget.json").read_text())
    assert budget["sessions"][-1]["calls"] == []


def test_direct_review_reserves_before_sending_and_reports_usage(monkeypatch):
    from unittest.mock import Mock

    from bob_tools import spending

    from duplo.revision_calls import direct_review

    order = []
    held = dict(id="a", limit=dict(max_completion_tokens=7))
    monkeypatch.setattr(spending, "reserve", lambda *a: order.append(("reserve", a)) or held)
    monkeypatch.setattr(spending, "settle", lambda h, **k: order.append(("settle", k)))
    connection = Mock()
    monkeypatch.setattr("http.client.HTTPSConnection", connection)
    client = connection.return_value
    client.request.side_effect = lambda *a: order.append(("send", json.loads(a[2])))
    response = client.getresponse.return_value
    response.status = 200
    usage = dict(prompt_tokens=3, completion_tokens=4)
    response.read.return_value = json.dumps(
        dict(choices=[dict(finish_reason="length", message=dict(content="secret"))], usage=usage)
    ).encode()
    with pytest.raises(RuntimeError, match="Incomplete"):
        direct_review("moonshot", "key", "prompt", 1, "job")
    assert [name for name, _ in order] == ["reserve", "send", "settle"]
    assert order[0][1] == ("moonshot", "kimi-k3.1-pro", 6, "duplo review", "job")
    assert order[1][1]["max_completion_tokens"] == 7
    assert order[2][1]["body"] == dict(usage=usage)  # Billed even though the reply was cut off.
    assert "secret" not in str(order[2])

    for step, op in (("connect", "release"), ("getresponse", "uncertain")):
        order.clear()
        getattr(client, step).side_effect = TimeoutError()
        with pytest.raises(OSError):
            direct_review("moonshot", "key", "prompt", 1, "job")
        assert order[-1] == ("settle", dict(op=op))
        getattr(client, step).side_effect = None

    monkeypatch.setattr(
        spending, "reserve", Mock(side_effect=spending.SpendingRefused("Over the limit."))
    )
    connection.reset_mock()
    with pytest.raises(ValueError, match="Over the limit"):
        direct_review("moonshot", "key", "prompt", 1, "job")
    connection.assert_not_called()
