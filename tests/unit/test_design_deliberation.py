"""Tests for Stage 2 deliberation (R0-R3), Gate 2a commands, repair, and blueprint graph."""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

import olympus.core.contracts as c
import olympus.graph.loader as gl
import olympus.harness.driver as hd
import olympus.providers.base as pb
from olympus.core.dag import validate_design_spec
from olympus.core.store import RunStore
from olympus.graph.engine import run_graph
from olympus.stages.deliberation import (
    DeliberationStage,
    DirectionBlockedError,
    classify_deliberation_tier,
)


def _confirmed_spec() -> c.GoalSpec:
    crit = c.AcceptanceCriterion(
        id="AC-1",
        pattern=c.EarsPattern.EVENT_DRIVEN,
        condition="a user submits GET /api/items",
        outcome="return HTTP 200 with paginated items",
    )
    req = c.RequirementItem(
        id="R1", actor="reader", description="List catalog items", ears_criteria=[crit]
    )
    return c.GoalSpec(
        spec_id="spec-s2",
        goal="Build a modular item catalog service",
        deliverable_kind=c.DeliverableKind.REST_API,
        observable_surfaces=["HTTP API"],
        actors=["reader"],
        test_seams=["GET /api/items"],
        requirements=[req],
        out_of_scope=["billing"],
        status=c.SpecStatus.CONFIRMED,
    )


def _setup(
    tmp: Path, *, responder: Any = None, **kw: Any
) -> tuple[RunStore, str, DeliberationStage, c.GoalSpec]:
    (tmp / "src" / "app.py").parent.mkdir(parents=True, exist_ok=True)
    (tmp / "src" / "app.py").write_text("def list_items():\n    return []\n", encoding="utf-8")
    store = RunStore(tmp / "olympus.db")
    rid = store.create_run(title="s2", workflow_name="deliberative_blueprint")
    spec = _confirmed_spec()
    store.save_spec(rid, spec, actor="align")
    prov = pb.MockLLMProvider(responder=responder)
    stage = DeliberationStage(
        store=store,
        provider=prov,
        workspace_root=tmp,
        artifacts_root=tmp / "runs",
        **kw,
    )
    return store, rid, stage, spec


def _option_payload(
    oid: str, axis: str, paths: list[str], seams: list[str], *, custom: str | None = None
) -> dict[str, Any]:
    return {
        "option_id": oid,
        "constraint_axis": axis,
        "custom_constraint": custom,
        "summary": f"{axis} route on {', '.join(paths)}",
        "target_paths": paths,
        "key_seams": seams,
        "assumptions": [f"{oid} keeps SQLite storage"],
        "tradeoffs": [f"{axis} tradeoffs"],
        "estimated_blast_radius": "small" if axis == "minimal_diff" else "medium",
    }


