"""Exercise design review and publication with scripted model responses."""

from __future__ import annotations

import copy
import json

import pytest

from duplo import software_design as sd
from duplo.extractor import Feature
from duplo.questioner import BuildPreferences
from test_plan_author_e2e import _ScriptedModelAdapter


def sample_design(names=("Dictation",)):
    return {
        "purpose": "Insert locally recognized speech into the intended application.",
        "architecture": "A coordinator owns capture and schedules a separate inference worker.",
        "data_lifecycle": "Persist audio chunks before scheduling inference. Results name their input revision.",
        "failure_behavior": "An interrupted worker can retry recognition. Delivery requires a new user action after recovery.",
        "evolution": "Keep runtime-specific segmentation behind the worker interface.",
        "verification": "Review target selection before testing it. Test assertions may encode mistaken expectations.",
        "assumptions": [
            "Evaluate on Apple Silicon first; revisit platform support after measurements."
        ],
        "decisions": [
            {
                "id": "D-001",
                "title": "Worker ownership",
                "choice": "Use a separate inference worker.",
                "rationale": "A worker exit leaves capture and saved audio available.",
                "alternatives": [
                    {
                        "option": "Run inference in the UI process",
                        "tradeoff": "Simpler calls, with shared failure and memory pressure.",
                    }
                ],
                "consequences": "Version the request protocol and account for worker startup.",
                "reconsider_when": "Measured startup dominates short dictation latency.",
            }
        ],
        "coverage": [
            {
                "requirement": name,
                "decision_ids": ["D-001"],
                "explanation": "The coordinator owns the session across worker restarts.",
            }
            for name in names
        ],
        "open_questions": [],
    }


def verdict(decision="accept", **changes):
    checks = {
        k: True
        for k in sd._schema("software_design_verdict.json")["properties"]["checks"]["required"]
    }
    checks.update(changes)
    return json.dumps(
        {
            "decision": decision,
            "feedback": "Reviewed the worker lifetime and recovery policy.",
            "checks": checks,
        }
    )


def install(monkeypatch, proposals, judgments):
    from types import SimpleNamespace
    from duplo import bounded_review as br

    adapter = _ScriptedModelAdapter(
        {
            "propose": [json.dumps(p) for p in proposals],
            "review": ["Check delivery after a worker restart."] * 10,
            "judge": judgments,
        }
    )

    def invoke(root, role, prompt, timeout):
        patch = prompt.startswith("Correct the adjudicated")
        stage = (
            "judge"
            if prompt.startswith("Judge the design")
            else "review"
            if prompt.startswith("Review the engineering")
            else "propose"
        )
        adapter.calls.append({"state_id": stage, "prompt": prompt})
        output = adapter.invoke(SimpleNamespace(inner={"state_id": stage}))["output"]
        if stage == "review":
            output = json.dumps(
                {
                    "findings": [
                        {
                            "id": "F001",
                            "targets": ["failure_behavior"],
                            "blocking": True,
                            "problem": output,
                            "basis": "Delivery ownership needs an explicit policy.",
                        }
                    ]
                }
            )
        elif stage == "judge":
            value = json.loads(output)
            output = json.dumps(
                {
                    "verdict": value,
                    "dispositions": [
                        {
                            "id": "F001",
                            "status": "resolved" if value["decision"] == "accept" else "fix",
                            "reason": value["feedback"],
                        }
                    ],
                }
            )
        elif patch:
            context = json.loads(prompt[prompt.index("\n\n{") + 2 :])
            design = json.loads(output)
            output = json.dumps(
                {
                    "base_digest": context["base_digest"],
                    "replace": {k: v for k, v in design.items() if k != "decisions"},
                    "decisions": design["decisions"],
                }
            )
        return output, ".duplo/design-runs/scripted/log.jsonl"

    monkeypatch.setattr(br, "_invoke", invoke)
    return adapter


def make_inputs(tmp_path):
    (tmp_path / "SPEC.md").write_text("## Purpose\nLocal dictation with recoverable recordings.\n")
    return sd.design_inputs(
        tmp_path,
        "Local dictation",
        [Feature("Dictation", "Speech to text", "core")],
        [BuildPreferences("macos", "swift", [], [])],
    )


@pytest.fixture
def inputs(tmp_path):
    return make_inputs(tmp_path)


