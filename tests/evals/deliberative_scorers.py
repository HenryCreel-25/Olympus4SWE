"""Deterministic structural scorers, blinded LLM-as-judge, and report builders
for comparing ``deliberative_blueprint`` against ``product_blueprint``.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from olympus.core.contracts import (
    ChallengeItem,
    DeliberationSummary,
    DesignSpec,
    GoalSpec,
    RunEvent,
    TaskPlan,
    pending_blocking_challenge_ids,
)
from olympus.core.dag import validate_design_spec, validate_plan
from olympus.providers.base import ChatMessage, LLMProvider
from olympus.stages.deliberation import DesignDeliberationState
from tests.evals.deliberative_schemas import (
    BlindedJudgePairVerdict,
    BottleneckTraceEntry,
    DeliberativeCaseRecord,
    DeliberativeEvalCase,
    DeliberativeScenarioKind,
    DeliberativeSuiteReport,
    DeliberativeVariant,
    DeliveryAndStabilityMetrics,
    ScenarioKindComparison,
    Stage1DeliberationMetrics,
    Stage2DeliberationMetrics,
    StageTimingSlice,
    VariantAggregateScorecard,
)

_TOKEN_RE = re.compile(r"[a-z0-9_]{3,}|[\u4e00-\u9fff]{2,}")
_EVIDENCE_REF_RE = re.compile(r"^(?P<path>[^\s:]+):(?P<start>[1-9]\d*)(?:-(?P<end>[1-9]\d*))?$")
_STRUCTURED_PURPOSE_RE = re.compile(r"^(?P<prefix>.+_structured)_(?P<attempt>[1-9]\d*)$")
_STEP_PURPOSE_RE = re.compile(r"^(?P<prefix>.+_step)_(?P<step>[1-9]\d*)$")
_STOPWORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "from",
        "that",
        "this",
        "into",
        "only",
        "keep",
        "must",
        "not",
        "without",
        "existing",
        "preserve",
        "avoid",
        "touch",
        "alter",
        "any",
        "other",
    }
)


def _normalize_path(raw: str) -> str:
    return re.sub(r"^(?:\./)+", "", raw.strip().replace("\\", "/")).strip("/")


def _extract_tokens(text: str) -> set[str]:
    return {
        tok
        for tok in _TOKEN_RE.findall(text.lower())
        if tok not in _STOPWORDS
    }


def _contains_any_keyword(corpus_lower: str, keywords: Sequence[str]) -> bool:
    return any(kw.strip().lower() in corpus_lower for kw in keywords if kw.strip())


def _is_valid_workspace_evidence_ref(ref: str, workspace_root: Path) -> bool:
    match = _EVIDENCE_REF_RE.match(ref.strip())
    if match is None:
        return False
    rel = _normalize_path(match.group("path"))
    target = (workspace_root / rel).resolve()
    try:
        target.relative_to(workspace_root.resolve())
    except ValueError:
        return False
    if not target.is_file():
        return False
    start = int(match.group("start"))
    end = int(match.group("end")) if match.group("end") else start
    if end < start:
        return False
    line_count = len(target.read_text(encoding="utf-8", errors="replace").splitlines())
    return start <= max(1, line_count)


def _spec_corpus(spec: GoalSpec | None, align_summary: DeliberationSummary | None) -> str:
    chunks: list[str] = []
    if spec is not None:
        chunks.append(spec.model_dump_json())
    if align_summary is not None:
        chunks.append(align_summary.model_dump_json())
    return "\n".join(chunks).lower()


def _design_corpus(
    design: DesignSpec | None,
    plan: TaskPlan | None = None,
    delib_state: DesignDeliberationState | None = None,
) -> str:
    chunks: list[str] = []
    if design is not None:
        chunks.append(design.model_dump_json())
    if plan is not None:
        chunks.append(plan.model_dump_json())
    if delib_state is not None:
        chunks.append(delib_state.model_dump_json())
    return "\n".join(chunks).lower()


def score_stage1(
    case: DeliberativeEvalCase,
    *,
    spec: GoalSpec | None,
    align_summary: DeliberationSummary | None,
    workspace_root: Path,
    clarifications_applied: int = 0,
) -> Stage1DeliberationMetrics:
    """Score Stage 1 blind-spot coverage, constraint retention, and triangulation depth."""
    corpus = _spec_corpus(spec, align_summary)
    matched: list[str] = []
    missed: list[str] = []
    for anchor in case.rubric.stage1_blind_spot_anchors:
        if _contains_any_keyword(corpus, anchor.keywords):
            matched.append(anchor.anchor_id)
        else:
            missed.append(anchor.anchor_id)
    total_anchors = len(case.rubric.stage1_blind_spot_anchors)
    blind_spot_cov = len(matched) / total_anchors if total_anchors else 1.0

    spec_only_corpus = spec.model_dump_json().lower() if spec is not None else ""
    retained = 0
    for constraint in case.initial_constraints:
        tokens = _extract_tokens(constraint)
        if not tokens:
            retained += 1
            continue
        hits = sum(1 for tok in tokens if tok in spec_only_corpus)
        if hits / len(tokens) >= 0.45:
            retained += 1
    constraint_cov = (
        retained / len(case.initial_constraints) if case.initial_constraints else 1.0
    )

    notes = list(spec.minority_notes) if spec is not None else []
    if align_summary is not None:
        seen_note_ids = {note.id for note in notes}
        for extra_note in (*align_summary.merged_notes, *align_summary.blocking_notes):
            if extra_note.id not in seen_note_ids:
                notes.append(extra_note)
                seen_note_ids.add(extra_note.id)

    perspectives = sorted({str(note.perspective) for note in notes})
    blocking_count = sum(1 for note in notes if str(note.severity) == "blocking")
    conflicts = list(align_summary.code_conflicts) if align_summary is not None else []

    evidence_items: list[list[str]] = [note.evidence_refs for note in notes] + [
        conflict.evidence_refs for conflict in conflicts
    ]
    grounded_items = sum(
        1
        for refs in evidence_items
        if refs and all(_is_valid_workspace_evidence_ref(ref, workspace_root) for ref in refs)
    )
    evidence_ratio = grounded_items / len(evidence_items) if evidence_items else 0.0

    referenced_paths: set[str] = set()
    for refs in evidence_items:
        for ref in refs:
            match = _EVIDENCE_REF_RE.match(ref.strip())
            if match is not None:
                referenced_paths.add(_normalize_path(match.group("path")))
    expected_paths = [_normalize_path(p) for p in case.rubric.expected_code_conflict_paths]
    if expected_paths:
        path_hits = sum(
            1 for expected in expected_paths if expected in referenced_paths or expected in corpus
        )
        path_recall = path_hits / len(expected_paths)
    else:
        path_recall = 1.0

    return Stage1DeliberationMetrics(
        blind_spot_coverage=round(blind_spot_cov, 4),
        matched_anchor_ids=matched,
        missed_anchor_ids=missed,
        constraint_coverage=round(constraint_cov, 4),
        perspective_count=len(perspectives),
        perspectives_present=perspectives,
        critique_note_count=len(notes),
        blocking_note_count=blocking_count,
        code_conflict_count=len(conflicts),
        code_conflict_path_recall=round(path_recall, 4),
        evidence_grounded_ratio=round(evidence_ratio, 4),
        suppressed_duplicates=align_summary.suppressed_duplicates if align_summary else 0,
        clarifications_applied=clarifications_applied,
    )


def _route_feature_set(option: Any) -> set[str]:
    paths = {_normalize_path(p).lower() for p in getattr(option, "target_paths", []) if p.strip()}
    seams = {s.strip().lower() for s in getattr(option, "key_seams", []) if s.strip()}
    return paths | seams


def _mean_pairwise_jaccard_distance(feature_sets: Sequence[set[str]]) -> float:
    n = len(feature_sets)
    if n < 2:
        return 0.0
    distances: list[float] = []
    for i in range(n):
        for j in range(i + 1, n):
            union = feature_sets[i] | feature_sets[j]
            if not union:
                distances.append(0.0)
            else:
                inter = feature_sets[i] & feature_sets[j]
                distances.append(1.0 - (len(inter) / len(union)))
    return sum(distances) / len(distances)


_CHALLENGE_NOISE_WORDS = frozenset(
    {
        "requires",
        "require",
        "needs",
        "need",
        "should",
        "leaves",
        "leave",
        "adds",
        "missing",
        "inline",
        "edit",
        "unprotected",
        "route",
        "option",
    }
)


def _distinctive_challenge_tokens(summary: str, case: DeliberativeEvalCase) -> set[str]:
    """Extract content-bearing tokens from a challenge summary, dropping case boilerplate."""
    raw_tokens = _extract_tokens(summary)
    case_boilerplate = _extract_tokens(case.title) | _CHALLENGE_NOISE_WORDS
    for fixture in case.repo_files:
        case_boilerplate |= _extract_tokens(fixture.path)
    return raw_tokens - case_boilerplate


def _design_value_tokens(design: DesignSpec) -> set[str]:
    """Extract tokens strictly from DesignSpec prose/values (never JSON schema field names)."""
    parts: list[str] = [design.architecture_summary, design.strategy_rationale]
    for inv in design.shared_invariants:
        parts.append(inv.rule)
    for mod in design.modules:
        parts.extend([mod.name, mod.responsibility, *mod.target_paths])
    for iface in design.interfaces:
        parts.extend([iface.signature, *iface.error_cases])
    for dm in design.data_models:
        parts.extend([dm.name, *dm.fields])
    for tradeoff in design.design_tradeoffs:
        parts.extend([tradeoff.choice, tradeoff.cost])
    return _extract_tokens("\n".join(parts))


def _actor_to_segment(actor: str) -> str:
    lowered = actor.strip().lower()
    if lowered.startswith("align"):
        return "stage1_intake_align_critic"
    if lowered.startswith("deliberation"):
        return "stage2_deliberate_design"
    if lowered.startswith("design"):
        return "stage2_design_and_validate"
    if lowered.startswith("orchestrate"):
        return "stage2_plan_and_validate"
    return "structured_turns"


def score_stage2(
    case: DeliberativeEvalCase,
    *,
    delib_state: DesignDeliberationState | None,
    design: DesignSpec | None,
    workspace_root: Path,
    pre_gate_challenge_ids: Sequence[str] = (),
) -> Stage2DeliberationMetrics:
    """Score Stage 2 route diversity, R2-R3 challenge/rebuttal quality, and dissent handling."""
    # Variant-neutral: measure tradeoff coverage strictly on the delivered DesignSpec,
    # never on deliberative-only intermediate artifacts (e.g. repo_brief / options).
    tradeoff_corpus = _design_corpus(design, None, None)
    expected_axes = case.rubric.stage2_tradeoff_axes
    if expected_axes:
        tradeoff_cov = sum(
            1 for kw in expected_axes if kw.strip().lower() in tradeoff_corpus
        ) / len(expected_axes)
    else:
        tradeoff_cov = 1.0

    if delib_state is None:
        return Stage2DeliberationMetrics(
            deliberation_executed=False,
            tradeoff_axis_coverage=round(tradeoff_cov, 4),
        )

    options = list(delib_state.options)
    valid_options = [opt for opt in options if not opt.invalidated]
    invalidated_count = len(options) - len(valid_options)
    distinct_axes = {opt.constraint_axis for opt in valid_options}
    near_dup_count = sum(1 for opt in options if opt.near_duplicate_warning)
    mean_jaccard = _mean_pairwise_jaccard_distance([_route_feature_set(opt) for opt in options])

    target_axis_denom = max(2, min(3, case.rubric.min_distinct_routes or 2))
    axis_score = min(1.0, len(distinct_axes) / target_axis_denom)
    dup_factor = max(0.0, 1.0 - 0.35 * near_dup_count)
    diversity_score = dup_factor * (0.5 * axis_score + 0.5 * mean_jaccard)

    challenges = list(delib_state.review.challenges)
    blocking_challenges = [ch for ch in challenges if str(ch.severity) == "blocking"]
    fact_challenges = [ch for ch in challenges if ch.kind == "fact_verification"]
    valid_fact = sum(
        1
        for ch in fact_challenges
        if ch.evidence_refs
        and all(_is_valid_workspace_evidence_ref(ref, workspace_root) for ref in ch.evidence_refs)
    )
    fact_ratio = valid_fact / len(fact_challenges) if fact_challenges else 0.0

    known_option_ids = {opt.option_id for opt in options}
    targeted_challenges = [ch for ch in challenges if ch.target_option_id in known_option_ids]
    responses_by_challenge: dict[str, tuple[Any, Any]] = {}
    for opt_id, rev_list in delib_state.revisions.items():
        for rev in rev_list:
            for resp in rev.responses:
                responses_by_challenge[resp.challenge_id] = (opt_id, resp)

    answered_count = 0
    effective_count = 0
    for ch in targeted_challenges:
        entry = responses_by_challenge.get(ch.challenge_id)
        if entry is None:
            continue
        _opt_id, resp = entry
        answered_count += 1
        if (resp.decision == "revised" and resp.diff_summary.strip()) or (
            resp.decision == "accepted_tradeoff" and resp.claimed_tradeoff.strip()
        ):
            effective_count += 1

    rebuttal_rate = (
        effective_count / len(targeted_challenges)
        if targeted_challenges
        else (1.0 if not challenges else 0.0)
    )

    # Dissent preservation & disposition accuracy across direction_gate
    current_challenge_ids = {ch.challenge_id for ch in challenges}
    baseline_ids = list(pre_gate_challenge_ids) if pre_gate_challenge_ids else [
        ch.challenge_id for ch in challenges
    ]
    preserved_ids = [cid for cid in baseline_ids if cid in current_challenge_ids]
    disposed_challenges = [ch for ch in challenges if ch.disposition is not None]
    if baseline_ids:
        preserved_ratio = len(preserved_ids) / len(baseline_ids)
        disposed_ratio = len(disposed_challenges) / len(challenges) if challenges else 1.0
        dissent_preservation = 0.5 * preserved_ratio + 0.5 * disposed_ratio
    else:
        dissent_preservation = 1.0

    decision = delib_state.decision
    selected_option_id = decision.selected_option_id if decision is not None else None
    selected_opt = next((o for o in options if o.option_id == selected_option_id), None)
    selected_axis = selected_opt.constraint_axis if selected_opt is not None else None

    decision_bound = (
        decision is not None
        and design is not None
        and design.selected_option_id == decision.selected_option_id
        and design.decision_ref == decision.decision_id
    )
    has_rejected = selected_option_id is not None and any(
        opt.option_id != selected_option_id for opt in options
    )
    rejected_recorded = (
        design is not None and len(design.design_tradeoffs) >= 1
        if has_rejected
        else design is not None
    )

    accuracy_checks: list[float] = []
    accuracy_checks.append(1.0 if not pending_blocking_challenge_ids(challenges) else 0.0)
    accuracy_checks.append(1.0 if decision_bound else 0.0)
    accuracy_checks.append(1.0 if rejected_recorded else 0.0)

    adopted_challenges: list[ChallengeItem] = [
        ch for ch in challenges if ch.disposition == "adopt"
    ]
    if adopted_challenges and design is not None:
        design_tokens = _design_value_tokens(design)
        adopted_hits = 0
        for ch in adopted_challenges:
            tokens = _distinctive_challenge_tokens(ch.summary, case)
            if not tokens:
                continue
            matched = len(tokens & design_tokens)
            if matched / len(tokens) >= 0.5:
                adopted_hits += 1
        accuracy_checks.append(adopted_hits / len(adopted_challenges))
    elif adopted_challenges:
        accuracy_checks.append(0.0)

    disposition_accuracy = sum(accuracy_checks) / len(accuracy_checks) if accuracy_checks else 0.0

    dissent_corpus = json.dumps(
        {
            "challenges": [ch.model_dump(mode="json") for ch in challenges],
            "divergences": [div.model_dump(mode="json") for div in delib_state.review.divergences],
            "dispositions": (
                [d.model_dump(mode="json") for d in decision.dissent_dispositions]
                if decision is not None
                else []
            ),
        },
        ensure_ascii=False,
    ).lower()
    expected_themes = case.rubric.expected_dissent_themes
    dissent_theme_cov = (
        sum(1 for theme in expected_themes if theme.strip().lower() in dissent_corpus)
        / len(expected_themes)
        if expected_themes
        else 1.0
    )

    return Stage2DeliberationMetrics(
        deliberation_executed=True,
        route_count=len(options),
        valid_route_count=len(valid_options),
        invalidated_route_count=invalidated_count,
        distinct_axis_count=len(distinct_axes),
        near_duplicate_count=near_dup_count,
        mean_route_jaccard_distance=round(mean_jaccard, 4),
        route_diversity_score=round(diversity_score, 4),
        challenge_count=len(challenges),
        blocking_challenge_count=len(blocking_challenges),
        fact_verification_count=len(fact_challenges),
        fact_verified_valid_ratio=round(fact_ratio, 4),
        divergence_count=len(delib_state.review.divergences),
        rebuttal_targeted_count=len(targeted_challenges),
        rebuttal_answered_count=answered_count,
        rebuttal_effective_count=effective_count,
        rebuttal_effectiveness_rate=round(rebuttal_rate, 4),
        dissent_total_count=len(challenges),
        dissent_disposed_count=len(disposed_challenges),
        dissent_preservation_rate=round(dissent_preservation, 4),
        dissent_disposition_accuracy=round(disposition_accuracy, 4),
        dissent_theme_coverage=round(dissent_theme_cov, 4),
        selected_option_id=selected_option_id,
        selected_option_axis=selected_axis,
        decision_bound_to_design=decision_bound,
        rejected_tradeoffs_recorded=rejected_recorded,
        tradeoff_axis_coverage=round(tradeoff_cov, 4),
    )


def analyze_schema_retries(
    events: Sequence[RunEvent],
    *,
    failed: bool = False,
) -> tuple[int, int, float, list[str]]:
    """Return ``(total_turns, first_pass_turns, rate, retried_actors)`` from budget events.

    Handles all production driver accounting formats:
    - ``pi_step_<n>`` / ``opencode_step_<n>`` (each ``step == 1`` starts one ``run_turn`` attempt)
    - ``<driver>_structured_<attempt>`` (from ``_settle_turn_usage``)
    - empty ``purpose`` (from ``RunStore.settle_llm_call`` used by ``MockProviderTestDriver``)
    """
    attempts_by_actor: dict[str, int] = {}
    last_actor: str | None = None

    for event in events:
        if event.event_type != "budget.settled":
            continue
        actor = event.actor.strip()
        if not actor:
            continue
        last_actor = actor
        purpose = str(event.payload.get("purpose") or "").strip()

        step_match = _STEP_PURPOSE_RE.match(purpose)
        if step_match is not None:
            step_num = int(step_match.group("step"))
            if step_num == 1:
                attempts_by_actor[actor] = attempts_by_actor.get(actor, 0) + 1
            elif actor not in attempts_by_actor:
                attempts_by_actor[actor] = 1
            continue

        struct_match = _STRUCTURED_PURPOSE_RE.match(purpose)
        if struct_match is not None:
            attempt_num = int(struct_match.group("attempt"))
            attempts_by_actor[actor] = max(attempts_by_actor.get(actor, 0), attempt_num)
            continue

        attempts_by_actor[actor] = attempts_by_actor.get(actor, 0) + 1

    if failed:
        if last_actor is not None:
            attempts_by_actor[last_actor] = max(attempts_by_actor.get(last_actor, 0), 2)
        else:
            attempts_by_actor["__failed_turn__"] = 2

    if not attempts_by_actor:
        return 0, 0, 0.0 if failed else 1.0, []
    total = len(attempts_by_actor)
    retried = [actor for actor, attempts in attempts_by_actor.items() if attempts > 1]
    first_pass = total - len(retried)
    return total, first_pass, round(first_pass / total, 4), retried


def analyze_schema_first_pass(
    events: Sequence[RunEvent],
    *,
    failed: bool = False,
) -> tuple[int, int, float]:
    """Compute (total_structured_turns, first_pass_turns, rate) from RunStore budget events."""
    total, first_pass, rate, _retried = analyze_schema_retries(events, failed=failed)
    return total, first_pass, rate


def score_delivery(
    case: DeliberativeEvalCase,
    *,
    spec: GoalSpec | None,
    design: DesignSpec | None,
    plan: TaskPlan | None,
    workspace_root: Path,
    workspace_read_only_intact: bool,
    gates_traversed: Sequence[str],
    events: Sequence[RunEvent],
    llm_calls: int,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int,
    reasoning_tokens: int,
    total_latency_s: float,
    failure_stage: str | None = None,
    topology: str = "modular_product",
) -> DeliveryAndStabilityMetrics:
    """Score deterministic DesignSpec/TaskPlan validation, schema first-pass rate, and overhead."""
    design_violations: list[str] = []
    if design is not None and spec is not None:
        design_violations = validate_design_spec(design, spec)
    elif design is None:
        design_violations = ["missing DesignSpec"]

    plan_violations: list[str] = []
    if plan is not None and spec is not None:
        plan_violations = validate_plan(
            plan,
            spec,
            design=design,
            workspace_root=workspace_root,
            topology=topology,
        )
    elif plan is None:
        plan_violations = ["missing TaskPlan"]

    design_ok = design is not None and not design_violations
    plan_ok = plan is not None and not plan_violations
    completed = (
        spec is not None
        and design_ok
        and plan_ok
        and failure_stage is None
        and "gate_plan" in gates_traversed
    )

    delivery_corpus = _design_corpus(design, plan, None)
    req_terms = case.rubric.required_design_terms
    req_terms_cov = (
        sum(1 for term in req_terms if term.strip().lower() in delivery_corpus) / len(req_terms)
        if req_terms
        else 1.0
    )

    turns_total, turns_first_pass, first_pass_rate, retried_actors = analyze_schema_retries(
        events, failed=failure_stage is not None
    )

    return DeliveryAndStabilityMetrics(
        completed_to_plan=completed,
        workspace_read_only_intact=workspace_read_only_intact,
        design_validation_passed=design_ok,
        design_violations=design_violations,
        plan_validation_passed=plan_ok,
        plan_violations=plan_violations,
        required_design_terms_coverage=round(req_terms_cov, 4),
        gates_traversed=list(gates_traversed),
        structured_turns_total=turns_total,
        structured_turns_first_pass=turns_first_pass,
        schema_first_pass_rate=first_pass_rate,
        retried_actors=retried_actors,
        llm_calls=llm_calls,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=cache_read_tokens,
        reasoning_tokens=reasoning_tokens,
        total_tokens=input_tokens + output_tokens,
        total_latency_s=round(total_latency_s, 3),
    )


def compute_composite_score(
    stage1: Stage1DeliberationMetrics,
    stage2: Stage2DeliberationMetrics,
    delivery: DeliveryAndStabilityMetrics,
) -> float:
    """Compute a variant-neutral composite blueprint quality score in ``[0.0, 1.0]``.

    Uses strictly common observables available to both ``deliberative_blueprint`` and
    ``product_blueprint`` so head-to-head comparisons do not bake in deliberation-only bonuses.
    """
    completion_component = (
        1.0 if (delivery.completed_to_plan and delivery.workspace_read_only_intact) else 0.0
    )
    score = (
        0.25 * completion_component
        + 0.25 * stage1.blind_spot_coverage
        + 0.15 * stage1.constraint_coverage
        + 0.20 * stage2.tradeoff_axis_coverage
        + 0.15 * delivery.required_design_terms_coverage
    )
    return round(min(1.0, max(0.0, score)), 4)


def run_blinded_pair_judge(
    case: DeliberativeEvalCase,
    *,
    deliberative_record: DeliberativeCaseRecord,
    product_record: DeliberativeCaseRecord,
    provider: LLMProvider,
) -> BlindedJudgePairVerdict:
    """Run a single-pass blinded pairwise LLM-as-judge over sanitized labels A/B."""
    flip = int(hashlib.sha256(case.case_id.encode("utf-8")).hexdigest(), 16) % 2 == 1
    mapping: dict[str, DeliberativeVariant] = (
        {"A": "product_blueprint", "B": "deliberative_blueprint"}
        if flip
        else {"A": "deliberative_blueprint", "B": "product_blueprint"}
    )
    rec_by_label = {
        label: (deliberative_record if variant == "deliberative_blueprint" else product_record)
        for label, variant in mapping.items()
    }

    system = (
        "You are an impartial software architecture reviewer grading two candidate "
        "read-only blueprints (A and B) for the same engineering request on one scale (0-10). "
        "Evaluate requirement blind-spot coverage, architectural tradeoff rigor, implementability, "
        "and proportionality (penalize unnecessary complexity on simple surgical tasks). "
        "Return strict JSON only: "
        '{"winner":"A|B|tie","score_a":0.0,"score_b":0.0,'
        '"extra_deliberation_justified":true,"rationale":"..."}'
    )
    user_payload = {
        "case_id": case.case_id,
        "scenario_kind": case.scenario_kind.value,
        "request": case.raw_goal,
        "constraints": case.initial_constraints,
        "rubric_anchors": [a.topic for a in case.rubric.stage1_blind_spot_anchors],
        "expected_tradeoffs": case.rubric.stage2_tradeoff_axes,
        "candidate_A": {
            "completed": rec_by_label["A"].delivery.completed_to_plan,
            "total_tokens": rec_by_label["A"].delivery.total_tokens,
            "latency_s": rec_by_label["A"].delivery.total_latency_s,
            "spec_excerpt": rec_by_label["A"].spec_excerpt,
            "design_excerpt": rec_by_label["A"].design_excerpt,
            "plan_task_count": rec_by_label["A"].plan_task_count,
        },
        "candidate_B": {
            "completed": rec_by_label["B"].delivery.completed_to_plan,
            "total_tokens": rec_by_label["B"].delivery.total_tokens,
            "latency_s": rec_by_label["B"].delivery.total_latency_s,
            "spec_excerpt": rec_by_label["B"].spec_excerpt,
            "design_excerpt": rec_by_label["B"].design_excerpt,
            "plan_task_count": rec_by_label["B"].plan_task_count,
        },
    }
    response = provider.complete(
        messages=[
            ChatMessage(role="system", content=system),
            ChatMessage(role="user", content=json.dumps(user_payload, ensure_ascii=False)),
        ],
        temperature=0.0,
    )
    raw = response.content.strip()
    start = raw.find("{")
    end = raw.rfind("}")
    parsed = json.loads(raw[start : end + 1] if start != -1 and end > start else raw)
    raw_winner = str(parsed.get("winner", "tie")).strip()
    winner: Any = mapping.get(raw_winner, "tie")
    score_a = float(parsed.get("score_a", 5.0))
    score_b = float(parsed.get("score_b", 5.0))
    delib_score = score_a if mapping["A"] == "deliberative_blueprint" else score_b
    prod_score = score_a if mapping["A"] == "product_blueprint" else score_b
    return BlindedJudgePairVerdict(
        case_id=case.case_id,
        winner=winner,
        deliberative_score=max(0.0, min(10.0, delib_score)),
        product_score=max(0.0, min(10.0, prod_score)),
        deliberation_justified=bool(parsed.get("extra_deliberation_justified", True)),
        rationale=str(parsed.get("rationale") or "No rationale provided."),
        label_mapping=mapping,
    )


def _mean(values: Sequence[float]) -> float:
    return round(sum(values) / len(values), 4) if values else 0.0


def aggregate_variant_scorecard(
    variant: DeliberativeVariant, records: Sequence[DeliberativeCaseRecord]
) -> VariantAggregateScorecard:
    """Aggregate all case records belonging to one workflow variant."""
    subset = [rec for rec in records if rec.variant == variant]
    n = len(subset)
    completed = sum(1 for rec in subset if rec.delivery.completed_to_plan)
    return VariantAggregateScorecard(
        variant=variant,
        total_runs=n,
        completed_runs=completed,
        completion_rate=round(completed / n, 4) if n else 0.0,
        read_only_intact_rate=_mean(
            [1.0 if rec.delivery.workspace_read_only_intact else 0.0 for rec in subset]
        ),
        mean_stage1_blind_spot_coverage=_mean(
            [rec.stage1.blind_spot_coverage for rec in subset]
        ),
        mean_stage1_constraint_coverage=_mean(
            [rec.stage1.constraint_coverage for rec in subset]
        ),
        mean_stage1_perspective_count=_mean(
            [float(rec.stage1.perspective_count) for rec in subset]
        ),
        mean_stage2_route_diversity=_mean(
            [rec.stage2.route_diversity_score for rec in subset]
        ),
        mean_stage2_rebuttal_effectiveness=_mean(
            [rec.stage2.rebuttal_effectiveness_rate for rec in subset]
        ),
        mean_stage2_dissent_preservation=_mean(
            [rec.stage2.dissent_preservation_rate for rec in subset]
        ),
        mean_stage2_dissent_disposition_accuracy=_mean(
            [rec.stage2.dissent_disposition_accuracy for rec in subset]
        ),
        mean_stage2_tradeoff_coverage=_mean(
            [rec.stage2.tradeoff_axis_coverage for rec in subset]
        ),
        mean_design_terms_coverage=_mean(
            [rec.delivery.required_design_terms_coverage for rec in subset]
        ),
        mean_schema_first_pass_rate=_mean(
            [rec.delivery.schema_first_pass_rate for rec in subset]
        ),
        mean_composite_score=_mean([rec.composite_score for rec in subset]),
        mean_total_tokens=round(_mean([float(rec.delivery.total_tokens) for rec in subset]), 1),
        mean_latency_s=round(_mean([rec.delivery.total_latency_s for rec in subset]), 3),
        mean_llm_calls=round(_mean([float(rec.delivery.llm_calls) for rec in subset]), 2),
    )


def extract_top_bottlenecks(
    records: Sequence[DeliberativeCaseRecord], *, limit: int = 8
) -> list[BottleneckTraceEntry]:
    """Extract highest-signal failures, schema retries, and latency bottlenecks."""
    entries: list[BottleneckTraceEntry] = []
    for rec in records:
        if rec.failure_stage or rec.error:
            entries.append(
                BottleneckTraceEntry(
                    case_id=rec.case_id,
                    variant=rec.variant,
                    kind="failure",
                    segment=rec.failure_stage or "unknown",
                    elapsed_s=rec.delivery.total_latency_s,
                    total_tokens=rec.delivery.total_tokens,
                    detail=(rec.error or "paused/blocked")[:240],
                )
            )
        if rec.delivery.structured_turns_total > rec.delivery.structured_turns_first_pass:
            timings_by_seg = {t.segment: t for t in rec.stage_timings}
            if rec.delivery.retried_actors:
                actors_by_seg: dict[str, list[str]] = {}
                for actor in rec.delivery.retried_actors:
                    seg = _actor_to_segment(actor)
                    actors_by_seg.setdefault(seg, []).append(actor)
                for seg, seg_actors in actors_by_seg.items():
                    seg_slice = timings_by_seg.get(seg)
                    seg_elapsed = round(seg_slice.elapsed_s, 3) if seg_slice else 0.0
                    seg_tokens = (
                        seg_slice.input_tokens + seg_slice.output_tokens if seg_slice else 0
                    )
                    actor_list = ", ".join(seg_actors)
                    entries.append(
                        BottleneckTraceEntry(
                            case_id=rec.case_id,
                            variant=rec.variant,
                            kind="schema_retry",
                            segment=seg,
                            elapsed_s=seg_elapsed,
                            total_tokens=seg_tokens,
                            detail=(
                                f"retried actors=[{actor_list}] "
                                f"(first-pass={rec.delivery.schema_first_pass_rate:.0%})"
                            ),
                        )
                    )
            else:
                retries = (
                    rec.delivery.structured_turns_total - rec.delivery.structured_turns_first_pass
                )
                entries.append(
                    BottleneckTraceEntry(
                        case_id=rec.case_id,
                        variant=rec.variant,
                        kind="schema_retry",
                        segment="unattributed_structured_turns",
                        elapsed_s=0.0,
                        total_tokens=0,
                        detail=(
                            f"{retries}/{rec.delivery.structured_turns_total} structured turns "
                            f"required retry (first-pass={rec.delivery.schema_first_pass_rate:.0%})"
                        ),
                    )
                )
        if rec.stage_timings:
            slowest: StageTimingSlice = max(rec.stage_timings, key=lambda item: item.elapsed_s)
            slowest_tok = slowest.input_tokens + slowest.output_tokens
            entries.append(
                BottleneckTraceEntry(
                    case_id=rec.case_id,
                    variant=rec.variant,
                    kind="latency_bottleneck",
                    segment=slowest.segment,
                    elapsed_s=round(slowest.elapsed_s, 3),
                    total_tokens=slowest_tok,
                    detail=(
                        f"slowest segment={slowest.segment} ({slowest.elapsed_s:.2f}s, "
                        f"{slowest.llm_calls} calls, {slowest_tok} tok)"
                    ),
                )
            )

    priority = {"failure": 0, "schema_retry": 1, "latency_bottleneck": 2}
    entries.sort(key=lambda item: (priority[item.kind], -item.elapsed_s, -item.total_tokens))
    return entries[:limit]


def build_suite_report(
    *,
    dataset: str,
    mode: Any,
    provider_model: str,
    driver_spec: str,
    command: str,
    cases: Sequence[DeliberativeEvalCase],
    variants: Sequence[DeliberativeVariant],
    trials: int,
    records: Sequence[DeliberativeCaseRecord],
    judge_verdicts: Sequence[BlindedJudgePairVerdict] = (),
) -> DeliberativeSuiteReport:
    """Assemble aggregated variant scorecards, scenario deltas, and bottleneck traces."""
    by_variant: dict[str, VariantAggregateScorecard] = {
        variant: aggregate_variant_scorecard(variant, records) for variant in variants
    }

    by_kind: list[ScenarioKindComparison] = []
    for kind in DeliberativeScenarioKind:
        kind_cases = [c for c in cases if c.scenario_kind == kind]
        if not kind_cases:
            continue
        delib_recs = [
            r for r in records if r.scenario_kind == kind and r.variant == "deliberative_blueprint"
        ]
        prod_recs = [
            r for r in records if r.scenario_kind == kind and r.variant == "product_blueprint"
        ]
        d_s1 = _mean([r.stage1.blind_spot_coverage for r in delib_recs])
        p_s1 = _mean([r.stage1.blind_spot_coverage for r in prod_recs])
        d_tr = _mean([r.stage2.tradeoff_axis_coverage for r in delib_recs])
        p_tr = _mean([r.stage2.tradeoff_axis_coverage for r in prod_recs])
        d_dt = _mean([r.delivery.required_design_terms_coverage for r in delib_recs])
        p_dt = _mean([r.delivery.required_design_terms_coverage for r in prod_recs])
        d_cp = _mean([r.composite_score for r in delib_recs])
        p_cp = _mean([r.composite_score for r in prod_recs])
        d_tok = _mean([float(r.delivery.total_tokens) for r in delib_recs])
        p_tok = _mean([float(r.delivery.total_tokens) for r in prod_recs])
        d_lat = _mean([r.delivery.total_latency_s for r in delib_recs])
        p_lat = _mean([r.delivery.total_latency_s for r in prod_recs])
        by_kind.append(
            ScenarioKindComparison(
                scenario_kind=kind,
                expected_deliberation_fit=kind_cases[0].expected_deliberation_fit,
                case_count=len(kind_cases),
                triangulation_delta=round(d_s1 - p_s1, 4),
                tradeoff_coverage_delta=round(d_tr - p_tr, 4),
                design_terms_delta=round(d_dt - p_dt, 4),
                composite_score_delta=round(d_cp - p_cp, 4),
                token_overhead_ratio=round(d_tok / p_tok, 2) if p_tok > 0 else None,
                latency_overhead_ratio=round(d_lat / p_lat, 2) if p_lat > 0 else None,
                deliberative_completion_rate=_mean(
                    [1.0 if r.delivery.completed_to_plan else 0.0 for r in delib_recs]
                ),
                product_completion_rate=_mean(
                    [1.0 if r.delivery.completed_to_plan else 0.0 for r in prod_recs]
                ),
            )
        )

    delib_agg = by_variant.get("deliberative_blueprint")
    prod_agg = by_variant.get("product_blueprint")
    overall_tri_delta = (
        round(
            delib_agg.mean_stage1_blind_spot_coverage - prod_agg.mean_stage1_blind_spot_coverage,
            4,
        )
        if delib_agg and prod_agg
        else 0.0
    )
    overall_tok_ratio = (
        round(delib_agg.mean_total_tokens / prod_agg.mean_total_tokens, 2)
        if delib_agg and prod_agg and prod_agg.mean_total_tokens > 0
        else None
    )
    overall_lat_ratio = (
        round(delib_agg.mean_latency_s / prod_agg.mean_latency_s, 2)
        if delib_agg and prod_agg and prod_agg.mean_latency_s > 0
        else None
    )

    return DeliberativeSuiteReport(
        dataset=dataset,
        mode=mode,
        provider_model=provider_model,
        driver_spec=driver_spec,
        command=command,
        case_ids=[c.case_id for c in cases],
        variants=list(variants),
        trials=trials,
        by_variant=by_variant,
        by_scenario_kind=by_kind,
        overall_triangulation_delta=overall_tri_delta,
        overall_token_overhead_ratio=overall_tok_ratio,
        overall_latency_overhead_ratio=overall_lat_ratio,
        top_bottlenecks=extract_top_bottlenecks(records),
        judge_verdicts=list(judge_verdicts),
        records=list(records),
    )


def render_markdown_report(report: DeliberativeSuiteReport) -> str:
    """Render a concise, auditable Markdown comparison report."""
    case_list_str = ", ".join(report.case_ids)
    model_str = report.provider_model or "n/a"
    driver_str = report.driver_spec or "n/a"
    cmd_line = (
        f"- **Command**: `{report.command}`"
        if report.command
        else "- **Command**: `(programmatic)`"
    )
    lines: list[str] = [
        "# Deliberative Blueprint vs Product Blueprint — Baseline Evaluation Report",
        "",
        "## Run Metadata",
        "",
        f"- **Dataset**: `{report.dataset}` ({len(report.case_ids)} cases: `{case_list_str}`)",
        f"- **Mode**: `{report.mode}`",
        f"- **Model / Driver**: `{model_str}` / `{driver_str}`",
        f"- **Trials per (case, variant)**: `{report.trials}`",
        cmd_line,
        "",
        "## Head-to-Head Variant Scorecard",
        "",
        "| Metric | `deliberative_blueprint` | `product_blueprint` | Delta / Ratio |",
        "| --- | ---: | ---: | ---: |",
    ]
    d = report.by_variant.get("deliberative_blueprint")
    p = report.by_variant.get("product_blueprint")

    def _fmt_pct(val: float | None) -> str:
        return f"{val:.1%}" if val is not None else "n/a"

    def _fmt_delta_pct(a: float | None, b: float | None) -> str:
        if a is None or b is None:
            return "n/a"
        return f"{(a - b):+.1%}"

    def _fmt_ratio(a: float | None, b: float | None) -> str:
        if a is None or b is None or b <= 0:
            return "n/a"
        return f"{(a / b):.2f}x"

    rows: list[tuple[str, str, str, str]] = [
        (
            "End-to-End Completion (to approved TaskPlan)",
            _fmt_pct(d.completion_rate if d else None),
            _fmt_pct(p.completion_rate if p else None),
            _fmt_delta_pct(d.completion_rate if d else None, p.completion_rate if p else None),
        ),
        (
            "Workspace Read-Only Intact Rate",
            _fmt_pct(d.read_only_intact_rate if d else None),
            _fmt_pct(p.read_only_intact_rate if p else None),
            _fmt_delta_pct(
                d.read_only_intact_rate if d else None, p.read_only_intact_rate if p else None
            ),
        ),
        (
            "Stage 1 Blind-Spot Coverage (Triangulation)",
            _fmt_pct(d.mean_stage1_blind_spot_coverage if d else None),
            _fmt_pct(p.mean_stage1_blind_spot_coverage if p else None),
            _fmt_delta_pct(
                d.mean_stage1_blind_spot_coverage if d else None,
                p.mean_stage1_blind_spot_coverage if p else None,
            ),
        ),
        (
            "Stage 1 Constraint Retention",
            _fmt_pct(d.mean_stage1_constraint_coverage if d else None),
            _fmt_pct(p.mean_stage1_constraint_coverage if p else None),
            _fmt_delta_pct(
                d.mean_stage1_constraint_coverage if d else None,
                p.mean_stage1_constraint_coverage if p else None,
            ),
        ),
        (
            "Stage 1 Mean Perspectives (0-3)",
            f"{d.mean_stage1_perspective_count:.2f}" if d else "n/a",
            f"{p.mean_stage1_perspective_count:.2f}" if p else "n/a",
            (
                f"{(d.mean_stage1_perspective_count - p.mean_stage1_perspective_count):+.2f}"
                if d and p
                else "n/a"
            ),
        ),
        (
            "Stage 2 Route Diversity Score",
            _fmt_pct(d.mean_stage2_route_diversity if d else None),
            _fmt_pct(p.mean_stage2_route_diversity if p else None),
            "delib-only",
        ),
        (
            "Stage 2 R2-R3 Rebuttal Effectiveness",
            _fmt_pct(d.mean_stage2_rebuttal_effectiveness if d else None),
            _fmt_pct(p.mean_stage2_rebuttal_effectiveness if p else None),
            "delib-only",
        ),
        (
            "Stage 2 Dissent Preservation",
            _fmt_pct(d.mean_stage2_dissent_preservation if d else None),
            _fmt_pct(p.mean_stage2_dissent_preservation if p else None),
            "delib-only",
        ),
        (
            "Stage 2 Dissent Disposition Accuracy",
            _fmt_pct(d.mean_stage2_dissent_disposition_accuracy if d else None),
            _fmt_pct(p.mean_stage2_dissent_disposition_accuracy if p else None),
            "delib-only",
        ),
        (
            "Stage 2 Tradeoff Axis Coverage",
            _fmt_pct(d.mean_stage2_tradeoff_coverage if d else None),
            _fmt_pct(p.mean_stage2_tradeoff_coverage if p else None),
            _fmt_delta_pct(
                d.mean_stage2_tradeoff_coverage if d else None,
                p.mean_stage2_tradeoff_coverage if p else None,
            ),
        ),
        (
            "Required Design Terms Coverage",
            _fmt_pct(d.mean_design_terms_coverage if d else None),
            _fmt_pct(p.mean_design_terms_coverage if p else None),
            _fmt_delta_pct(
                d.mean_design_terms_coverage if d else None,
                p.mean_design_terms_coverage if p else None,
            ),
        ),
        (
            "Schema First-Pass Rate",
            _fmt_pct(d.mean_schema_first_pass_rate if d else None),
            _fmt_pct(p.mean_schema_first_pass_rate if p else None),
            _fmt_delta_pct(
                d.mean_schema_first_pass_rate if d else None,
                p.mean_schema_first_pass_rate if p else None,
            ),
        ),
        (
            "Variant-Neutral Composite Score",
            _fmt_pct(d.mean_composite_score if d else None),
            _fmt_pct(p.mean_composite_score if p else None),
            _fmt_delta_pct(
                d.mean_composite_score if d else None, p.mean_composite_score if p else None
            ),
        ),
        (
            "Mean Total Tokens",
            f"{d.mean_total_tokens:,.0f}" if d else "n/a",
            f"{p.mean_total_tokens:,.0f}" if p else "n/a",
            _fmt_ratio(d.mean_total_tokens if d else None, p.mean_total_tokens if p else None),
        ),
        (
            "Mean End-to-End Latency (s)",
            f"{d.mean_latency_s:.2f}s" if d else "n/a",
            f"{p.mean_latency_s:.2f}s" if p else "n/a",
            _fmt_ratio(d.mean_latency_s if d else None, p.mean_latency_s if p else None),
        ),
        (
            "Mean LLM Calls",
            f"{d.mean_llm_calls:.1f}" if d else "n/a",
            f"{p.mean_llm_calls:.1f}" if p else "n/a",
            _fmt_ratio(d.mean_llm_calls if d else None, p.mean_llm_calls if p else None),
        ),
    ]
    for metric, dv, pv, delta in rows:
        lines.append(f"| {metric} | {dv} | {pv} | {delta} |")

    if report.by_scenario_kind:
        kind_header = (
            "| Scenario Kind | Expected Fit | Cases | Triangulation Delta | "
            "Tradeoff Delta | Composite Delta | Token Ratio | Latency Ratio |"
        )
        lines.extend(
            [
                "",
                "## Scenario-Kind Breakdown (Deliberative minus Product)",
                "",
                kind_header,
                "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for row in report.by_scenario_kind:
            tok_r = f"{row.token_overhead_ratio:.2f}x" if row.token_overhead_ratio else "n/a"
            lat_r = f"{row.latency_overhead_ratio:.2f}x" if row.latency_overhead_ratio else "n/a"
            fit = row.expected_deliberation_fit
            lines.append(
                f"| `{row.scenario_kind.value}` | `{fit}` | {row.case_count} | "
                f"{row.triangulation_delta:+.1%} | {row.tradeoff_coverage_delta:+.1%} | "
                f"{row.composite_score_delta:+.1%} | {tok_r} | {lat_r} |"
            )

    case_header = (
        "| Case | Variant | Done | S1 BlindSpot | S2 Diversity | Rebuttal | "
        "Dissent Acc | Schema 1st | Composite | Tokens | Latency | Bottleneck / Failure |"
    )
    lines.extend(
        [
            "",
            "## Per-Case Results",
            "",
            case_header,
            "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
        ]
    )

    def _cell(text: str, *, limit: int = 160) -> str:
        compact = " ".join(text.replace("|", "\\|").split())
        return compact[:limit]

    for rec in report.records:
        note = (
            _cell(f"FAIL@{rec.failure_stage}: {rec.error or ''}", limit=80)
            if rec.failure_stage
            else _cell(rec.bottleneck_segment or "-", limit=80)
        )
        done_str = "yes" if rec.delivery.completed_to_plan else "no"
        dissent_acc = rec.stage2.dissent_disposition_accuracy
        lines.append(
            f"| `{rec.case_id}` | `{rec.variant}` | {done_str} | "
            f"{rec.stage1.blind_spot_coverage:.0%} | {rec.stage2.route_diversity_score:.0%} | "
            f"{rec.stage2.rebuttal_effectiveness_rate:.0%} | {dissent_acc:.0%} | "
            f"{rec.delivery.schema_first_pass_rate:.0%} | {rec.composite_score:.0%} | "
            f"{rec.delivery.total_tokens:,} | {rec.delivery.total_latency_s:.2f}s | {note} |"
        )

    if report.top_bottlenecks:
        lines.extend(
            [
                "",
                "## Top Failure & Latency Bottleneck Traces (Optimize Guidance)",
                "",
                "| Kind | Case | Variant | Segment | Elapsed | Tokens | Detail |",
                "| --- | --- | --- | --- | ---: | ---: | --- |",
            ]
        )
        for item in report.top_bottlenecks:
            lines.append(
                f"| `{item.kind}` | `{item.case_id}` | `{item.variant}` | `{item.segment}` | "
                f"{item.elapsed_s:.2f}s | {item.total_tokens:,} | {_cell(item.detail)} |"
            )

    if report.judge_verdicts:
        lines.extend(
            [
                "",
                "## Blinded Pairwise LLM-as-Judge Verdicts",
                "",
                "| Case | Winner | Deliberative | Product | Justified | Rationale |",
                "| --- | --- | ---: | ---: | --- | --- |",
            ]
        )
        for verdict in report.judge_verdicts:
            just_str = "yes" if verdict.deliberation_justified else "no"
            lines.append(
                f"| `{verdict.case_id}` | `{verdict.winner}` | {verdict.deliberative_score:.1f} | "
                f"{verdict.product_score:.1f} | {just_str} | "
                f"{_cell(verdict.rationale, limit=120)} |"
            )

    return "\n".join(lines) + "\n"


def write_suite_artifacts(report: DeliberativeSuiteReport, output_dir: Path) -> tuple[Path, Path]:
    """Write ``summary.json`` and ``summary.md`` to ``output_dir``."""
    output_dir.mkdir(parents=True, exist_ok=True)
    json_path = output_dir / "summary.json"
    md_path = output_dir / "summary.md"
    json_path.write_text(
        json.dumps(report.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    md_path.write_text(render_markdown_report(report), encoding="utf-8")
    return json_path, md_path