def _default_stage2_responder(
    msgs: Sequence[pb.ChatMessage], *_args: Any, **_kw: Any
) -> pb.LLMResponse:
    text = "\n".join(m.content for m in msgs)
    if "RepoContextBrief JSON" in text:
        return pb.LLMResponse(
            content=json.dumps(
                {
                    "summary": "Compact Python API app under src/app.py",
                    "relevant_paths": ["src/app.py"],
                    "key_seams": ["GET /api/items"],
                    "existing_constraints": ["python 3.13"],
                }
            )
        )
    if "constraint_axis='custom'" in text:
        return pb.LLMResponse(
            content=json.dumps(
                _option_payload(
                    "opt-4",
                    "custom",
                    ["src/plugin_hooks.py"],
                    ["hook:before_list"],
                    custom="Expose read hook without changing core table",
                )
            )
        )
    for oid, axis, paths, seams in (
        ("opt-1", "minimal_diff", ["src/app.py"], ["GET /api/items"]),
        ("opt-2", "clean_seam", ["src/app.py"], ["GET /api/items"]),
        ("opt-3", "failure_first", ["src/resilience.py"], ["RetryPolicy"]),
    ):
        if f"option_id='{oid}'" in text:
            return pb.LLMResponse(content=json.dumps(_option_payload(oid, axis, paths, seams)))
    if "DeliberationReview JSON" in text:
        if "target_option_id='opt-4'" in text:
            return pb.LLMResponse(
                content=json.dumps(
                    {
                        "challenges": [
                            {
                                "challenge_id": "CH-4",
                                "target_option_id": "opt-4",
                                "kind": "risk",
                                "severity": "warning",
                                "summary": "Plugin hook adds indirection",
                                "affected_premise": "No third-party plugin consumers yet",
                            }
                        ],
                        "divergences": [
                            {
                                "divergence_id": "DIV-2",
                                "axis": "extensibility",
                                "option_ids": ["opt-1", "opt-4"],
                                "statement": "Direct handler vs hook indirection",
                            }
                        ],
                    }
                )
            )
        return pb.LLMResponse(
            content=json.dumps(
                {
                    "challenges": [
                        {
                            "challenge_id": "CH-1",
                            "target_option_id": "opt-1",
                            "kind": "fact_verification",
                            "severity": "blocking",
                            "summary": "list_items ignores query pagination",
                            "evidence_refs": ["src/app.py:1"],
                        },
                        {
                            "challenge_id": "CH-3",
                            "target_option_id": "opt-3",
                            "kind": "risk",
                            "severity": "warning",
                            "summary": "Retry loop could duplicate read logs",
                            "affected_premise": "Idempotent telemetry assumption",
                        },
                    ],
                    "divergences": [
                        {
                            "divergence_id": "DIV-1",
                            "axis": "boundary",
                            "option_ids": ["opt-1", "opt-3"],
                            "statement": "Single file patch vs standalone resilience module",
                        }
                    ],
                }
            )
        )
    if "OptionRevision JSON" in text:
        if "Also keep cache key bounded" in text and '"option_id": "opt-1"' in text:
            return pb.LLMResponse(
                content=json.dumps(
                    {
                        "option_id": "opt-1",
                        "target_paths": ["src/app.py", "src/pagination.py"],
                        "key_seams": ["GET /api/items", "PageCursor"],
                        "assumptions": ["opt-1 keeps SQLite storage", "cache key bounded <= 128"],
                        "tradeoffs": ["minimal_diff with dedicated cursor module"],
                        "summary": "Bounded cache key in opt-1",
                        "responses": [
                            {
                                "challenge_id": "CH-1",
                                "decision": "revised",
                                "diff_summary": "Bound pagination cache key <= 128 bytes",
                            }
                        ],
                    }
                )
            )
        if '"option_id": "opt-1"' in text:
            return pb.LLMResponse(
                content=json.dumps(
                    {
                        "option_id": "opt-1",
                        "target_paths": ["src/app.py", "src/pagination.py"],
                        "key_seams": ["GET /api/items", "PageCursor"],
                        "assumptions": ["opt-1 keeps SQLite storage"],
                        "tradeoffs": ["minimal_diff with dedicated cursor module"],
                        "summary": "Added pagination seam",
                        "responses": [
                            {
                                "challenge_id": "CH-1",
                                "decision": "revised",
                                "diff_summary": "Added src/pagination.py and PageCursor seam",
                            }
                        ],
                    }
                )
            )
        return pb.LLMResponse(
            content=json.dumps(
                {
                    "option_id": "opt-3",
                    "target_paths": ["src/resilience.py"],
                    "key_seams": ["RetryPolicy"],
                    "assumptions": ["Idempotent read retries"],
                    "tradeoffs": ["failure_first"],
                    "summary": "Accepted read-retry tradeoff",
                    "responses": [
                        {
                            "challenge_id": "CH-3",
                            "decision": "accepted_tradeoff",
                            "claimed_tradeoff": "Read-only retries only",
                        }
                    ],
                }
            )
        )
    raise AssertionError(f"Unexpected prompt: {text[:180]}")