def test_real_workflow_revises_blocking_design_and_binds_plan(tmp_path, monkeypatch, inputs):
    blocked = sample_design()
    blocked["open_questions"] = [
        {
            "question": "Who owns delivery after recovery?",
            "blocking": True,
            "resolution": "Choose a delivery policy.",
        }
    ]
    adapter = install(
        monkeypatch, [blocked, sample_design()], [verdict("iterate", failures=False), verdict()]
    )
    record = sd.ensure_design(tmp_path, inputs)
    prompts = adapter.proposer_prompts()
    assert len(prompts) == 2
    assert "Delivery ownership" in prompts[1]
    assert "Local dictation" in prompts[0]
    assert "Worker ownership" in next(
        c["prompt"] for c in adapter.calls if c["state_id"] == "review"
    )
    assert sd.require_design(tmp_path, inputs)["id"] == record["id"]
    assert "D-001" in (tmp_path / sd.DESIGN_FILE).read_text()
    from duplo.council import typed_plan_from_synthesizer_text
    from duplo.planner import save_plan
    from bob_tools.planfile import load

    plan = typed_plan_from_synthesizer_text(
        "## Phase phase_001: Capture\n\n- [ ] Create capture.swift [accept: command-exit: true]\n",
        required_phase_id="phase_001",
    )
    save_plan(sd.bind_phase_plan(plan, record, ["Dictation"]), target_dir=tmp_path)
    assert f"sha256:{record['design_digest']}" in load(tmp_path / "PLAN.md").phases[0].prose
    assert "decisions: D-001" in load(tmp_path / "PLAN.md").phases[0].prose


def test_iteration_cap_cannot_publish_a_structurally_valid_unaccepted_design(
    tmp_path, monkeypatch, inputs
):
    install(monkeypatch, [sample_design()] * 4, [verdict("iterate", alternatives=False)] * 4)
    with pytest.raises(sd.SoftwareDesignError, match="not accepted"):
        sd.ensure_design(tmp_path, inputs)
    assert not (tmp_path / sd.DESIGN_FILE).exists()
    assert not (tmp_path / "PLAN.md").exists()
    assert not sd._read_state(tmp_path)["attempts"][-1]["accepted"]


def test_false_judge_check_refuses_publication(tmp_path, monkeypatch, inputs):
    install(monkeypatch, [sample_design()], [verdict(maintainability=False)])
    with pytest.raises(sd.SoftwareDesignError, match="accept every"):
        sd.ensure_design(tmp_path, inputs)
    assert not (tmp_path / sd.DESIGN_FILE).exists()


def test_retry_carries_rejected_proposal_and_review_without_accepting_it(
    tmp_path, monkeypatch, inputs
):
    install(monkeypatch, [sample_design()], [verdict("stuck", failures=False)])
    with pytest.raises(sd.SoftwareDesignError, match="not accepted"):
        sd.ensure_design(tmp_path, inputs)
    rejected = sd._read_state(tmp_path)["attempts"][-1]
    assert not (tmp_path / sd.DESIGN_FILE).exists()

    adapter = install(monkeypatch, [sample_design()], [verdict()])
    record = sd.ensure_design(tmp_path, inputs)
    assert not adapter.proposer_prompts()
    prompt = adapter.calls[0]["prompt"]
    assert "Worker ownership" in prompt
    assert sd._read_state(tmp_path)["attempts"][0] == rejected
    assert sd.require_design(tmp_path, inputs)["id"] == record["id"]


@pytest.mark.parametrize("change", ["spec", "reference", "document"])
def test_changes_during_review_preserve_originals(tmp_path, monkeypatch, inputs, change):
    if change == "reference":
        (tmp_path / "ref").mkdir()
        (tmp_path / "ref/context.md").write_text("Initial context")
        (tmp_path / "SPEC.md").write_text("## References\n- ref/context.md\n  role: docs\n")
        inputs["files"] = sd._files(tmp_path)
    adapter = install(monkeypatch, [sample_design()], [verdict()])
    invoke = adapter.invoke

    def mutate(prepared):
        if prepared.inner["state_id"] == "judge":
            name = {"spec": "SPEC.md", "reference": "ref/context.md", "document": sd.DESIGN_FILE}[
                change
            ]
            (tmp_path / name).write_text("User edit")
        return invoke(prepared)

    monkeypatch.setattr(adapter, "invoke", mutate)
    with pytest.raises(sd.SoftwareDesignError, match="changed during review"):
        sd.ensure_design(tmp_path, inputs)
    if change == "document":
        assert (tmp_path / sd.DESIGN_FILE).read_text() == "User edit"


