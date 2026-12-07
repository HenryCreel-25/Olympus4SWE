"""Seam-first tests for deep-module design guidance and structural design validation."""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path

from olympus.core.contracts import (
    AcceptanceCriterion,
    DesignSpec,
    DirectionDecision,
    DissentDispositionRecord,
    EarsPattern,
    ExecutionStrategy,
    GoalSpec,
    RequirementItem,
    RouteOption,
    SpecStatus,
)
from olympus.core.dag import validate_design_spec
from olympus.core.store import RunStore
from olympus.providers.base import ChatMessage, LLMResponse, MockLLMProvider, ToolSpec
from olympus.stages.design import DesignStage


def _goal_spec() -> GoalSpec:
    return GoalSpec(
        spec_id="spec-deep",
        goal="Operators manage notes through a REST API",
        deliverable_kind="rest_api",
        observable_surfaces=["HTTP API"],
        actors=["operator"],
        requirements=[
            RequirementItem(
                id="R1",
                description="Create a note through POST /notes",
                actor="operator",
                ears_criteria=[
                    AcceptanceCriterion(
                        id="R1-C1",
                        pattern=EarsPattern.EVENT_DRIVEN,
                        condition="an operator posts a note",
                        outcome="return HTTP 201 within 200 ms",
                    )
                ],
            ),
            RequirementItem(
                id="R2",
                description="Reject malformed payloads",
                actor="operator",
                ears_criteria=[
                    AcceptanceCriterion(
                        id="R2-C1",
                        pattern=EarsPattern.UNWANTED_BEHAVIOR,
                        condition="the name field is missing",
                        outcome="return HTTP 422 and never write a row",
                    )
                ],
            ),
        ],
        out_of_scope=["multi-tenant isolation"],
        constraints=["python 3.13"],
    )


def _interface(**overrides: object) -> dict[str, object]:
    data: dict[str, object] = {
        "id": "IF1",
        "provider_module_id": "M2",
        "consumer_module_ids": ["M1"],
        "signature": "create_note(name: str) -> Note",
        "input_schema": [{"name": "name", "type_expr": "str", "required": True}],
        "output_schema": [{"name": "id", "type_expr": "str", "required": True}],
        "data_entity_refs": ["Note"],
        "error_cases": ["duplicate name"],
    }
    data.update(overrides)
    return data


def _payload(spec: GoalSpec, **overrides: object) -> dict[str, object]:
    data: dict[str, object] = {
        "architecture_summary": "One deep notes module behind the HTTP seam",
        "spec_id": spec.spec_id,
        "spec_hash": spec.content_hash,
        "shared_invariants": [
            {
                "id": "INV-ERR",
                "category": "error_envelope",
                "rule": "Non-2xx responses use {error: {code, message}}.",
            }
        ],
        "modules": [
            {
                "id": "M1",
                "name": "Notes core",
                "responsibility": "Validation, storage, and the HTTP seam for notes",
                "requirement_refs": ["R1", "R2"],
                "target_paths": ["src/notes/"],
            }
        ],
        "data_models": [{"name": "Note", "fields": ["id", "name"], "owner_module_id": "M1"}],
        "interfaces": [],
        "execution_strategy": ExecutionStrategy.SERIAL_HANDOFF.value,
        "strategy_rationale": "One cohesive module; sequential delivery has no cross-module seam.",
    }
    data.update(overrides)
    return data


def test_design_stage_prompt_teaches_deep_modules_and_accepts_lean_design(
    tmp_path: Path,
) -> None:
    spec = _goal_spec()
    store = RunStore(tmp_path / ".olympus" / "olympus.db")
    run_id = store.create_run(title="deep design")
    store.save_spec(run_id, spec.model_copy(update={"status": SpecStatus.CONFIRMED}))
    payload = _payload(spec)

    def responder(messages: Sequence[ChatMessage], tools: Sequence[ToolSpec]) -> LLMResponse:
        del tools
        assert "White-Box Solution Architect" in messages[0].content
        return LLMResponse(content=json.dumps(payload))

    provider = MockLLMProvider(responder=responder)
    design = DesignStage(store, provider, tmp_path).propose_design(run_id)

    assert len(design.modules) == 1
    assert design.execution_strategy is ExecutionStrategy.SERIAL_HANDOFF
    assert design.shared_contract_paths == []

    system_prompt = provider.recorded_requests[0][0][0].content
    assert "1-3" in system_prompt
    assert "Deletion Test" in system_prompt
    assert ">= 2 real callers/adapters" in system_prompt
    assert "Real vs. hypothetical seams" in system_prompt
    assert "test_seams" in system_prompt
    assert "2-6" not in system_prompt