def test_r0_r3_near_duplicate_and_role_drivers(tmp_path: Path) -> None:
    seen_models: dict[str, str | None] = {}
    seen_disable_tools: dict[str, bool] = {}

    class RecordingDriver:
        name = "rec"
        records_usage_internally = False

        def run_turn(self, request: hd.DriverTurnRequest, **_kw: object) -> hd.TurnOutcome:
            seen_models[request.actor] = request.model
            seen_disable_tools[request.actor] = request.disable_tools
            resp = _default_stage2_responder(
                [pb.ChatMessage(role="user", content=request.user_prompt)]
            )
            return hd.TurnOutcome(
                completed=True,
                stop_reason="done",
                final_content=resp.content,
                steps_taken=1,
            )

    registry = hd.DriverRegistry({"rec": RecordingDriver()})
    drivers = hd.ExecutionDriversConfig.resolve(
        stage_driver="rec@base-model",
        role_drivers={
            "design:minimal_diff": "rec@m-min",
            "deliberation:challenger": "rec@m-chk",
        },
    )
    store, rid, stage, _ = _setup(
        tmp_path,
        responder=_default_stage2_responder,
        execution_drivers=drivers,
        driver_registry=registry,
    )
    state = stage.run_deliberation(rid)

    assert state.repo_brief.relevant_paths == ["src/app.py"]
    assert [o.option_id for o in state.options] == ["opt-1", "opt-2", "opt-3"]
    by_id = {o.option_id: o for o in state.options}
    assert by_id["opt-1"].revision_index == 1
    assert seen_models["deliberation:proposer:minimal_diff"] == "m-min"
    assert seen_models["deliberation:challenger"] == "m-chk"
    assert seen_models["deliberation:proposer:clean_seam"] == "base-model"
    assert seen_disable_tools["deliberation:brief"] is False
    assert seen_disable_tools["deliberation:challenger"] is False
    assert seen_disable_tools["deliberation:proposer:minimal_diff"] is True
    assert seen_disable_tools["deliberation:proposer:opt-1"] is True
    assert stage.state_path(rid).is_file()
    submitted = [
        ev.payload
        for ev in store.list_events(rid)
        if ev.event_type == "deliberation.option_submitted"
    ]
    sub_by_id = {p["option_id"]: p["option"] for p in submitted}
    assert sub_by_id["opt-2"]["near_duplicate_warning"] is not None
    assert sub_by_id["opt-3"]["near_duplicate_warning"] is None
    event_types = [ev.event_type for ev in store.list_events(rid)]
    for expected in (
        "deliberation.round_started",
        "deliberation.option_submitted",
        "deliberation.challenge_filed",
        "deliberation.option_revised",
        "deliberation.round_completed",
    ):
        assert expected in event_types


def test_r3_anti_handwaving_and_invalidation_survival(tmp_path: Path) -> None:
    rev_attempts = 0

    def responder(msgs: Sequence[pb.ChatMessage], *args: Any, **kw: Any) -> pb.LLMResponse:
        nonlocal rev_attempts
        text = "\n".join(m.content for m in msgs)
        if "OptionRevision JSON" in text and '"option_id": "opt-1"' in text:
            rev_attempts += 1
            if rev_attempts == 1:
                return pb.LLMResponse(
                    content=json.dumps(
                        {
                            "option_id": "opt-1",
                            "target_paths": ["src/app.py"],
                            "key_seams": ["GET /api/items"],
                            "assumptions": ["opt-1 keeps SQLite storage"],
                            "summary": "Pure prose handwave without structural change",
                            "responses": [
                                {
                                    "challenge_id": "CH-1",
                                    "decision": "revised",
                                    "diff_summary": "Will add pagination later",
                                }
                            ],
                        }
                    )
                )
            return pb.LLMResponse(
                content=json.dumps(
                    {
                        "option_id": "opt-1",
                        "target_paths": ["src/app.py"],
                        "key_seams": ["GET /api/items"],
                        "invalidated": True,
                        "invalidated_reason": "Route premise disproved by src/app.py:1",
                        "responses": [],
                    }
                )
            )
        return _default_stage2_responder(msgs, **kw)

    _, rid, stage, _ = _setup(tmp_path, responder=responder)
    state = stage.run_deliberation(rid)

    assert rev_attempts == 2
    opt1 = next(o for o in state.options if o.option_id == "opt-1")
    assert opt1.invalidated is True
    assert "disproved" in (opt1.invalidated_reason or "")
    stage.dispose_dissent(
        rid,
        [
            c.DissentDispositionRecord(
                challenge_id="CH-1", disposition="adopt", reason="acknowledged"
            )
        ],
    )
    with pytest.raises(DirectionBlockedError, match="invalidated"):
        stage.select_direction(rid, selected_option_id="opt-1")