def test_changed_requirements_invalidate_cached_review(tmp_path, monkeypatch, inputs):
    adapter = install(monkeypatch, [sample_design()], [verdict()])
    sd.ensure_design(tmp_path, inputs)
    calls = len(adapter.calls)
    sd.ensure_design(tmp_path, inputs)
    assert len(adapter.calls) == calls
    changed = copy.deepcopy(inputs)
    changed["requirements"][0]["description"] = "Changed behavior"
    with pytest.raises(sd.SoftwareDesignError, match="stale"):
        sd.require_design(tmp_path, changed)


def test_interrupted_refresh_blocks_reuse_and_keeps_old_design(tmp_path, monkeypatch, inputs):
    install(monkeypatch, [sample_design()], [verdict()])
    sd.ensure_design(tmp_path, inputs)
    before = (tmp_path / sd.DESIGN_FILE).read_bytes()

    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt

    from duplo import bounded_review

    monkeypatch.setattr(bounded_review, "_invoke", interrupt)
    with pytest.raises(KeyboardInterrupt):
        sd.ensure_design(tmp_path, inputs, refresh=True)
    assert (tmp_path / sd.DESIGN_FILE).read_bytes() == before
    with pytest.raises(sd.SoftwareDesignError, match="No accepted"):
        sd.require_design(tmp_path, inputs)


@pytest.mark.parametrize("mutation", ["duplicate", "unknown", "missing", "empty"])
def test_invalid_design_references(mutation):
    design = sample_design()
    if mutation == "duplicate":
        design["decisions"] *= 2
    elif mutation == "unknown":
        design["coverage"][0]["decision_ids"] = ["D-999"]
    elif mutation == "missing":
        design["coverage"][0]["requirement"] = "Unrequested feature"
    else:
        design["decisions"][0]["alternatives"] = []
    with pytest.raises(sd.SoftwareDesignError):
        sd.validate_design(design, ["Dictation"])


def test_corrupt_state_is_preserved(tmp_path, inputs):
    path = tmp_path / sd.STATE_FILE
    path.parent.mkdir()
    path.write_text('{"schema_version":999,"attempts":[]}')
    before = path.read_bytes()
    with pytest.raises(sd.SoftwareDesignError, match="Unsupported"):
        sd.ensure_design(tmp_path, inputs)
    assert path.read_bytes() == before


def test_structured_platform_read_without_model_call():
    from duplo.spec_reader import _parse_spec

    spec = _parse_spec(
        "## Architecture\n- platform: macos\n  language: swift\n  build: spm\n\nLocal inference.\n"
    )
    assert len(spec.platform_entries) == 1
    assert spec.platform_entries[0].language == "swift"


def test_feature_completion_does_not_invalidate_design_inputs(tmp_path, inputs):
    features = [
        Feature(
            "Dictation", "Speech to text", "core", status="implemented", implemented_in="phase_001"
        )
    ]
    after = sd.design_inputs(
        tmp_path, "Local dictation", features, [BuildPreferences("macos", "swift", [], [])]
    )
    assert after == inputs


@pytest.mark.parametrize("route", ["resume", "roadmap", "gaps", "during_gaps"])
def test_pipeline_cannot_reuse_design_for_different_inputs(tmp_path, monkeypatch, route):
    from duplo import pipeline
    from duplo.gap_detector import GapResult, MissingFeature

    monkeypatch.chdir(tmp_path)
    (tmp_path / "SPEC.md").write_text(
        "## Purpose\nTranscribe local dictation with recoverable audio and explicit delivery.\n"
    )
    spec = pipeline.read_spec()
    inputs = sd.design_inputs(
        tmp_path,
        pipeline.format_spec_for_prompt(spec),
        [Feature("Dictation", "Speech to text", "core")],
        [BuildPreferences("macos", "swift", [], [])],
    )
    install(monkeypatch, [sample_design()], [verdict()])
    record = sd.ensure_design(tmp_path, inputs)
    plan = tmp_path / "PLAN.md"
    if route != "roadmap":
        plan.write_text("## Phase 1: Capture\n\n- [ ] Capture audio\n")
    before = plan.read_bytes() if plan.exists() else None
    features = copy.deepcopy(inputs["requirements"])
    if route != "during_gaps":
        features[0]["description"] = "Transcribe offline"
    data = dict(
        features=features,
        preferences=inputs["preferences"],
        roadmap=[
            dict(
                phase=i, title=title, features=["Dictation"], design_digest=record["design_digest"]
            )
            for i, title in enumerate(["Capture", "Delivery"], 1)
        ],
    )
    (tmp_path / pipeline._DUPLO_JSON).write_text(json.dumps(data))
    monkeypatch.setattr(pipeline, "_rescrape_product_url", lambda **kw: (0, 0, ""))
    gaps = GapResult([MissingFeature(name="Dictation", reason="Missing")], [])
    monkeypatch.setattr(pipeline, "detect_gaps", lambda *args, **kwargs: gaps)
    if route == "during_gaps":
        format_tasks = pipeline.format_gap_tasks

        def change_during_format(result):
            (tmp_path / "SPEC.md").write_text("Changed while preparing gap tasks")
            return format_tasks(result)

        monkeypatch.setattr(pipeline, "format_gap_tasks", change_during_format)

    def reject_review(*args, **kwargs):
        raise sd.SoftwareDesignError("Fresh review required")

    monkeypatch.setattr(pipeline, "generate_phase_plan", lambda *a, **kw: pytest.fail("Planning"))
    monkeypatch.setattr("duplo.bounded_review.review_design", reject_review)
    # Resuming requires existing evidence. New work must obtain a fresh review.
    expected = "stale" if route in ("resume", "during_gaps") else "Fresh"
    with pytest.raises(sd.SoftwareDesignError, match=expected):
        if route in ("gaps", "during_gaps"):
            pipeline._detect_and_append_gaps(spec=spec)
        else:
            pipeline._subsequent_run()
    assert (plan.read_bytes() if plan.exists() else None) == before


