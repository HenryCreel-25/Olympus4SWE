"""Typed contracts for the deliberative_blueprint vs product_blueprint eval suite.

All models inherit from ``olympus.core.contracts.StrictModel`` so unknown keys fail
loudly, while staying strictly isolated under ``tests/evals/`` (one-way dependency
``tests/evals/ -> src/olympus/``).
"""

from __future__ import annotations

import json
from enum import StrEnum
from pathlib import Path
from typing import Literal

from pydantic import Field, ValidationError, field_validator

from olympus.core.contracts import StrictModel
from tests.evals.schemas import RepoFileFixture

DeliberativeVariant = Literal["deliberative_blueprint", "product_blueprint"]
DeliberationFit = Literal["beneficial", "overkill"]
PreferredRouteAxis = Literal["minimal_diff", "clean_seam", "failure_first"]
DissentAction = Literal["adopt", "accept_risk", "defer_out_of_scope"]


class DeliberativeScenarioKind(StrEnum):
    """Scenario archetype in the deliberative blueprint benchmark."""

    AMBIGUOUS_PRODUCT = "ambiguous_product"
    CONTESTED_ARCHITECTURE_RFC = "contested_architecture_rfc"
    CONTROL_ANTI_PATTERN = "control_anti_pattern"


class BlindSpotAnchor(StrictModel):
    """A hidden requirement blind spot or cross-perspective constraint anchor."""

    anchor_id: str = Field(min_length=1)
    topic: str = Field(min_length=1)
    perspective_hint: Literal["product", "engineering", "qa"] = "engineering"
    keywords: list[str] = Field(min_length=1)
    required: bool = True


class ClarificationRule(StrictModel):
    """Deterministic rule used by the gate_spec controller to answer blockers."""

    rule_id: str = Field(min_length=1)
    match_keywords: list[str] = Field(min_length=1)
    answer: str = Field(min_length=1)


class DirectionGatePolicy(StrictModel):
    """Deterministic policy executed at gate_direction without human input."""

    preferred_axis: PreferredRouteAxis = "clean_seam"
    blocking_disposition: DissentAction = "adopt"
    warning_disposition: DissentAction = "accept_risk"
    absorb_adopted_challenges: bool = True
    instructions: str = ""


class DeliberativeCaseRubric(StrictModel):
    """Hidden evaluation rubric anchors never shown to the evaluated workflow."""

    stage1_blind_spot_anchors: list[BlindSpotAnchor] = Field(default_factory=list)
    expected_code_conflict_paths: list[str] = Field(default_factory=list)
    stage2_tradeoff_axes: list[str] = Field(default_factory=list)
    min_distinct_routes: int = Field(default=2, ge=0, le=4)
    expected_dissent_themes: list[str] = Field(default_factory=list)
    required_design_terms: list[str] = Field(default_factory=list)