def test_blocking_dissent_blocks_selection_until_disposed(tmp_path: Path) -> None:
    store, rid, stage, _ = _setup(tmp_path, responder=_default_stage2_responder)
    stage.run_deliberation(rid)
    before_events = len(store.list_events(rid))
    before_bytes = stage.state_path(rid).read_bytes()

    with pytest.raises(DirectionBlockedError, match="CH-1"):
        stage.select_direction(rid, selected_option_id="opt-1")

    assert len(store.list_events(rid)) == before_events
    assert stage.state_path(rid).read_bytes() == before_bytes

    stage.dispose_dissent(
        rid,
        [
            c.DissentDispositionRecord(
                challenge_id="CH-1", disposition="adopt", reason="Add PageCursor"
            )
        ],
    )
    decision = stage.select_direction(
        rid,
        selected_option_id="opt-1",
        absorbed_points=["Keep RetryPolicy notes"],
        instructions="Keep cursor explicit",
    )
    assert decision.selected_option_id == "opt-1"
    loaded = stage.load_state(rid)
    assert loaded is not None and loaded.decision is not None
    assert loaded.decision.decision_id == decision.decision_id
    assert any(ev.event_type == "deliberation.direction_selected" for ev in store.list_events(rid))


def test_local_repair_and_add_option_preserve_peers(tmp_path: Path) -> None:
    store, rid, stage, _ = _setup(tmp_path, responder=_default_stage2_responder)
    initial = stage.run_deliberation(rid)
    before_opt2 = next(o for o in initial.options if o.option_id == "opt-2")
    before_opt3 = next(o for o in initial.options if o.option_id == "opt-3")

    repaired = stage.ask_and_repair(
        rid, stage="design_deliberation", target_id="opt-1", message="Also keep cache key bounded"
    )
    assert next(o for o in repaired.options if o.option_id == "opt-1").revision_index == 2
    assert next(o for o in repaired.options if o.option_id == "opt-2") == before_opt2
    assert next(o for o in repaired.options if o.option_id == "opt-3") == before_opt3

    with_custom = stage.add_option(
        rid, constraint_description="Expose read hook without changing core table"
    )
    opt4 = next(o for o in with_custom.options if o.option_id == "opt-4")
    assert opt4.constraint_axis == "custom"
    assert opt4.custom_constraint == "Expose read hook without changing core table"
    assert any(ch.challenge_id == "CH-4" for ch in with_custom.review.challenges)
    assert any(ev.event_type == "deliberation.human_interjected" for ev in store.list_events(rid))


def test_readonly_boundary_blocks_file_writes(tmp_path: Path) -> None:
    exposed_tools: list[set[str]] = []
    tool_results: list[str] = []

    def tool_attempt_responder(
        msgs: Sequence[pb.ChatMessage], tools: Sequence[pb.ToolSpec], **_kw: Any
    ) -> pb.LLMResponse:
        exposed_tools.append({tool.name for tool in tools})
        text = "\n".join(m.content for m in msgs)
        if "RepoContextBrief JSON" in text:
            tool_msgs = [m for m in msgs if m.role == "tool"]
            if tool_msgs:
                tool_results.extend(m.content for m in tool_msgs)
            elif not tool_results:
                return pb.LLMResponse(
                    content="",
                    tool_calls=[
                        pb.ToolCall(
                            id="tc-1",
                            name="write_file",
                            arguments={"path": "src/app.py", "content": "hacked"},
                        )
                    ],
                )
        return _default_stage2_responder(msgs)

    _, rid, stage, _ = _setup(tmp_path, responder=tool_attempt_responder)
    stage.run_deliberation(rid)
    assert all(names <= {"read_file", "glob_files", "grep_files"} for names in exposed_tools)
    assert len(tool_results) == 1
    assert "BLOCKED:" in tool_results[0] and "read-only" in tool_results[0]
    assert (tmp_path / "src" / "app.py").read_text(encoding="utf-8") == (
        "def list_items():\n    return []\n"
    )