@pytest.mark.parametrize("changed_file", ["SPEC.md", "PLAN.md", "requirements"])
def test_phase_generation_refuses_changed_inputs_before_save(
    tmp_path, monkeypatch, inputs, changed_file
):
    from duplo import pipeline
    from duplo.council import typed_plan_from_synthesizer_text

    monkeypatch.chdir(tmp_path)
    install(monkeypatch, [sample_design()], [verdict()])
    record = sd.ensure_design(tmp_path, inputs)

    def generate(*args, **kwargs):
        if changed_file == "requirements":
            pytest.fail("Started phase generation with stale requirements")
        (tmp_path / changed_file).write_text("Changed while planning")
        return typed_plan_from_synthesizer_text(
            "## Phase phase_001: Capture\n\n- [ ] Create capture.swift [accept: command-exit: true]\n",
            required_phase_id="phase_001",
        )

    monkeypatch.setattr(pipeline, "generate_phase_plan", generate)
    monkeypatch.setattr(pipeline, "load_frame_descriptions", lambda: [])
    description = "Transcribe offline" if changed_file == "requirements" else "Speech to text"
    count, total = pipeline._run_phase_generation_loop(
        roadmap=[{"phase": 0, "title": "Capture", "features": ["Dictation"]}],
        start_idx=0,
        phases_completed=0,
        source_url="",
        features=[Feature("Dictation", description, "core")],
        preferences=[BuildPreferences("macos", "swift", [], [])],
        spec=None,
        spec_prompt="Local dictation",
        platform_addendum="",
        prior_phases_files=[],
        project_name="Dictation",
        software_design=record,
    )
    assert (count, total) == (0, 1)
    if changed_file == "PLAN.md":
        assert (tmp_path / "PLAN.md").read_text() == "Changed while planning"
    else:
        assert not (tmp_path / "PLAN.md").exists()


def test_same_actor_configuration_is_rejected(tmp_path, monkeypatch):
    from orchestra.config import OrchestraConfig

    config = OrchestraConfig.from_dict(
        {
            "role_bindings": {
                "software_design": {
                    "pattern": "software_design",
                    "max_rounds": 4,
                    "author": {"model": "opus"},
                    "reviewer": {"model": "opus"},
                    "judge_role": {"model": "opus"},
                }
            }
        }
    )
    monkeypatch.setattr(sd, "load_config", lambda **kwargs: config)
    with pytest.raises(sd.SoftwareDesignError, match="different actor"):
        sd._configuration(tmp_path)


def test_changed_review_policy_requires_a_new_review(tmp_path, monkeypatch, inputs):
    install(monkeypatch, [sample_design()], [verdict()])
    sd.ensure_design(tmp_path, inputs)
    previous = (tmp_path / sd.DESIGN_FILE).read_bytes()
    from duplo.review_policy import DESIGN_RULES

    monkeypatch.setitem(DESIGN_RULES, "validation", 2)
    with pytest.raises(sd.SoftwareDesignError, match="policy changed"):
        sd.require_design(tmp_path, inputs)
    assert (tmp_path / sd.DESIGN_FILE).read_bytes() == previous