def test_validate_design_spec_accepts_lean_serial_handoff_without_wave0_contracts() -> None:
    spec = _goal_spec()

    single = DesignSpec.model_validate(_payload(spec))
    assert validate_design_spec(single, spec, strict_v2=True) == []

    two = DesignSpec.model_validate(
        _payload(
            spec,
            architecture_summary="HTTP edge over a deep notes store",
            modules=[
                {
                    "id": "M1",
                    "name": "HTTP edge",
                    "responsibility": "Routing and request validation",
                    "requirement_refs": ["R1", "R2"],
                    "target_paths": ["src/api/"],
                },
                {
                    "id": "M2",
                    "name": "Notes store",
                    "responsibility": "Persistence and retrieval",
                    "requirement_refs": ["R1"],
                    "target_paths": ["src/store/"],
                },
            ],
            data_models=[{"name": "Note", "fields": ["id", "name"], "owner_module_id": "M2"}],
            interfaces=[_interface()],
        )
    )
    assert two.shared_contract_paths == []
    assert validate_design_spec(two, spec, strict_v2=True) == []

    three = DesignSpec.model_validate(
        _payload(
            spec,
            architecture_summary="HTTP edge over storage and validation cores",
            modules=[
                {
                    "id": "M1",
                    "name": "HTTP edge",
                    "responsibility": "Routing and request validation",
                    "requirement_refs": ["R1", "R2"],
                    "target_paths": ["src/api/"],
                },
                {
                    "id": "M2",
                    "name": "Notes store",
                    "responsibility": "Persistence and retrieval",
                    "requirement_refs": ["R1"],
                    "target_paths": ["src/store/"],
                },
                {
                    "id": "M3",
                    "name": "Validation rules",
                    "responsibility": "Payload validation rules",
                    "requirement_refs": ["R2"],
                    "target_paths": ["src/rules/"],
                },
            ],
            data_models=[{"name": "Note", "fields": ["id", "name"], "owner_module_id": "M2"}],
            interfaces=[
                _interface(),
                _interface(
                    id="IF2",
                    provider_module_id="M3",
                    signature="validate_note(name: str) -> bool",
                    output_schema=[{"name": "ok", "type_expr": "bool", "required": True}],
                    data_entity_refs=[],
                    error_cases=["missing name"],
                ),
            ],
        )
    )
    assert validate_design_spec(three, spec, strict_v2=True) == []


def test_validate_design_spec_keeps_contract_first_parallel_multimodule_designs_valid() -> None:
    spec = _goal_spec()
    parallel = DesignSpec.model_validate(
        _payload(
            spec,
            architecture_summary="HTTP edge and notes store lock Wave 0 contracts",
            shared_contract_paths=["src/contracts/"],
            modules=[
                {
                    "id": "M1",
                    "name": "HTTP edge",
                    "responsibility": "Routing and request validation",
                    "requirement_refs": ["R1", "R2"],
                    "target_paths": ["src/api/"],
                },
                {
                    "id": "M2",
                    "name": "Notes store",
                    "responsibility": "Persistence and retrieval",
                    "requirement_refs": ["R1"],
                    "target_paths": ["src/store/"],
                },
            ],
            data_models=[{"name": "Note", "fields": ["id", "name"], "owner_module_id": "M2"}],
            interfaces=[_interface()],
            execution_strategy=ExecutionStrategy.CONTRACT_FIRST_PARALLEL.value,
            strategy_rationale="M1 and M2 build independently against src/contracts/ from Wave 0.",
        )
    )
    assert validate_design_spec(parallel, spec, strict_v2=True) == []

    shared_ownership = DesignSpec.model_validate(
        _payload(
            spec,
            architecture_summary="Two owned cores over identical requirements",
            shared_contract_paths=["src/contracts/"],
            modules=[
                {
                    "id": "M1",
                    "name": "Notes core",
                    "responsibility": "Note persistence",
                    "requirement_refs": ["R1", "R2"],
                    "target_paths": ["src/core/"],
                },
                {
                    "id": "M2",
                    "name": "Audit core",
                    "responsibility": "Audit persistence",
                    "requirement_refs": ["R1", "R2"],
                    "target_paths": ["src/audit/"],
                },
            ],
            data_models=[
                {"name": "Note", "fields": ["id", "name"], "owner_module_id": "M1"},
                {"name": "Audit", "fields": ["id"], "owner_module_id": "M2"},
            ],
            interfaces=[
                _interface(
                    provider_module_id="M1",
                    consumer_module_ids=["M2"],
                    signature="create_note(name: str) -> Note",
                    data_entity_refs=["Note"],
                )
            ],
            execution_strategy=ExecutionStrategy.CONTRACT_FIRST_PARALLEL.value,
            strategy_rationale=(
                "Both cores own distinct entities and build against Wave 0 contracts."
            ),
        )
    )
    assert validate_design_spec(shared_ownership, spec, strict_v2=True) == []