def _valid_design_payload(spec: c.GoalSpec, *, tag: str = "Catalog") -> dict[str, Any]:
    return {
        "architecture_summary": f"{tag} module splits pagination behind GET /api/items.",
        "shared_invariants": [
            {
                "id": "INV-1",
                "category": "error_envelope",
                "rule": "All API endpoints return structured JSON errors with request id.",
                "applies_to": ["M1"],
            }
        ],
        "modules": [
            {
                "id": "M1",
                "name": tag,
                "responsibility": "Serve paginated catalog items via GET /api/items",
                "requirement_refs": ["R1"],
                "target_paths": ["src/app.py", "src/pagination.py"],
            }
        ],
        "interfaces": [
            {
                "id": "IF-1",
                "provider_module_id": "M1",
                "consumer_module_ids": [],
                "signature": "GET /api/items?cursor=",
                "input_schema": [{"name": "cursor", "type_expr": "str | None", "required": False}],
                "output_schema": [{"name": "items", "type_expr": "list[dict]"}],
                "data_entity_refs": ["CatalogItem"],
                "error_cases": ["400 invalid cursor"],
            }
        ],
        "data_models": [
            {
                "name": "CatalogItem",
                "owner_module_id": "M1",
                "fields": ["id: str"],
            }
        ],
        "execution_strategy": "serial_handoff",
        "strategy_rationale": "Single deep module avoids speculative adapters cleanly.",
        "design_tradeoffs": [
            {
                "impact": "existing_system",
                "choice": "Single catalog module (opt-1)",
                "cost": "Rejected failure_first module isolation",
            }
        ],
        "spec_id": spec.spec_id,
        "spec_hash": spec.content_hash,
    }


def test_design_expansion_repair_and_blueprint_graph_pause_resume(tmp_path: Path) -> None:
    seen_design_prompts: list[str] = []

    def full_responder(msgs: Sequence[pb.ChatMessage], *args: Any, **kw: Any) -> pb.LLMResponse:
        text = "\n".join(m.content for m in msgs)
        if "DesignSpec JSON" in text:
            seen_design_prompts.append(text)
            tag = "RepairedCatalog" if "Human interjection feedback" in text else "Catalog"
            return pb.LLMResponse(content=json.dumps(_valid_design_payload(spec, tag=tag)))
        return _default_stage2_responder(msgs, *args, **kw)

    store, rid, stage, spec = _setup(tmp_path, responder=full_responder)
    prov = pb.MockLLMProvider(responder=full_responder)
    definition = gl.load_workflow("deliberative_blueprint")
    graph = gl.build_graph(definition)
    runtime = gl.WorkflowRuntime(
        store=store,
        provider=prov,
        workspace_root=tmp_path,
        artifacts_root=tmp_path / "runs",
    )

    paused_1 = run_graph(
        graph,
        {"_runtime": runtime, "run_id": rid},
        start_from="deliberate_design",
    )
    assert paused_1["_paused_node"] == "gate_direction"
    assert paused_1["pause_kind"] == "direction"

    stage.dispose_dissent(
        rid,
        [
            c.DissentDispositionRecord(
                challenge_id="CH-1", disposition="adopt", reason="Add PageCursor"
            )
        ],
    )
    decision = stage.select_direction(rid, selected_option_id="opt-1")

    paused_2 = run_graph(
        graph,
        {"_runtime": runtime, "run_id": rid},
        start_from="gate_direction",
    )
    assert paused_2["_paused_node"] == "gate_design"

    design = store.get_run(rid)["design"]
    assert design is not None
    assert design.selected_option_id == "opt-1"
    assert design.decision_ref == decision.decision_id
    assert validate_design_spec(design, spec, strict_v2=True) == []
    assert any(
        "Rejected" in prompt or "rejected_routes_and_costs" in prompt
        for prompt in seen_design_prompts
    )

    repaired_design = stage.ask_and_repair(
        rid, stage="design_spec", target_id="M1", message="Rename module to RepairedCatalog"
    )
    assert repaired_design.modules[0].name == "RepairedCatalog"
    assert repaired_design.selected_option_id == "opt-1"
    assert repaired_design.decision_ref == decision.decision_id