class DeliberativeEvalCase(StrictModel):
    """One benchmark scenario loaded from ``datasets/deliberative_blueprint_v1.jsonl``."""

    case_id: str = Field(min_length=1)
    scenario_kind: DeliberativeScenarioKind
    expected_deliberation_fit: DeliberationFit
    title: str = Field(min_length=1)
    raw_goal: str = Field(min_length=1)
    initial_constraints: list[str] = Field(default_factory=list)
    repo_files: list[RepoFileFixture] = Field(min_length=1)
    clarification_oracle: list[ClarificationRule] = Field(default_factory=list)
    default_clarification_answer: str = (
        "Keep existing repository interfaces backwards-compatible and enforce "
        "deterministic validation."
    )
    direction_policy: DirectionGatePolicy = Field(default_factory=DirectionGatePolicy)
    rubric: DeliberativeCaseRubric = Field(default_factory=DeliberativeCaseRubric)
    tags: list[str] = Field(default_factory=list)

    @field_validator("case_id")
    @classmethod
    def _strip_case_id(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("case_id must be non-empty")
        return cleaned


class StageTimingSlice(StrictModel):
    """Observed wall-clock latency and token spend for one pipeline segment."""

    segment: str = Field(min_length=1)
    elapsed_s: float = Field(ge=0.0)
    llm_calls: int = Field(default=0, ge=0)
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    status: Literal["ok", "paused", "failed"] = "ok"
    detail: str = ""


class Stage1DeliberationMetrics(StrictModel):
    """Deterministic Stage 1 GoalSpec and multi-perspective critique metrics."""

    blind_spot_coverage: float = Field(ge=0.0, le=1.0)
    matched_anchor_ids: list[str] = Field(default_factory=list)
    missed_anchor_ids: list[str] = Field(default_factory=list)
    constraint_coverage: float = Field(ge=0.0, le=1.0)
    perspective_count: int = Field(default=0, ge=0, le=3)
    perspectives_present: list[str] = Field(default_factory=list)
    critique_note_count: int = Field(default=0, ge=0)
    blocking_note_count: int = Field(default=0, ge=0)
    code_conflict_count: int = Field(default=0, ge=0)
    code_conflict_path_recall: float = Field(default=0.0, ge=0.0, le=1.0)
    evidence_grounded_ratio: float = Field(default=0.0, ge=0.0, le=1.0)
    suppressed_duplicates: int = Field(default=0, ge=0)
    clarifications_applied: int = Field(default=0, ge=0)


class Stage2DeliberationMetrics(StrictModel):
    """Deterministic Stage 2 R0-R3 route diversity, challenge/rebuttal, and dissent metrics."""

    deliberation_executed: bool = False
    route_count: int = Field(default=0, ge=0)
    valid_route_count: int = Field(default=0, ge=0)
    invalidated_route_count: int = Field(default=0, ge=0)
    distinct_axis_count: int = Field(default=0, ge=0)
    near_duplicate_count: int = Field(default=0, ge=0)
    mean_route_jaccard_distance: float = Field(default=0.0, ge=0.0, le=1.0)
    route_diversity_score: float = Field(default=0.0, ge=0.0, le=1.0)
    challenge_count: int = Field(default=0, ge=0)
    blocking_challenge_count: int = Field(default=0, ge=0)
    fact_verification_count: int = Field(default=0, ge=0)
    fact_verified_valid_ratio: float = Field(default=0.0, ge=0.0, le=1.0)
    divergence_count: int = Field(default=0, ge=0)
    rebuttal_targeted_count: int = Field(default=0, ge=0)
    rebuttal_answered_count: int = Field(default=0, ge=0)
    rebuttal_effective_count: int = Field(default=0, ge=0)
    rebuttal_effectiveness_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    dissent_total_count: int = Field(default=0, ge=0)
    dissent_disposed_count: int = Field(default=0, ge=0)
    dissent_preservation_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    dissent_disposition_accuracy: float = Field(default=0.0, ge=0.0, le=1.0)
    dissent_theme_coverage: float = Field(default=0.0, ge=0.0, le=1.0)
    selected_option_id: str | None = None
    selected_option_axis: str | None = None
    decision_bound_to_design: bool = False
    rejected_tradeoffs_recorded: bool = False
    tradeoff_axis_coverage: float = Field(default=0.0, ge=0.0, le=1.0)


class DeliveryAndStabilityMetrics(StrictModel):
    """End-to-end blueprint validity, read-only boundary, schema stability, and overhead."""

    completed_to_plan: bool = False
    workspace_read_only_intact: bool = True
    design_validation_passed: bool = False
    design_violations: list[str] = Field(default_factory=list)
    plan_validation_passed: bool = False
    plan_violations: list[str] = Field(default_factory=list)
    required_design_terms_coverage: float = Field(default=0.0, ge=0.0, le=1.0)
    gates_traversed: list[str] = Field(default_factory=list)
    structured_turns_total: int = Field(default=0, ge=0)
    structured_turns_first_pass: int = Field(default=0, ge=0)
    schema_first_pass_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    retried_actors: list[str] = Field(default_factory=list)
    llm_calls: int = Field(default=0, ge=0)
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    cache_read_tokens: int = Field(default=0, ge=0)
    reasoning_tokens: int = Field(default=0, ge=0)
    total_tokens: int = Field(default=0, ge=0)
    total_latency_s: float = Field(default=0.0, ge=0.0)


class BlindedJudgePairVerdict(StrictModel):
    """Optional blinded pairwise LLM-as-judge comparison for one case."""

    case_id: str = Field(min_length=1)
    winner: Literal["deliberative_blueprint", "product_blueprint", "tie"]
    deliberative_score: float = Field(ge=0.0, le=10.0)
    product_score: float = Field(ge=0.0, le=10.0)
    deliberation_justified: bool
    rationale: str = Field(min_length=1)
    label_mapping: dict[str, DeliberativeVariant] = Field(default_factory=dict)


class DeliberativeCaseRecord(StrictModel):
    """Complete persisted record for one (case_id, variant, trial) execution."""

    case_id: str = Field(min_length=1)
    scenario_kind: DeliberativeScenarioKind
    expected_deliberation_fit: DeliberationFit
    variant: DeliberativeVariant
    trial: int = Field(default=1, ge=1)
    mode: Literal["mock", "live"]
    provider_model: str = ""
    driver_spec: str = ""
    run_id: str = Field(min_length=1)
    stage1: Stage1DeliberationMetrics
    stage2: Stage2DeliberationMetrics
    delivery: DeliveryAndStabilityMetrics
    composite_score: float = Field(ge=0.0, le=1.0)
    stage_timings: list[StageTimingSlice] = Field(default_factory=list)
    bottleneck_segment: str | None = None
    failure_stage: str | None = None
    error: str | None = None
    spec_excerpt: str = ""
    design_excerpt: str = ""
    plan_task_count: int = Field(default=0, ge=0)


class VariantAggregateScorecard(StrictModel):
    """Aggregated metrics for one workflow variant across all evaluated cases."""

    variant: DeliberativeVariant
    total_runs: int = Field(ge=0)
    completed_runs: int = Field(ge=0)
    completion_rate: float = Field(ge=0.0, le=1.0)
    read_only_intact_rate: float = Field(ge=0.0, le=1.0)
    mean_stage1_blind_spot_coverage: float = Field(ge=0.0, le=1.0)
    mean_stage1_constraint_coverage: float = Field(ge=0.0, le=1.0)
    mean_stage1_perspective_count: float = Field(ge=0.0)
    mean_stage2_route_diversity: float = Field(ge=0.0, le=1.0)
    mean_stage2_rebuttal_effectiveness: float = Field(ge=0.0, le=1.0)
    mean_stage2_dissent_preservation: float = Field(ge=0.0, le=1.0)
    mean_stage2_dissent_disposition_accuracy: float = Field(ge=0.0, le=1.0)
    mean_stage2_tradeoff_coverage: float = Field(ge=0.0, le=1.0)
    mean_design_terms_coverage: float = Field(ge=0.0, le=1.0)
    mean_schema_first_pass_rate: float = Field(ge=0.0, le=1.0)
    mean_composite_score: float = Field(ge=0.0, le=1.0)
    mean_total_tokens: float = Field(ge=0.0)
    mean_latency_s: float = Field(ge=0.0)
    mean_llm_calls: float = Field(ge=0.0)


class ScenarioKindComparison(StrictModel):
    """Head-to-head deliberative_blueprint minus product_blueprint delta per scenario kind."""

    scenario_kind: DeliberativeScenarioKind
    expected_deliberation_fit: DeliberationFit
    case_count: int = Field(ge=0)
    triangulation_delta: float
    tradeoff_coverage_delta: float
    design_terms_delta: float
    composite_score_delta: float
    token_overhead_ratio: float | None = None
    latency_overhead_ratio: float | None = None
    deliberative_completion_rate: float = Field(ge=0.0, le=1.0)
    product_completion_rate: float = Field(ge=0.0, le=1.0)


class BottleneckTraceEntry(StrictModel):
    """Top latency or failure slice extracted for Optimize-phase guidance."""

    case_id: str
    variant: DeliberativeVariant
    kind: Literal["failure", "latency_bottleneck", "schema_retry"]
    segment: str
    elapsed_s: float = Field(ge=0.0)
    total_tokens: int = Field(default=0, ge=0)
    detail: str


class DeliberativeSuiteReport(StrictModel):
    """Top-level report comparing deliberative_blueprint against product_blueprint."""

    dataset: str = Field(min_length=1)
    mode: Literal["mock", "live"]
    provider_model: str = ""
    driver_spec: str = ""
    command: str = ""
    case_ids: list[str] = Field(default_factory=list)
    variants: list[DeliberativeVariant] = Field(default_factory=list)
    trials: int = Field(default=1, ge=1)
    by_variant: dict[str, VariantAggregateScorecard] = Field(default_factory=dict)
    by_scenario_kind: list[ScenarioKindComparison] = Field(default_factory=list)
    overall_triangulation_delta: float = 0.0
    overall_token_overhead_ratio: float | None = None
    overall_latency_overhead_ratio: float | None = None
    top_bottlenecks: list[BottleneckTraceEntry] = Field(default_factory=list)
    judge_verdicts: list[BlindedJudgePairVerdict] = Field(default_factory=list)
    records: list[DeliberativeCaseRecord] = Field(default_factory=list)


def default_deliberative_dataset_path() -> Path:
    """Return the canonical deliberative blueprint benchmark JSONL path."""
    return Path(__file__).resolve().parent / "datasets" / "deliberative_blueprint_v1.jsonl"


def load_deliberative_cases(path: Path | None = None) -> list[DeliberativeEvalCase]:
    """Load and strictly validate a deliberative blueprint JSONL dataset."""
    dataset_path = path or default_deliberative_dataset_path()
    cases: list[DeliberativeEvalCase] = []
    seen_ids: set[str] = set()
    with dataset_path.open("r", encoding="utf-8") as handle:
        for lineno, raw_line in enumerate(handle, start=1):
            line = raw_line.strip()
            if not line:
                continue
            try:
                case = DeliberativeEvalCase.model_validate_json(line)
            except ValidationError as exc:
                raise ValueError(
                    f"{dataset_path.name} line {lineno}: invalid deliberative eval case ({exc})"
                ) from exc
            if case.case_id in seen_ids:
                raise ValueError(
                    f"{dataset_path.name} line {lineno}: duplicate case_id {case.case_id!r}"
                )
            seen_ids.add(case.case_id)
            cases.append(case)
    if not cases:
        raise ValueError(f"{dataset_path.name}: dataset contains no cases")
    return cases


def dump_cases_jsonl(cases: list[DeliberativeEvalCase], path: Path) -> None:
    """Serialize validated deliberative cases to JSONL (deterministic formatting)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        json.dumps(case.model_dump(mode="json"), ensure_ascii=False, separators=(",", ":"))
        for case in cases
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
