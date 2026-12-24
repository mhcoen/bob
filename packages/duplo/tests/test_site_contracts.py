"""Characterize the CLI before sharing extraction and bind plan approvals to inputs."""

import json
import os

import httpx
import pytest
from duplo import fetcher, desktop_review as dr, review_status
from test_desktop_review import prepare, plans
from test_software_design import install, sample_design, verdict


def test_existing_cli_order(monkeypatch):
    import hashlib
    import dataclasses
    from datetime import datetime

    class Fixed(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 24, tzinfo=tz)

    monkeypatch.setattr(fetcher, "datetime", Fixed)
    base = "https://example.org"
    paths = ["/docs/a", "/docs/b", "/plain", "/docs/expressions"]
    requested = []

    def fetch(url, **kwargs):
        path = url[len(base) :]
        requested.append(path)
        links = paths if path == "/" else ["/docs/c", "/"] if path == "/docs/b" else []
        html = f"<p>Text {path}</p>" + "".join(f'<a href="{x}">{x}</a>' for x in links)
        html += f"<h2>Features</h2><table><tr><th>Feature</th><th>Description</th></tr><tr><td>{path}</td><td>Sample</td></tr></table><pre>$ run {path}\nok</pre>"
        return httpx.Response(
            200,
            text=html,
            headers={"content-type": "text/html"},
            request=httpx.Request("GET", url),
        )

    monkeypatch.setattr(fetcher.httpx, "get", fetch)
    text, examples, structures, records, raw = fetcher.fetch_site(base + "/")
    assert requested == ["/", "/docs/b", "/docs/c", "/docs/a", "/plain"]
    assert list(raw) == [r.url for r in records] == [base + x.rstrip("/") for x in requested]
    assert text == "\n\n".join(
        f"=== {base + x} ===\n{fetcher.extract_text(raw[base + x.rstrip('/')])}" for x in requested
    )
    fingerprint = hashlib.sha256(
        json.dumps(
            [text, examples, structures, records, raw], default=dataclasses.asdict, sort_keys=True
        ).encode()
    ).hexdigest()
    assert len(examples) == len(structures.feature_tables) == 5
    assert fingerprint == "e72da407833102c26327178239dbd5266feb5e20c6e91b0215a67050fb1e6b5a"


@pytest.mark.parametrize("change", ["text", "site", "spec", "remove"])
def test_unchanged_design_requires_new_plan(tmp_path, monkeypatch, change):
    root = prepare(tmp_path, monkeypatch)
    install(monkeypatch, [sample_design()], [verdict(), verdict()])

    def apply(label, kind, selected=None):
        job = tmp_path / label
        job.mkdir()
        summary = dr.capture(root, job / "preview", kind, selected=selected)[0]
        result = dr.generate(
            root,
            job,
            dict(summary, selected=selected, omitApproval=summary["token"]),
            invoke=plans if kind == "plan" else dr.bounded_review._invoke,
        )
        dr.apply(root, job, result, result["confirm"])

    def check():
        fd = os.open(root, os.O_RDONLY)
        try:
            return review_status.inspect(fd, root)
        finally:
            os.close(fd)

    first = [dict(name="notes", text="first", version="v1")]
    apply("first", "design", first)
    apply("generate", "plan")
    status = check()
    assert status["state"] == "current"
    path = root / "PLAN.md"
    before = path.read_text()
    after = review_status.advance(before, [dict(id="T-000001")])
    path.write_text(after)
    receipt = root / ".mcloop/completions/one.json"
    receipt.parent.mkdir(parents=True, exist_ok=True)
    receipt.write_text(
        json.dumps(
            dict(
                id="one",
                schema_version=1,
                plan_path=str(path),
                stage="settled",
                plan_before=before,
                tasks=[dict(id="T-000001")],
                observations=[
                    dict(stage="verified"),
                    dict(stage="commit_returned", commit_hash="abc"),
                    dict(stage="plan_updated", plan_after=after),
                    dict(stage="settled"),
                ],
            )
        )
    )
    data = json.loads(receipt.read_text())
    data.update(created_at="today", check_command="check", check_output="ok")
    data["tasks"][0]["text"] = "first"
    for obs in data["observations"]:
        obs["timestamp"] = "today"
    receipt.write_text(json.dumps(data))
    assert check()["state"] == "current"
    selected = [dict(name="notes", text="second", version="v2")]
    if change == "site":
        from duplo.site_contract import digest

        selected[0].update(
            version="a" * 32,
            site=dict(
                url="https://example.org/",
                role="docs",
                heading="Example",
                source="b" * 32,
                page=0,
                start=0,
                end=6,
                extractor=1,
                digest=digest("second"),
            ),
        )
    if change == "spec":
        with (root / "SPEC.md").open("a") as stream:
            stream.write("\n## Notes\nAdditional explanation.\n")
        selected = first
    if change == "remove":
        selected = []
    apply("second", "design", selected)
    now = check()
    assert now["design"] == status["design"] and now["inputs"] != status["inputs"]
    assert now["state"] == "stale"
    apply("reapprove", "plan")
    assert check()["state"] == "current"
    assert "[x]" in path.read_text()
    assert json.loads((root / dr.RECEIPT).read_text())["design_input_digest"] == now["inputs"]