def test_direction_context_compresses_non_adopted_dissents_and_omits_duplicate_markdown(
    tmp_path: Path,
) -> None:
    store = RunStore(tmp_path / "olympus.db")
    run_id = store.create_run(title="compressed-direction")
    spec = _goal_spec().model_copy(update={"status": SpecStatus.CONFIRMED})
    store.save_spec(run_id, spec, actor="align")

    seen_prompts: list[str] = []

    def responder(messages: Sequence[ChatMessage], _tools: Sequence[ToolSpec]) -> LLMResponse:
        seen_prompts.append(messages[-1].content)
        return LLMResponse(content=json.dumps(_payload(spec)))

    stage = DesignStage(
        store=store,
        provider=MockLLMProvider(responder=responder),
        workspace_root=tmp_path,
        artifacts_root=tmp_path / "runs",
    )
    delib_artifact = tmp_path / "runs" / run_id / "deliberation-design.json"
    delib_artifact.parent.mkdir(parents=True, exist_ok=True)
    delib_artifact.write_text(
        json.dumps(
            {
                "review": {
                    "challenges": [
                        {"challenge_id": "CH-ADOPT-1", "target_option_id": "opt-1"},
                        {"challenge_id": "CH-OTHER-2", "target_option_id": "opt-2"},
                        {"challenge_id": "CH-ABSORB-2", "target_option_id": "opt-2"},
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    dispositions = [
        DissentDispositionRecord(
            challenge_id="CH-ADOPT-1",
            disposition="adopt",
            reason="Keep single transaction boundary for note writes",
        ),
        DissentDispositionRecord(
            challenge_id="CH-OTHER-2",
            disposition="adopt",
            reason="Unrelated opt-2 adapter cleanup not absorbed into opt-1",
        ),
        DissentDispositionRecord(
            challenge_id="CH-ABSORB-2",
            disposition="adopt",
            reason="Cross-route safety guard explicitly absorbed",
        ),
        *[
            DissentDispositionRecord(
                challenge_id=f"CH-WARN-{idx}",
                disposition="accept_risk",
                reason=f"Verbose accepted warning rationale #{idx}",
            )
            for idx in range(1, 11)
        ],
        *[
            DissentDispositionRecord(
                challenge_id=f"CH-DEF-{idx}",
                disposition="defer_out_of_scope",
                reason=f"Deferred item #{idx}",
            )
            for idx in range(1, 4)
        ],
    ]
    long_instructions = (
        ("Keep a single deep module. " * 12) + "Explicitly rollback on commit error."
    )
    decision = DirectionDecision(
        spec_hash=spec.content_hash,
        selected_option_id="opt-1",
        absorbed_points=[
            "[CH-ABSORB-2] Cross-route safety guard",
            *[f"Absorbed point #{idx}" for idx in range(2, 8)],
        ],
        instructions=long_instructions,
        dissent_dispositions=dispositions,
    )
    selected = RouteOption(
        option_id="opt-1",
        constraint_axis="minimal_diff",
        summary="Single cohesive notes core",
        target_paths=["src/notes/"],
        key_seams=["POST /notes"],
        assumptions=["Single SQLite file"],
        tradeoffs=["No async queue"],
    )
    rejected = RouteOption(
        option_id="opt-2",
        constraint_axis="clean_seam",
        summary="Three-layer split with adapter wrappers",
        target_paths=["src/routes/", "src/services/"],
        key_seams=["NoteService"],
        assumptions=["Multiple callers"],
        tradeoffs=["Higher indirection", "Extra files", "Cross-module boilerplate", "Dropped 4th"],
    )

    stage.propose_design(
        run_id,
        decision=decision,
        selected_option=selected,
        rejected_options=[rejected],
    )

    assert len(seen_prompts) == 1
    prompt = seen_prompts[0]
    assert "GoalSpec markdown:" not in prompt
    assert "CH-ADOPT-1" in prompt
    assert "CH-ABSORB-2" in prompt
    assert "CH-OTHER-2" not in prompt
    assert "CH-WARN-1" not in prompt
    assert "CH-DEF-1" not in prompt
    assert "accept_risk=10, defer_out_of_scope=3, non_selected_route_adopted=1" in prompt
    assert "2 additional absorbed point(s) omitted" in prompt
    assert "Explicitly rollback on commit error." in prompt
    assert "cohesion_guard" in prompt