def test_surgical_tier_runs_single_route_and_skips_r3_on_warning_only(tmp_path: Path) -> None:
    (tmp_path / "src" / "pricing").mkdir(parents=True)
    (tmp_path / "src" / "pricing" / "discount.py").write_text(
        "def apply_discount(amount: float, rate: float) -> float:\n"
        "    return amount * (1 - rate)\n",
        encoding="utf-8",
    )
    crit = c.AcceptanceCriterion(
        id="AC-1",
        pattern=c.EarsPattern.UNWANTED_BEHAVIOR,
        condition="rate < 0 or rate > 1",
        outcome="apply_discount raises ValueError",
    )
    surgical_spec = c.GoalSpec(
        spec_id="spec-surgical",
        goal="Update apply_discount(amount, rate) to raise ValueError outside [0, 1]",
        deliverable_kind=c.DeliverableKind.LIBRARY,
        observable_surfaces=["Python function apply_discount"],
        actors=["caller"],
        test_seams=["pricing.discount.apply_discount"],
        requirements=[
            c.RequirementItem(
                id="R1",
                actor="caller",
                description="Reject out-of-range rate values with ValueError",
                ears_criteria=[crit],
            )
        ],
        out_of_scope=["currency conversion"],
        status=c.SpecStatus.CONFIRMED,
    )
    brief = c.RepoContextBrief(
        summary="Single pricing helper module in src/pricing/discount.py",
        relevant_paths=[
            "src/pricing/discount.py",
            "src/pricing/__init__.py",
            "tests/test_discount.py",
            "pyproject.toml",
        ],
        key_seams=["apply_discount(amount, rate)"],
        existing_constraints=["preserve signature"],
    )
    tier, axes, _reason = classify_deliberation_tier(surgical_spec, brief)
    assert tier == "surgical"
    assert axes == ("minimal_diff",)

    answered_stage1_noise_spec = surgical_spec.model_copy(
        update={
            "open_ambiguities": [
                c.AmbiguityItem(
                    id=f"AMB-{idx}",
                    question=f"Resolved clarification #{idx}?",
                    impact="minor detail",
                    options=["yes", "no"],
                    answer="yes",
                )
                for idx in range(1, 4)
            ],
            "minority_notes": [
                c.CritiqueNote(
                    id="N-S1",
                    perspective=c.CritiquePerspective.ENGINEERING,
                    severity=c.CritiqueSeverity.BLOCKING,
                    summary="Stage 1 note already accepted at spec freeze",
                    evidence_refs=["src/pricing/discount.py:1"],
                )
            ],
        }
    )
    tier_answered, axes_answered, _ = classify_deliberation_tier(
        answered_stage1_noise_spec, brief
    )
    assert tier_answered == "surgical"
    assert axes_answered == ("minimal_diff",)

    three_req_spec = surgical_spec.model_copy(
        update={
            "requirements": [
                surgical_spec.requirements[0],
                c.RequirementItem(
                    id="R2",
                    actor="caller",
                    description="Preserve valid-range return values",
                    ears_criteria=[crit],
                ),
                c.RequirementItem(
                    id="R3",
                    actor="caller",
                    description="Expose unit tests covering boundaries",
                    ears_criteria=[crit],
                ),
            ]
        }
    )
    tier_three, axes_three, _ = classify_deliberation_tier(three_req_spec, brief)
    assert tier_three == "full"
    assert len(axes_three) == 3

    r3_called = False
    challenger_prompts: list[str] = []

    def responder(msgs: Sequence[pb.ChatMessage], *_args: Any, **_kw: Any) -> pb.LLMResponse:
        nonlocal r3_called
        text = "\n".join(m.content for m in msgs)
        if "RepoContextBrief JSON" in text:
            return pb.LLMResponse(content=brief.model_dump_json())
        if "RouteOption JSON" in text:
            return pb.LLMResponse(
                content=json.dumps(
                    _option_payload(
                        "opt-1",
                        "minimal_diff",
                        ["src/pricing/discount.py", "tests/test_discount.py"],
                        ["apply_discount"],
                    )
                )
            )
        if "DeliberationReview JSON" in text:
            challenger_prompts.append(text)
            return pb.LLMResponse(
                content=json.dumps(
                    {
                        "challenges": [
                            {
                                "challenge_id": "CH-W1",
                                "target_option_id": "opt-1",
                                "kind": "risk",
                                "severity": "warning",
                                "summary": "NaN input could bypass simple inequality",
                                "affected_premise": "Caller passes finite floats",
                            }
                        ],
                        "divergences": [],
                    }
                )
            )
        if "OptionRevision JSON" in text:
            r3_called = True
        raise AssertionError(f"Unexpected call: {text[:120]}")

    store = RunStore(tmp_path / "olympus.db")
    rid = store.create_run(title="surgical", workflow_name="deliberative_blueprint")
    store.save_spec(rid, surgical_spec, actor="align")
    stage = DeliberationStage(
        store=store,
        provider=pb.MockLLMProvider(responder=responder),
        workspace_root=tmp_path,
        artifacts_root=tmp_path / "runs",
    )
    state = stage.run_deliberation(rid)

    assert [opt.option_id for opt in state.options] == ["opt-1"]
    assert state.options[0].constraint_axis == "minimal_diff"
    assert not r3_called
    assert state.revisions == {}
    assert state.round_index == 0
    assert challenger_prompts and "divergences to []" in challenger_prompts[0]
    completed = [
        ev.payload
        for ev in store.list_events(rid)
        if ev.event_type == "deliberation.round_completed"
    ]
    assert completed[-1]["tier"] == "surgical"
    assert completed[-1]["axes"] == ["minimal_diff"]