def test_format_binding_and_legacy_history():
    from duplo.review_policy import plan_binding

    a = dict(accepted=True, design_digest="D", input_digest="A", inputs={})
    b = dict(a, input_digest="B")
    legacy = dict(schema_version=1, design_digest="D")
    assert plan_binding(legacy, a, [a])
    assert not plan_binding(legacy, b, [a, b])
    assert not plan_binding(dict(legacy, design_input_digest="B"), b, [a, b])
    assert not plan_binding(legacy, a, [])
    assert not plan_binding(legacy, dict(a, inputs={"desktop_snapshots": [{"site": {}}]}), [a])
    assert not plan_binding(dict(legacy, schema_version=2), a, [a])
    assert not plan_binding(dict(legacy, schema_version=2, design_input_digest="B"), a, [a])
    assert plan_binding(dict(legacy, schema_version=2, design_input_digest="A"), a, [a])


def test_cli_refresh_preserves_snapshots(tmp_path, monkeypatch):
    from duplo.design_command import run_design
    from types import SimpleNamespace

    root = prepare(tmp_path, monkeypatch)
    job = tmp_path / "job"
    job.mkdir()
    selected = [dict(name="note", text="source", version="id")]
    approval = dr.capture(root, job / "preview", "design", selected=selected)[0]
    result = dr.generate(root, job, dict(approval, selected=selected), dr.bounded_review._invoke)
    dr.apply(root, job, result, result["confirm"])
    monkeypatch.chdir(root)
    with pytest.raises(dr.software_design.SoftwareDesignError, match="discard-snapshots"):
        run_design(SimpleNamespace(refresh=True, plan=False))
    install(monkeypatch, [sample_design()], [verdict()])
    run_design(SimpleNamespace(refresh=True, plan=False, discard_snapshots=True))
    assert not dr.prepare_inputs(root)[1].get("desktop_snapshots")


def test_estimated_budget_edges():
    from dataclasses import replace

    cfg = dr.bounded_review.ReviewLimits()

    def estimate(limits, text):
        return dr.preflight(
            dict(desktop_snapshots=[dict(name="a", text=text)]),
            [],
            None,
            "design",
            limits,
            None,
            "",
            None,
        )

    size = estimate(cfg, "x")["bytes"]
    exact = replace(cfg, max_total_prompt_bytes=size + 6)
    assert len(estimate(exact, "x")["stages"]) == 6
    assert estimate(exact, "xx")["remaining"] == 0
    with pytest.raises(ValueError, match="total prompt budget"):
        estimate(exact, "xxx")
    with pytest.raises(ValueError, match="total prompt budget"):
        estimate(exact, "éé")
    with pytest.raises(dr.software_design.SoftwareDesignError, match="8 MiB"):
        dr.preflight({}, [dict(notes="a" * (8 << 20))], None, "design", cfg, None, "", None)
