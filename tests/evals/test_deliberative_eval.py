"""Offline deterministic tests for the deliberative_blueprint vs product_blueprint eval suite."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from olympus.core.contracts import (
    AcceptanceCriterion,
    ChallengeItem,
    CritiqueSeverity,
    DeliberationReview,
    DeliverableKind,
    DesignModule,
    DesignSpec,
    DesignTradeoff,
    DirectionDecision,
    DissentDispositionRecord,
    EarsPattern,
    GoalSpec,
    InterfaceContract,
    RepoContextBrief,
    RequirementItem,
    RouteOption,
    RunEvent,
    SchemaField,
    SpecStatus,
)
from olympus.providers.base import LLMResponse, MockLLMProvider
from olympus.stages.deliberation import DesignDeliberationState
from tests.evals.deliberative_runner import DeliberativeEvalRunner
from tests.evals.deliberative_schemas import (
    DeliberativeCaseRecord,
    DeliberativeScenarioKind,
    DeliveryAndStabilityMetrics,
    Stage1DeliberationMetrics,
    Stage2DeliberationMetrics,
    StageTimingSlice,
    default_deliberative_dataset_path,
    load_deliberative_cases,
)
from tests.evals.deliberative_scorers import (
    analyze_schema_first_pass,
    analyze_schema_retries,
    compute_composite_score,
    extract_top_bottlenecks,
    render_markdown_report,
    run_blinded_pair_judge,
    score_stage2,
)
from tests.evals.run_deliberative_eval import main as cli_main

_FORBIDDEN_BLINDING_TOKENS = (
    "rubric",
    "benchmark",
    "eval_case",
    "deliberative_blueprint",
    "product_blueprint",
)


def test_deliberative_dataset_covers_all_scenario_kinds_and_blinding() -> None:
    cases = load_deliberative_cases(default_deliberative_dataset_path())
    assert len(cases) >= 8

    kinds = {case.scenario_kind for case in cases}
    assert kinds == {
        DeliberativeScenarioKind.AMBIGUOUS_PRODUCT,
        DeliberativeScenarioKind.CONTESTED_ARCHITECTURE_RFC,
        DeliberativeScenarioKind.CONTROL_ANTI_PATTERN,
    }

    beneficial = [c for c in cases if c.expected_deliberation_fit == "beneficial"]
    overkill = [c for c in cases if c.expected_deliberation_fit == "overkill"]
    assert len(beneficial) >= 6
    assert len(overkill) >= 2

    for case in cases:
        assert case.rubric.stage1_blind_spot_anchors
        assert case.rubric.required_design_terms
        candidate_text = (
            case.raw_goal + "\n" + "\n".join(f.content for f in case.repo_files)
        ).lower()
        for forbidden in _FORBIDDEN_BLINDING_TOKENS:
            assert forbidden not in candidate_text, (
                f"{case.case_id} leaked blinding token {forbidden!r} into candidate prompt/repo"
            )


def test_deliberative_vs_product_mock_end_to_end_gates_and_deltas(tmp_path: Path) -> None:
    out_dir = tmp_path / "mock-run"
    runner = DeliberativeEvalRunner(
        output_dir=out_dir,
        mode="mock",
        case_ids=["DB-001", "DB-004", "DB-007"],
        with_judge=True,
        command="uv run python -m tests.evals.run_deliberative_eval --mock",
    )
    report = runner.run()

    assert len(report.records) == 6
    assert (out_dir / "records.jsonl").is_file()
    assert (out_dir / "summary.json").is_file()
    assert (out_dir / "summary.md").is_file()

    delib_agg = report.by_variant["deliberative_blueprint"]
    prod_agg = report.by_variant["product_blueprint"]
    assert delib_agg.completion_rate == 1.0
    assert prod_agg.completion_rate == 1.0
    assert delib_agg.read_only_intact_rate == 1.0
    assert prod_agg.read_only_intact_rate == 1.0
    assert delib_agg.mean_schema_first_pass_rate == 1.0
    assert prod_agg.mean_schema_first_pass_rate == 1.0

    # Gate coverage check: 4 gates for deliberative, 3 for product
    by_key = {(r.case_id, r.variant): r for r in report.records}
    for cid in ("DB-001", "DB-004", "DB-007"):
        d_rec = by_key[(cid, "deliberative_blueprint")]
        p_rec = by_key[(cid, "product_blueprint")]
        assert d_rec.delivery.gates_traversed == [
            "gate_spec",
            "gate_direction",
            "gate_design",
            "gate_plan",
        ]
        assert p_rec.delivery.gates_traversed == [
            "gate_spec",
            "gate_design",
            "gate_plan",
        ]
        assert d_rec.stage2.deliberation_executed is True
        assert p_rec.stage2.deliberation_executed is False
        if cid == "DB-007":
            assert d_rec.stage2.route_count == 1
            assert d_rec.stage2.selected_option_axis == "minimal_diff"
        else:
            assert d_rec.stage2.route_diversity_score > 0.7
        assert d_rec.stage2.rebuttal_effectiveness_rate == 1.0
        assert d_rec.stage2.dissent_preservation_rate == 1.0
        assert d_rec.stage2.dissent_disposition_accuracy == 1.0
        assert d_rec.stage2.decision_bound_to_design is True
        assert d_rec.delivery.total_tokens > p_rec.delivery.total_tokens

    # Beneficial cases show positive triangulation delta; anti-pattern scales down via surgical tier
    by_kind = {row.scenario_kind: row for row in report.by_scenario_kind}
    amb = by_kind[DeliberativeScenarioKind.AMBIGUOUS_PRODUCT]
    assert amb.triangulation_delta > 0.0
    assert by_kind[DeliberativeScenarioKind.CONTESTED_ARCHITECTURE_RFC].triangulation_delta > 0.0
    anti = by_kind[DeliberativeScenarioKind.CONTROL_ANTI_PATTERN]
    assert anti.triangulation_delta == 0.0
    assert anti.token_overhead_ratio is not None
    assert amb.token_overhead_ratio is not None
    assert anti.token_overhead_ratio < amb.token_overhead_ratio

    assert len(report.judge_verdicts) == 3
    md = render_markdown_report(report)
    assert "## Head-to-Head Variant Scorecard" in md
    assert "## Scenario-Kind Breakdown" in md
    assert "## Top Failure & Latency Bottleneck Traces" in md


def test_stage2_scorer_penalizes_near_duplicates_bad_evidence_and_undisposed_dissent(
    tmp_path: Path,
) -> None:
    case = load_deliberative_cases()[0]
    (tmp_path / "src" / "notify").mkdir(parents=True, exist_ok=True)
    (tmp_path / "src" / "notify" / "router.py").write_text("x = 1\n", encoding="utf-8")

    # Degenerate deliberation state: near-duplicate routes, out-of-range evidence line,
    # zero rebuttals, unresolved BLOCKING challenge, dropped pre-gate challenge, unbound DesignSpec.
    opt_a = RouteOption(
        option_id="opt-1",
        constraint_axis="minimal_diff",
        summary="Route A",
        target_paths=["src/notify/router.py"],
        key_seams=["send_alert"],
        near_duplicate_warning="overlaps opt-2",
    )
    opt_b = RouteOption(
        option_id="opt-2",
        constraint_axis="minimal_diff",
        summary="Route B",
        target_paths=["src/notify/router.py"],
        key_seams=["send_alert"],
        near_duplicate_warning="overlaps opt-1",
    )
    bad_challenge = ChallengeItem(
        challenge_id="CH-1",
        target_option_id="opt-1",
        kind="fact_verification",
        severity=CritiqueSeverity.BLOCKING,
        summary="Line 999 does not exist in router.py",
        evidence_refs=["src/notify/router.py:999"],
    )
    delib_state = DesignDeliberationState(
        run_id="run-bad",
        spec_id="spec-1",
        spec_hash="a" * 64,
        repo_brief=RepoContextBrief(summary="brief"),
        options=[opt_a, opt_b],
        revisions={},
        review=DeliberationReview(challenges=[bad_challenge], divergences=[]),
        decision=DirectionDecision(
            spec_hash="a" * 64,
            selected_option_id="opt-1",
            dissent_dispositions=[],
        ),
    )

    spec = GoalSpec(
        spec_id="spec-1",
        goal="Notify users",
        deliverable_kind=DeliverableKind.LIBRARY,
        observable_surfaces=["src/notify/router.py"],
        actors=["caller"],
        test_seams=["tests/test_notify.py"],
        requirements=[
            RequirementItem(
                id="R1",
                actor="caller",
                description="Send alert",
                ears_criteria=[
                    AcceptanceCriterion(
                        id="AC-1",
                        pattern=EarsPattern.EVENT_DRIVEN,
                        condition="called",
                        outcome="returns status",
                    )
                ],
            )
        ],
        status=SpecStatus.CONFIRMED,
    )
    unbound_design = DesignSpec(
        architecture_summary="Simple design",
        modules=[
            DesignModule(
                id="M1",
                name="Notify",
                responsibility="Send alert",
                requirement_refs=["R1"],
                target_paths=["src/notify/router.py"],
            )
        ],
        interfaces=[
            InterfaceContract(
                id="IF-1",
                provider_module_id="M1",
                signature="send_alert()",
                input_schema=[SchemaField(name="x", type_expr="str")],
                output_schema=[SchemaField(name="y", type_expr="dict")],
            )
        ],
        design_tradeoffs=[DesignTradeoff(impact="existing_system", choice="A", cost="B")],
        spec_id=spec.spec_id,
        spec_hash=spec.content_hash,
    )

    metrics = score_stage2(
        case,
        delib_state=delib_state,
        design=unbound_design,
        workspace_root=tmp_path,
        pre_gate_challenge_ids=["CH-1", "CH-DROPPED"],
    )
    assert metrics.near_duplicate_count == 2
    assert metrics.route_diversity_score < 0.25
    assert metrics.fact_verified_valid_ratio == 0.0
    assert metrics.rebuttal_effectiveness_rate == 0.0
    assert metrics.dissent_preservation_rate == 0.25
    assert metrics.decision_bound_to_design is False
    assert metrics.dissent_disposition_accuracy < 0.5


def test_analyze_schema_first_pass_distinguishes_multi_step_from_retries() -> None:
    seq = 0

    def _ev(actor: str, purpose: str) -> RunEvent:
        nonlocal seq
        seq += 1
        return RunEvent(
            event_seq=seq,
            run_id="r1",
            stage="budget",
            event_type="budget.settled",
            actor=actor,
            payload={"purpose": purpose, "input_tokens": 100, "output_tokens": 50},
            state_revision=seq,
        )

    events = [
        # align:proposer used 3 Pi tool steps in 1 attempt -> first-pass!
        _ev("align:proposer", "pi_step_1"),
        _ev("align:proposer", "pi_step_2"),
        _ev("align:proposer", "pi_step_3"),
        # design:architect needed a second run_turn (second pi_step_1) -> retry!
        _ev("design:architect", "pi_step_1"),
        _ev("design:architect", "pi_step_2"),
        _ev("design:architect", "pi_step_1"),
        # orchestrate:planner passed in 1 structured attempt
        _ev("orchestrate:planner", "custom_structured_1"),
    ]
    total, first_pass, rate = analyze_schema_first_pass(events, failed=False)
    assert total == 3
    assert first_pass == 2
    assert rate == round(2 / 3, 4)


def test_blinded_pair_judge_unmaps_sanitized_labels_correctly() -> None:
    case = load_deliberative_cases()[0]

    def _rec(variant: str, tokens: int) -> DeliberativeCaseRecord:
        return DeliberativeCaseRecord(
            case_id=case.case_id,
            scenario_kind=case.scenario_kind,
            expected_deliberation_fit=case.expected_deliberation_fit,
            variant=variant,  # type: ignore[arg-type]
            mode="mock",
            run_id=f"run-{variant}",
            stage1=Stage1DeliberationMetrics(blind_spot_coverage=0.8, constraint_coverage=1.0),
            stage2=Stage2DeliberationMetrics(),
            delivery=DeliveryAndStabilityMetrics(completed_to_plan=True, total_tokens=tokens),
            composite_score=0.8,
            spec_excerpt="spec",
            design_excerpt="design",
        )

    provider = MockLLMProvider(
        responder=lambda _m, _t: LLMResponse(
            content=json.dumps(
                {
                    "winner": "B",
                    "score_a": 6.5,
                    "score_b": 8.5,
                    "extra_deliberation_justified": True,
                    "rationale": "Candidate B addressed tenant isolation and retries.",
                }
            )
        )
    )
    verdict = run_blinded_pair_judge(
        case,
        deliberative_record=_rec("deliberative_blueprint", 9000),
        product_record=_rec("product_blueprint", 3000),
        provider=provider,
    )
    assert verdict.winner == verdict.label_mapping["B"]
    assert set(verdict.label_mapping.values()) == {"deliberative_blueprint", "product_blueprint"}
    if verdict.label_mapping["B"] == "deliberative_blueprint":
        assert verdict.deliberative_score == 8.5
        assert verdict.product_score == 6.5
    else:
        assert verdict.product_score == 8.5
        assert verdict.deliberative_score == 6.5


def test_cli_dry_run_mock_and_resume(tmp_path: Path) -> None:
    dry_dir = tmp_path / "dry"
    assert cli_main(["--dry-run", "--case-ids", "DB-001,DB-007", "--output-dir", str(dry_dir)]) == 0
    dry_payload = json.loads((dry_dir / "dry_run.json").read_text(encoding="utf-8"))
    assert dry_payload["cases"] == 2
    assert dry_payload["total_runs"] == 4

    run_dir = tmp_path / "run"
    assert cli_main(["--mock", "--case-ids", "DB-001", "--output-dir", str(run_dir)]) == 0
    first_records = (run_dir / "records.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(first_records) == 2

    # Resuming same directory with an added case appends only the missing case (2 new records)
    assert (
        cli_main(
            [
                "--mock",
                "--case-ids",
                "DB-001,DB-007",
                "--resume",
                str(run_dir),
                "--output-dir",
                str(run_dir),
            ]
        )
        == 0
    )
    resumed_records = (run_dir / "records.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(resumed_records) == 4


def test_dissent_disposition_record_validation_contract() -> None:
    rec = DissentDispositionRecord(
        challenge_id="CH-1",
        disposition="adopt",
        reason="Add atomic SQLite transaction guard",
    )
    assert rec.disposition == "adopt"


def test_identical_design_scores_same_tradeoff_and_composite_without_delib_leakage(
    tmp_path: Path,
) -> None:
    case = load_deliberative_cases()[0]  # DB-001
    spec = GoalSpec(
        spec_id="spec-1",
        goal="Notify users",
        deliverable_kind=DeliverableKind.LIBRARY,
        observable_surfaces=["src/notify/router.py"],
        actors=["caller"],
        test_seams=["tests/test_notify.py"],
        requirements=[
            RequirementItem(
                id="R1",
                actor="caller",
                description="Send alert",
                ears_criteria=[
                    AcceptanceCriterion(
                        id="AC-1",
                        pattern=EarsPattern.EVENT_DRIVEN,
                        condition="called",
                        outcome="returns status",
                    )
                ],
            )
        ],
        status=SpecStatus.CONFIRMED,
    )
    fixed_design = DesignSpec(
        architecture_summary="Simple alert handler.",
        modules=[
            DesignModule(
                id="M1",
                name="Notify",
                responsibility="Send alert",
                requirement_refs=["R1"],
                target_paths=["src/notify/router.py"],
            )
        ],
        interfaces=[
            InterfaceContract(
                id="IF-1",
                provider_module_id="M1",
                signature="send_alert()",
                input_schema=[SchemaField(name="x", type_expr="str")],
                output_schema=[SchemaField(name="y", type_expr="dict")],
            )
        ],
        design_tradeoffs=[DesignTradeoff(impact="existing_system", choice="A", cost="B")],
        spec_id=spec.spec_id,
        spec_hash=spec.content_hash,
    )
    delib_state = DesignDeliberationState(
        run_id="run-1",
        spec_id=spec.spec_id,
        spec_hash=spec.content_hash,
        repo_brief=RepoContextBrief(
            summary="Notes durability, latency, isolation, sqlite, retry only in brief."
        ),
        options=[
            RouteOption(
                option_id="opt-1",
                constraint_axis="minimal_diff",
                summary="Route mentioning durability and isolation",
                target_paths=["src/notify/router.py"],
                key_seams=["send_alert"],
            )
        ],
        revisions={},
        review=DeliberationReview(),
    )

    s2_product = score_stage2(case, delib_state=None, design=fixed_design, workspace_root=tmp_path)
    s2_delib = score_stage2(
        case, delib_state=delib_state, design=fixed_design, workspace_root=tmp_path
    )
    assert s2_delib.tradeoff_axis_coverage == s2_product.tradeoff_axis_coverage

    s1 = Stage1DeliberationMetrics(blind_spot_coverage=1.0, constraint_coverage=1.0)
    delivery = DeliveryAndStabilityMetrics(
        completed_to_plan=True,
        workspace_read_only_intact=True,
        required_design_terms_coverage=1.0,
    )
    assert compute_composite_score(s1, s2_delib, delivery) == compute_composite_score(
        s1, s2_product, delivery
    )


def test_adopted_dissent_missing_substantive_terms_cannot_score_full_accuracy(
    tmp_path: Path,
) -> None:
    case = load_deliberative_cases()[0]  # DB-001
    (tmp_path / "src" / "notify").mkdir(parents=True, exist_ok=True)
    (tmp_path / "src" / "notify" / "router.py").write_text("x = 1\n", encoding="utf-8")

    spec = GoalSpec(
        spec_id="spec-1",
        goal="Notify users",
        deliverable_kind=DeliverableKind.LIBRARY,
        observable_surfaces=["src/notify/router.py"],
        actors=["caller"],
        test_seams=["tests/test_notify.py"],
        requirements=[
            RequirementItem(
                id="R1",
                actor="caller",
                description="Send alert",
                ears_criteria=[
                    AcceptanceCriterion(
                        id="AC-1",
                        pattern=EarsPattern.EVENT_DRIVEN,
                        condition="called",
                        outcome="returns status",
                    )
                ],
            )
        ],
        status=SpecStatus.CONFIRMED,
    )
    adopted = ChallengeItem(
        challenge_id="CH-1",
        target_option_id="opt-1",
        kind="risk",
        severity=CritiqueSeverity.BLOCKING,
        summary="Notify requires a transactional outbox and duplicate suppression.",
        affected_premise="Direct write is sufficient",
        disposition="adopt",
        resolved=True,
        resolution_note="Adopt transactional outbox",
    )
    decision = DirectionDecision(
        spec_hash=spec.content_hash,
        selected_option_id="opt-1",
        dissent_dispositions=[
            DissentDispositionRecord(
                challenge_id="CH-1",
                disposition="adopt",
                reason="Adopt transactional outbox",
            )
        ],
    )
    delib_state = DesignDeliberationState(
        run_id="run-adopt",
        spec_id=spec.spec_id,
        spec_hash=spec.content_hash,
        repo_brief=RepoContextBrief(summary="brief"),
        options=[
            RouteOption(
                option_id="opt-1",
                constraint_axis="minimal_diff",
                summary="Route 1",
                target_paths=["src/notify/router.py"],
                key_seams=["send_alert"],
            ),
            RouteOption(
                option_id="opt-2",
                constraint_axis="failure_first",
                summary="Route 2",
                target_paths=["src/notify/outbox.py"],
                key_seams=["OutboxQueue"],
            ),
        ],
        revisions={},
        review=DeliberationReview(challenges=[adopted]),
        decision=decision,
    )
    design_without_outbox = DesignSpec(
        architecture_summary="Simple Notify wrapper with no queue.",
        modules=[
            DesignModule(
                id="M1",
                name="Notify",
                responsibility="Send alert",
                requirement_refs=["R1"],
                target_paths=["src/notify/router.py"],
            )
        ],
        interfaces=[
            InterfaceContract(
                id="IF-1",
                provider_module_id="M1",
                signature="send_alert()",
                input_schema=[SchemaField(name="x", type_expr="str")],
                output_schema=[SchemaField(name="y", type_expr="dict")],
            )
        ],
        design_tradeoffs=[DesignTradeoff(impact="existing_system", choice="opt-1", cost="opt-2")],
        spec_id=spec.spec_id,
        spec_hash=spec.content_hash,
        selected_option_id="opt-1",
        decision_ref=decision.decision_id,
    )

    metrics = score_stage2(
        case,
        delib_state=delib_state,
        design=design_without_outbox,
        workspace_root=tmp_path,
        pre_gate_challenge_ids=["CH-1"],
    )
    assert metrics.decision_bound_to_design is True
    assert metrics.dissent_disposition_accuracy < 1.0

    # Also ensure JSON schema key names (e.g. "modules") never cause false adoption hits.
    adopted_boundary = adopted.model_copy(
        update={"summary": "Notify needs a module boundary."}
    )
    delib_boundary = delib_state.model_copy(
        update={"review": DeliberationReview(challenges=[adopted_boundary])}
    )
    metrics_boundary = score_stage2(
        case,
        delib_state=delib_boundary,
        design=design_without_outbox,
        workspace_root=tmp_path,
        pre_gate_challenge_ids=["CH-1"],
    )
    assert metrics_boundary.dissent_disposition_accuracy < 1.0


def test_resume_rejects_mismatched_mode_records(tmp_path: Path) -> None:
    case = load_deliberative_cases()[0]
    live_dir = tmp_path / "live-dir"
    live_dir.mkdir()
    live_rec = DeliberativeCaseRecord(
        case_id=case.case_id,
        scenario_kind=case.scenario_kind,
        expected_deliberation_fit=case.expected_deliberation_fit,
        variant="deliberative_blueprint",
        mode="live",
        provider_model="live-model-v1",
        driver_spec="pi@live-model-v1",
        run_id="run-live-1",
        stage1=Stage1DeliberationMetrics(blind_spot_coverage=1.0, constraint_coverage=1.0),
        stage2=Stage2DeliberationMetrics(),
        delivery=DeliveryAndStabilityMetrics(completed_to_plan=True, total_tokens=10000),
        composite_score=0.9,
    )
    (live_dir / "records.jsonl").write_text(live_rec.model_dump_json() + "\n", encoding="utf-8")

    out_dir = tmp_path / "mock-resume-out"
    runner = DeliberativeEvalRunner(
        output_dir=out_dir,
        mode="mock",
        case_ids=[case.case_id],
        resume_dir=live_dir,
    )
    with pytest.raises(ValueError, match="has mode='live', expected 'mock'"):
        runner.run()


def test_retry_bottleneck_attributes_stage1_retry_to_stage1_segment() -> None:
    seq = 0

    def _ev(actor: str, purpose: str) -> RunEvent:
        nonlocal seq
        seq += 1
        return RunEvent(
            event_seq=seq,
            run_id="r1",
            stage="budget",
            event_type="budget.settled",
            actor=actor,
            payload={"purpose": purpose, "input_tokens": 100, "output_tokens": 50},
            state_revision=seq,
        )

    events = [
        _ev("align:proposer", "pi_step_1"),
        _ev("align:proposer", "pi_step_1"),
        _ev("deliberation:challenger", "pi_step_1"),
    ]
    total, first_pass, rate, retried = analyze_schema_retries(events, failed=False)
    assert (total, first_pass, rate) == (2, 1, 0.5)
    assert retried == ["align:proposer"]

    case = load_deliberative_cases()[0]
    rec = DeliberativeCaseRecord(
        case_id=case.case_id,
        scenario_kind=case.scenario_kind,
        expected_deliberation_fit=case.expected_deliberation_fit,
        variant="deliberative_blueprint",
        mode="live",
        run_id="run-r1",
        stage1=Stage1DeliberationMetrics(blind_spot_coverage=1.0, constraint_coverage=1.0),
        stage2=Stage2DeliberationMetrics(),
        delivery=DeliveryAndStabilityMetrics(
            completed_to_plan=True,
            structured_turns_total=total,
            structured_turns_first_pass=first_pass,
            schema_first_pass_rate=rate,
            retried_actors=retried,
            total_tokens=331345,
            total_latency_s=1040.829,
        ),
        composite_score=1.0,
        stage_timings=[
            StageTimingSlice(
                segment="stage1_intake_align_critic",
                elapsed_s=66.746,
                llm_calls=3,
                input_tokens=8000,
                output_tokens=4970,
            ),
            StageTimingSlice(
                segment="stage2_deliberate_design",
                elapsed_s=490.509,
                llm_calls=36,
                input_tokens=120000,
                output_tokens=65676,
            ),
        ],
        bottleneck_segment="stage2_deliberate_design",
    )
    entries = extract_top_bottlenecks([rec])
    retry_entries = [e for e in entries if e.kind == "schema_retry"]
    assert len(retry_entries) == 1
    assert retry_entries[0].segment == "stage1_intake_align_critic"
    assert retry_entries[0].elapsed_s == 66.746
    assert retry_entries[0].total_tokens == 12970
    assert "align:proposer" in retry_entries[0].detail