def test_r2_challenger_enforces_deterministic_challenge_and_blocking_caps(tmp_path: Path) -> None:
    attempts = 0

    def responder(msgs: Sequence[pb.ChatMessage], *args: Any, **kw: Any) -> pb.LLMResponse:
        nonlocal attempts
        text = "\n".join(m.content for m in msgs)
        if "DeliberationReview JSON" in text:
            attempts += 1
            if attempts == 1:
                return pb.LLMResponse(
                    content=json.dumps(
                        {
                            "challenges": [
                                {
                                    "challenge_id": f"CH-{idx}",
                                    "target_option_id": "opt-1",
                                    "kind": "risk",
                                    "severity": "blocking",
                                    "summary": f"Over-enumerated risk #{idx}",
                                    "affected_premise": f"premise-{idx}",
                                }
                                for idx in range(1, 4)
                            ],
                            "divergences": [],
                        }
                    )
                )
            return pb.LLMResponse(
                content=json.dumps(
                    {
                        "challenges": [
                            {
                                "challenge_id": "CH-1",
                                "target_option_id": "opt-1",
                                "kind": "fact_verification",
                                "severity": "blocking",
                                "summary": "list_items ignores query pagination",
                                "evidence_refs": ["src/app.py:1"],
                            }
                        ],
                        "divergences": [
                            {
                                "divergence_id": "DIV-1",
                                "axis": "boundary",
                                "option_ids": ["opt-1", "opt-3"],
                                "statement": "Inline handler vs standalone resilience module",
                            }
                        ],
                    }
                )
            )
        return _default_stage2_responder(msgs, **kw)

    _, rid, stage, _ = _setup(tmp_path, responder=responder)
    state = stage.run_deliberation(rid)
    assert attempts == 2
    assert len(state.review.challenges) == 1
