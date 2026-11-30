"""Contract and gate-policy tests for the deliberation layer (#224 PR 1)."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

import olympus.core.contracts as c
import olympus.graph.loader as gl
from olympus.core.store import RunStore
from olympus.graph.engine import run_graph
from olympus.providers.base import MockLLMProvider

_EARS = c.AcceptanceCriterion(
    id="AC1",
    pattern=c.EarsPattern.EVENT_DRIVEN,
    condition="post",
    outcome="201",
)
_REQ = c.RequirementItem(id="R1", actor="client", description="post", ears_criteria=[_EARS])


def _route(
    oid: str,
    paths: list[str],
    seams: list[str] | None = None,
    assumptions: list[str] | None = None,
) -> c.RouteOption:
    return c.RouteOption(
        option_id=oid,
        constraint_axis="minimal_diff",
        summary="route summary",
        target_paths=paths,
        key_seams=seams if seams is not None else [],
        assumptions=assumptions if assumptions is not None else ["sync"],
        estimated_blast_radius="small",
    )


def _ch(
    cid: str,
    kind: c.ChallengeKind = "risk",
    sev: c.CritiqueSeverity = c.CritiqueSeverity.WARNING,
    refs: list[str] | None = None,
) -> c.ChallengeItem:
    return c.ChallengeItem(
        challenge_id=cid,
        target_option_id="o1",
        kind=kind,
        severity=sev,
        summary="concern",
        evidence_refs=refs or [],
        affected_premise="single process" if kind == "risk" else None,
    )


def _note(
    nid: str,
    *,
    blk: bool = False,
    msg: str = "x",
    ref: str | None = None,
) -> c.CritiqueNote:
    sev = c.CritiqueSeverity.BLOCKING if blk else c.CritiqueSeverity.WARNING
    return c.CritiqueNote(
        id=nid,
        perspective=c.CritiquePerspective.QA,
        severity=sev,
        summary=msg,
        evidence_refs=[ref] if ref else [],
    )


def test_deliberation_models_and_validation() -> None:
    brief = c.RepoContextBrief(summary="SQLite WAL", relevant_paths=["src/store.py"])
    assert brief.summary == "SQLite WAL"

    custom = c.RouteOption(
        option_id="o_custom",
        constraint_axis="custom",
        custom_constraint="Keep single SQLite writer",
        summary="custom route",
        target_paths=["src/store.py"],
    )
    assert custom.constraint_axis == "custom"
    assert custom.custom_constraint == "Keep single SQLite writer"
    assert (
        c.RouteOption(
            option_id="o_custom_2",
            constraint_axis="custom",
            summary="custom without detail",
            target_paths=["src/a.py"],
        ).custom_constraint
        is None
    )

    rb: dict[str, object] = {"option_id": "o1", "constraint_axis": "clean_seam", "summary": "s"}
    cb: dict[str, object] = {"challenge_id": "c", "target_option_id": "o1", "summary": "x"}
    dp: dict[str, object] = {"divergence_id": "d", "axis": "s", "statement": "x"}
    for cls, kw in (
        (c.RouteOption, {**rb, "target_paths": [" "]}),
        (c.RouteOption, {**rb, "target_paths": ["a.py"], "invalidated": True}),
        (c.ChallengeItem, {**cb, "kind": "risk", "affected_premise": ""}),
        (c.DivergencePoint, {**dp, "option_ids": ["o1", "o1"]}),
        (c.ChallengeResponse, {"challenge_id": "c1", "decision": "revised"}),
        (c.ChallengeResponse, {"challenge_id": "c1", "decision": "accepted_tradeoff"}),
        (c.DissentDispositionRecord, {"challenge_id": "c1", "disposition": "adopt", "reason": " "}),
        (c.OptionRevision, {"option_id": "o1", "target_paths": ["a.py"], "invalidated": True}),
    ):
        with pytest.raises(ValidationError):
            cls(**kw)  # type: ignore[operator]

    for bad in ([], ["src/a.py"], ["/abs/a.py:4"], ["../a.py:2"], ["a.py:9-3"], ["a.py:0"]):
        with pytest.raises(ValidationError):
            _ch("c1", kind="fact_verification", refs=bad)

    fact = _ch("c4", kind="fact_verification", refs=["src/app.py:12-18"])
    div = c.DivergencePoint(**dp, option_ids=["o1", "o2"])  # type: ignore[arg-type]
    rev = c.DeliberationReview(challenges=[fact], divergences=[div])
    assert fact.fact_verified and len(rev.divergences) == 1
    assert c.norm_alnum("  Hello, World! ") == "hello world"


def test_anti_handwaving_order_bypass_dedupe_and_dissent() -> None:
    prev = _route("o1", ["src/a.py", "src/b.py"], ["SeamA", "SeamB"], ["sync", "wal"])
    challenges = [_ch("c1"), _ch("c2")]
    r1 = c.ChallengeResponse(challenge_id="c1", decision="revised", diff_summary="prose")
    reordered = c.OptionRevision(
        option_id="o1",
        target_paths=["./src/b.py", "src/a.py"],
        key_seams=["SeamB", "SeamA"],
        assumptions=["wal", "sync"],
        responses=[r1],
    )
    errs = c.validate_revision_answers(reordered, challenges, previous=prev)
    assert any("c2" in v for v in errs)
    assert any("structural changes" in v for v in errs)

    r2 = c.ChallengeResponse(challenge_id="c2", decision="accepted_tradeoff", claimed_tradeoff="h")
    rev1 = reordered.model_copy(
        update={"target_paths": ["src/a.py", "src/b.py", "src/c.py"], "responses": [r1, r2]}
    )
    assert c.validate_revision_answers(rev1, challenges, previous=prev) == []

    # Second-round repair validation takes an OptionRevision as `previous`
    rev2_same = rev1.model_copy(
        update={
            "revision_index": 2,
            "target_paths": ["src/c.py", "src/a.py", "./src/b.py"],
        }
    )
    assert any(
        "structural changes" in v
        for v in c.validate_revision_answers(rev2_same, challenges, previous=rev1)
    )
    rev2_fixed = rev2_same.model_copy(update={"key_seams": ["SeamA", "SeamC"]})
    assert c.validate_revision_answers(rev2_fixed, challenges, previous=rev1) == []

    n1 = _note("n1", msg="Publisher onboarding flow is missing from core scope")
    n2 = _note("n2", blk=True, msg="Missing publisher onboarding flow in core scope!", ref="a:7")
    merged, suppressed = c.merge_critique_notes([n1, n2])
    assert suppressed == 1 and len(merged) == 1
    assert merged[0].severity == c.CritiqueSeverity.BLOCKING and merged[0].evidence_refs == ["a:7"]

    routes = [_route("o1", ["./s.py"]), _route("o2", ["s.py"]), _route("o3", ["b.py"], ["G"])]
    assert c.detect_near_duplicate_routes(routes) == [("o1", "o2")]

    blk = _ch("c1", sev=c.CritiqueSeverity.BLOCKING)
    disp = blk.model_copy(update={"challenge_id": "c2", "disposition": "accept_risk"})
    f2 = _ch("c3", kind="fact_verification", refs=["src/s.py:9"])
    assert c.pending_blocking_challenge_ids([blk, disp, f2]) == ["c1"]
    assert c.unresolved_fact_challenge_ids([blk, disp, f2]) == ["c3"]
    assert c.DirectionDecision(spec_hash="sha256:1", selected_option_id="o1").content_hash


def test_design_spec_refs_and_stage_gate_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    props = c.DesignSpec.model_json_schema()["properties"]
    assert "selected_option_id" not in props and "decision_ref" not in props
    mod = c.DesignModule(
        id="m1", name="Core", responsibility="n", requirement_refs=["R1"], target_paths=["a.py"]
    )
    base = c.DesignSpec(
        spec_id="s1",
        spec_hash="sha256:1",
        architecture_summary="Cohesive.",
        modules=[mod],
        shared_invariants=[c.GlobalInvariant(id="I1", category="validation", rule="strict")],
        execution_strategy=c.ExecutionStrategy.SERIAL_HANDOFF,
        strategy_rationale="Cohesive.",
    )
    assert "selected_option_id" not in base.model_dump(mode="json")
    bound = base.model_copy(update={"selected_option_id": "opt_min", "decision_ref": "dec-1"})
    assert bound.content_hash != base.content_hash and "opt_min" in bound.to_markdown()
    cl = bound.model_copy(update={"selected_option_id": None, "decision_ref": None})
    assert cl.content_hash == base.content_hash

    yp = tmp_path / "p.yaml"
    yp.write_text(
        "name: p\nnodes: [{name: gs, type: human_gate, params: {gate: spec}}]\n"
        "edges: [{source: START, target: gs}, {source: gs, target: END}]\n"
        "gate_policy: {gate_spec: auto_if_clean, gate_direction: auto_if_clean, gate_plan: auto}\n",
        encoding="utf-8",
    )
    loaded = gl.load_workflow(yp)
    assert loaded.gate_policy and loaded.gate_policy.mode_for("design") == "require_human"

    clean = c.GoalSpec(
        goal="Svc",
        deliverable_kind=c.DeliverableKind.REST_API,
        observable_surfaces=["HTTP"],
        actors=["client"],
        test_seams=["POST /notes"],
        out_of_scope=["fed"],
        requirements=[_REQ],
    )
    warned = clean.model_copy(update={"minority_notes": [_note("w1")]})
    legacy_non_canonical = c.GoalSpec(
        goal="legacy",
        out_of_scope=["none"],
        requirements=[
            c.RequirementItem(id="R1", description="legacy behavior", acceptance_criteria=["ok"])
        ],
    )
    incomplete_no_oos = c.GoalSpec(
        goal="bad",
        requirements=[c.RequirementItem(id="R1", description="x", acceptance_criteria=["y"])],
    )
    rev = c.DeliberationReview(challenges=[_ch("f1", kind="fact_verification", refs=["a.py:1"])])
    summary = c.DeliberationSummary(
        stage="design_deliberation",
        blocking_notes=[_note("b1", blk=True)],
        choices=[c.DeliberationChoice(choice_id="ch1", question="Pick?")],
    )
    for mode, gate, art, exp in (
        ("require_human", "spec", clean, "await_human"),
        ("auto_if_clean", "spec", clean, "auto_approve"),
        ("auto_if_clean", "spec", legacy_non_canonical, "auto_approve"),
        ("auto", "spec", legacy_non_canonical, "auto_approve"),
        ("auto_if_clean", "spec", warned, "await_human"),
        ("auto", "spec", warned, "auto_approve"),
        ("auto", "spec", incomplete_no_oos, "await_human"),
        ("auto", "direction", rev, "await_human"),
        ("auto", "direction", summary, "await_human"),
    ):
        assert gl._decide_stage_gate(mode, gate, art, None, "r1") == exp

    store = RunStore(tmp_path / "g.db")
    rid = store.create_run(title="gate", workflow_name="p")
    store.save_spec(rid, warned, actor="align")
    rt = gl.WorkflowRuntime(
        store=store,
        workspace_root=tmp_path,
        artifacts_root=tmp_path / "runs",
        provider=MockLLMProvider(),
        topology="service_and_ui",
        gate_policy=gl.StageGatePolicy(gate_spec="auto_if_clean"),
    )
    out = run_graph(gl.build_graph(loaded), {"run_id": rid, "_runtime": rt})
    assert out["_paused_node"] == "gs"

    seen_topologies: list[str] = []

    def fake_validate_plan(plan: object, spec: object, **kwargs: object) -> list[str]:
        del plan, spec
        seen_topologies.append(str(kwargs.get("topology")))
        return []

    monkeypatch.setattr(gl, "validate_plan", fake_validate_plan)
    assert gl._decide_stage_gate("auto", "plan", object(), rt, rid) == "auto_approve"
    assert seen_topologies == ["service_and_ui"]
