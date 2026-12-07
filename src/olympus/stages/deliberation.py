"""Stage 2 (Design Deliberation): read-only R0-R3 route exploration, challenge, and local repair."""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Literal

from pydantic import Field

from olympus.core.contracts import (
    ApprovalTarget,
    ChallengeItem,
    CritiqueSeverity,
    DeliberationReview,
    DeliverableKind,
    DirectionDecision,
    DissentDispositionRecord,
    GoalSpec,
    OptionRevision,
    RepoContextBrief,
    RouteOption,
    RunStatus,
    SpecStatus,
    StrictModel,
    detect_near_duplicate_routes,
    new_id,
    pending_blocking_challenge_ids,
    validate_revision_answers,
)
from olympus.core.store import RunStore
from olympus.harness.driver import (
    AgentDriver,
    DriverRegistry,
    ExecutionDriversConfig,
    ModelProviderFactory,
    default_driver_factories,
    resolve_driver_spec,
)
from olympus.harness.structured import run_structured_turn
from olympus.providers.base import LLMProvider
from olympus.stages.common import default_artifacts_root, format_workspace_inventory
from olympus.stages.design import DesignStage
from olympus.tools.aci import WorkspaceToolkit

RouteAxis = Literal["minimal_diff", "clean_seam", "failure_first"]
DeliberationTier = Literal["surgical", "focused", "full"]
DEFAULT_ROUTE_AXES: tuple[RouteAxis, ...] = ("minimal_diff", "clean_seam", "failure_first")

_BRIEF_STEP_CAP = 5
_PROPOSER_STEP_CAP = 2
_CHALLENGER_STEP_CAP = 6
_REVISER_STEP_CAP = 2

_MAX_CHALLENGES_PER_OPTION = 2
_MAX_TOTAL_CHALLENGES = 6
_MAX_BLOCKING_PER_OPTION = 1
_MAX_DIVERGENCES = 4

_TEST_PATH_RE = re.compile(
    r"(?:^|/)(?:tests?|__tests__|spec)/|(?:^|/)(?:test_[^/]+|[^/]+_test\.[^/]+)$",
    re.IGNORECASE,
)
_METADATA_PATH_RE = re.compile(
    r"(?:^|/)(?:__init__\.py|pyproject\.toml|setup\.(?:py|cfg)|"
    r"package\.json|readme(?:\.[^/]+)?|Makefile)$",
    re.IGNORECASE,
)
_ARCH_COMPLEXITY_RE = re.compile(
    r"\b(?:"
    r"rfc|architect\w*|modular|subsystems?|microservices?|services?|pipelines?|workflows?|"
    r"concurren\w*|multi-?process|multiprocess|threads?|locks?|leases?|deadlocks?|race|"
    r"sqlite|database|db|postgres|mysql|redis|persist\w*|migrations?|schemas?|transactions?|"
    r"cach\w*|invalidat\w*|stream\w*|webhooks?|queues?|brokers?|schedul\w*|workers?|"
    r"retr(?:y|ies)|dead-?letter|idempoten\w*|quotas?|meter\w*|rate-?limit\w*|audit\w*|"
    r"crash\s+recover\w*|failover|rollback|backpressure|shard\w*|replicat\w*|tenants?|"
    r"notifications?|channels?|state\s+machine|outbox"
    r")\b",
    re.IGNORECASE,
)
_FOCUSED_EXCLUDE_RE = re.compile(
    r"\b(?:rfc|architect\w*|modular|services?|workflows?|pipelines?|multi-?process|tenants?)\b",
    re.IGNORECASE,
)

_AXIS_DIRECTIVES: dict[str, str] = {
    "minimal_diff": "Minimize changed surface area and reuse existing interfaces/paths.",
    "clean_seam": "Establish clear module boundaries and contracts even if seams shift.",
    "failure_first": (
        "Prioritize failure recovery, idempotency, concurrency guards, and rollback while keeping "
        "transactional state transitions cohesive in minimal deep modules (avoid splitting a "
        "single database/transaction core across unnecessary layers)."
    ),
    "custom": "Follow the human-supplied custom constraint strictly without diluting it.",
}
_BRIEF_PROMPT = (
    "Inspect the repository strictly read-only to produce a concise, high-signal RepoContextBrief "
    "JSON summarizing relevant paths, exact public function/class seams, key line numbers, and "
    "existing storage/concurrency/compatibility constraints so downstream proposers need no extra "
    "repository scans."
)
_PROPOSER_PROMPT = (
    "You are an independent read-only architecture proposer in Stage 2 deliberation. "
    "Design ONE distinct, cohesive RouteOption bound strictly to the assigned constraint_axis "
    "directly from the provided RepoContextBrief and frozen GoalSpec (do NOT call tools). "
    "Prefer 1-2 deep cohesive modules over speculative horizontal splits. "
    "Do not reference other routes or invent champion recommendations. Output RouteOption JSON."
)
_CHALLENGER_PROMPT = (
    "You are a cold-start read-only challenger reviewing Stage 2 RouteOption proposals. "
    "Verify factual premises and identify ONLY high-signal risks or divergences. Rules: "
    "(1) kind='fact_verification' requires workspace-relative path:line evidence_refs; "
    "(2) kind='risk' requires non-empty affected_premise; "
    "(3) NEVER score, rank, vote for a winner, or merge multiple options; "
    "(4) Stay strictly within the challenge budget in the prompt—merge related issues by root "
    "cause instead of listing fine-grained nits, use severity='blocking' ONLY for hard "
    "correctness, safety, or contract violations, and return an empty challenges list if a "
    "route has no material flaw."
)
_REVISER_PROMPT = (
    "Revise ONLY your own Stage 2 RouteOption against the targeted challenges. "
    "Respond to each ChallengeItem with decision='revised' (concrete structural updates to "
    "target_paths/key_seams/assumptions plus diff_summary) or decision='accepted_tradeoff' "
    "(explicit claimed_tradeoff), or set invalidated=true with invalidated_reason. "
    "Keep the route cohesive: prefer decision='accepted_tradeoff' with a clear cost statement "
    "over splitting a single-transaction core into extra modules or wrappers just to appease "
    "a warning. Output only one OptionRevision JSON object."
)


def _is_metadata_path(path: str) -> bool:
    normalized = path.strip().replace("\\", "/").lstrip("./")
    return bool(_METADATA_PATH_RE.search(normalized))


def _is_non_logic_path(path: str) -> bool:
    normalized = path.strip().replace("\\", "/").lstrip("./")
    return bool(_TEST_PATH_RE.search(normalized) or _METADATA_PATH_RE.search(normalized))


def classify_deliberation_tier(
    spec: GoalSpec,
    brief: RepoContextBrief,
) -> tuple[DeliberationTier, tuple[RouteAxis, ...], str]:
    """Deterministically classify Stage 2 deliberation breadth from frozen GoalSpec + R0 brief."""
    unique_paths = list(
        dict.fromkeys(
            p.strip().replace("\\", "/").lstrip("./")
            for p in brief.relevant_paths
            if p.strip()
        )
    )
    non_meta_paths = [p for p in unique_paths if not _is_metadata_path(p)]
    core_code_paths = [p for p in non_meta_paths if not _is_non_logic_path(p)]
    has_blocking_notes = spec.status != SpecStatus.CONFIRMED and any(
        note.severity == CritiqueSeverity.BLOCKING and not note.resolved
        for note in spec.minority_notes
    )
    unresolved_ambiguities = [
        amb for amb in spec.open_ambiguities if not (amb.answer or "").strip()
    ]
    corpus = " ".join(
        [
            spec.goal,
            brief.summary,
            *(req.description for req in spec.requirements),
            *(
                f"{crit.condition} {crit.outcome}"
                for req in spec.requirements
                for crit in req.ears_criteria
            ),
        ]
    )
    narrow_kind = spec.deliverable_kind in {DeliverableKind.LIBRARY, DeliverableKind.CLI}
    narrow_surface = (
        len(core_code_paths) <= 1
        and len(non_meta_paths) <= 2
        and len(unique_paths) <= 4
        and len(unresolved_ambiguities) == 0
        and not has_blocking_notes
    )
    if (
        narrow_kind
        and narrow_surface
        and len(spec.requirements) <= 2
        and len(brief.key_seams) <= 2
        and len(spec.test_seams) <= 2
        and not _ARCH_COMPLEXITY_RE.search(corpus)
    ):
        return (
            "surgical",
            ("minimal_diff",),
            "single-file surgical scope without architectural tradeoff signals",
        )
    if (
        narrow_kind
        and narrow_surface
        and len(spec.requirements) <= 2
        and not _FOCUSED_EXCLUDE_RE.search(corpus)
    ):
        return (
            "focused",
            ("minimal_diff", "failure_first"),
            "narrow local library/CLI scope with single reliability axis",
        )
    return (
        "full",
        DEFAULT_ROUTE_AXES,
        "multi-axis architectural or ambiguous product scope",
    )


def _stage_step_budget(max_steps: int, cap: int) -> int:
    return min(max(1, max_steps), cap)


class DirectionBlockedError(ValueError):
    """Raised when unresolved blocking dissent or an invalidated route blocks selection."""


class DesignDeliberationState(StrictModel):
    """Persisted Stage 2 deliberation snapshot under runs/<run_id>/deliberation-design.json."""

    run_id: str = Field(min_length=1)
    spec_id: str = Field(min_length=1)
    spec_hash: str = Field(min_length=1)
    repo_brief: RepoContextBrief
    options: list[RouteOption] = Field(default_factory=list)
    revisions: dict[str, list[OptionRevision]] = Field(default_factory=dict)
    review: DeliberationReview = Field(default_factory=DeliberationReview)
    round_index: int = Field(default=0, ge=0)
    decision: DirectionDecision | None = None


def _apply_near_duplicate_warnings(options: Sequence[RouteOption]) -> list[RouteOption]:
    peers: dict[str, list[str]] = {}
    for left, right in detect_near_duplicate_routes(options):
        peers.setdefault(left, []).append(right)
        peers.setdefault(right, []).append(left)
    return [
        opt.model_copy(
            update={
                "near_duplicate_warning": (
                    f"Near-duplicate paths/seams with {', '.join(matches)}"
                    if (matches := peers.get(opt.option_id))
                    else None
                )
            }
        )
        for opt in options
    ]


def _apply_revision_to_option(option: RouteOption, revision: OptionRevision) -> RouteOption:
    return option.model_copy(
        update={
            "target_paths": list(revision.target_paths),
            "key_seams": list(revision.key_seams),
            "assumptions": list(revision.assumptions),
            "tradeoffs": list(revision.tradeoffs),
            "invalidated": revision.invalidated,
            "invalidated_reason": revision.invalidated_reason,
            "revision_index": revision.revision_index,
        }
    )


def _apply_dispositions(
    challenges: Sequence[ChallengeItem],
    dispositions: Sequence[DissentDispositionRecord],
) -> list[ChallengeItem]:
    if not dispositions:
        return list(challenges)
    by_id = {rec.challenge_id: rec for rec in dispositions}
    if unknown := sorted(set(by_id) - {ch.challenge_id for ch in challenges}):
        raise ValueError(f"Unknown challenge_id(s): {', '.join(unknown)}")
    return [
        (
            ch.model_copy(
                update={
                    "disposition": rec.disposition,
                    "resolved": True,
                    "resolution_note": rec.reason,
                }
            )
            if (rec := by_id.get(ch.challenge_id)) is not None
            else ch
        )
        for ch in challenges
    ]


def _resolve_target_option_id(state: DesignDeliberationState, target_id: str | None) -> str:
    if not state.options:
        raise ValueError("No route options available to repair.")
    if target_id is None:
        if len(state.options) == 1:
            return state.options[0].option_id
        raise ValueError("target_id is required when multiple route options exist.")
    for opt in state.options:
        if opt.option_id == target_id:
            return opt.option_id
    for ch in state.review.challenges:
        if ch.challenge_id == target_id:
            return ch.target_option_id
    raise ValueError(f"Unknown Stage 2 repair target_id: {target_id!r}")


class DeliberationStage:
    """Read-only Stage 2 architecture deliberation and local targeted repair coordinator."""

    def __init__(
        self,
        store: RunStore,
        provider: LLMProvider,
        workspace_root: Path | str,
        artifacts_root: Path | None = None,
        *,
        execution_drivers: ExecutionDriversConfig | None = None,
        driver_registry: DriverRegistry | None = None,
        model_provider: ModelProviderFactory | None = None,
    ) -> None:
        self.store = store
        self.provider = provider
        self.workspace_root = Path(workspace_root).resolve()
        self.execution_drivers = execution_drivers or ExecutionDriversConfig.resolve()
        self.driver_registry = driver_registry
        self.model_provider = model_provider
        self.artifacts_root = (
            artifacts_root
            if artifacts_root is not None
            else default_artifacts_root(store, self.workspace_root)
        )

    def state_path(self, run_id: str) -> Path:
        return self.artifacts_root / run_id / "deliberation-design.json"

    def _trace(self, run_id: str, name: str) -> Path:
        return self.artifacts_root / run_id / "traces" / f"{name}.jsonl"

    def load_state(self, run_id: str) -> DesignDeliberationState | None:
        path = self.state_path(run_id)
        if not path.is_file():
            return None
        return DesignDeliberationState.model_validate_json(path.read_text(encoding="utf-8"))

    def _write_state(self, state: DesignDeliberationState) -> None:
        path = self.state_path(state.run_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(state.model_dump(mode="json"), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def _require_confirmed_spec(self, run_id: str) -> GoalSpec:
        snap = self.store.get_run(run_id)
        if snap["status"] == RunStatus.CANCELLED:
            raise ValueError(f"Run {run_id} is cancelled.")
        spec: GoalSpec | None = snap["spec"]
        if spec is None:
            raise ValueError(f"Run {run_id} has no GoalSpec; complete Stage 1 first.")
        approved = self.store.is_approved(
            run_id=run_id,
            target=ApprovalTarget.GOAL_SPEC,
            target_id=spec.spec_id,
            target_hash=spec.content_hash,
        )
        if not approved and spec.status != SpecStatus.CONFIRMED:
            raise ValueError(f"GoalSpec {spec.spec_id} must be confirmed before Stage 2.")
        return spec

    def _require_state(self, run_id: str) -> DesignDeliberationState:
        state = self.load_state(run_id)
        if state is None:
            raise ValueError(f"Run {run_id} has no Stage 2 deliberation state.")
        return state

    def _resolve_role_driver(
        self,
        *,
        run_id: str,
        role_candidates: Sequence[str],
        default_kind: Literal["stage", "reviewer"] = "stage",
    ) -> tuple[AgentDriver, str | None, str]:
        base = self.execution_drivers
        chosen = next(
            (base.resolve_driver_for_role(r) for r in role_candidates if r in base.role_drivers),
            base.reviewer_driver
            if default_kind == "reviewer" and base.reviewer_driver != "auto"
            else base.stage_driver,
        )
        settings = base.model_copy(update={"stage_driver": chosen})
        spec = resolve_driver_spec(settings.stage_driver, provider=self.provider)
        factories = default_driver_factories(
            store=self.store,
            run_id=run_id,
            provider=self.provider,
            execution_drivers=settings,
            model_provider=self.model_provider,
        )
        driver, model = (
            (self.driver_registry or DriverRegistry()).with_factories(factories).resolve(spec)
        )
        return driver, model, model or str(getattr(self.provider, "model", "") or chosen)

    def _emit(
        self,
        run_id: str,
        event_type: str,
        payload: dict[str, Any],
        *,
        actor: str = "deliberation",
        stage: str = "design_deliberation",
        expected_revision: int | None = None,
    ) -> None:
        self.store.append_event(
            run_id=run_id,
            stage=stage,
            event_type=event_type,
            actor=actor,
            payload=payload,
            expected_state_revision=expected_revision,
        )

    def _emit_option_event(
        self,
        run_id: str,
        option: RouteOption,
        model_name: str,
        *,
        revision: OptionRevision | None = None,
        expected_revision: int | None = None,
    ) -> None:
        payload: dict[str, Any] = {
            "option_id": option.option_id,
            "revision_index": (
                revision.revision_index if revision is not None else option.revision_index
            ),
            "constraint_axis": option.constraint_axis,
            "model": model_name,
            "diff_summary": (
                revision.summary if revision is not None and revision.summary else option.summary
            ),
            "option": option.model_dump(mode="json"),
        }
        if revision is not None:
            payload["revision"] = revision.model_dump(mode="json")
        event_name = "deliberation.option_revised" if revision else "deliberation.option_submitted"
        self._emit(
            run_id,
            event_name,
            payload,
            actor="deliberation:proposer",
            expected_revision=expected_revision,
        )

    def build_repo_brief(
        self, run_id: str, spec: GoalSpec, *, max_steps: int = 8
    ) -> RepoContextBrief:
        """R0: run one bounded read-only repository probe returning RepoContextBrief."""
        inv = format_workspace_inventory(WorkspaceToolkit(self.workspace_root, read_only=True))
        driver, model, _ = self._resolve_role_driver(
            run_id=run_id, role_candidates=("deliberation:brief", "design:brief", "design")
        )
        schema = json.dumps(RepoContextBrief.model_json_schema(), ensure_ascii=False)
        prompt = (
            f"Workspace root: {self.workspace_root}\n{inv}\n"
            f"Frozen GoalSpec:\n{spec.model_dump_json(indent=2)}\n\n"
            f"Return RepoContextBrief JSON matching schema:\n{schema}"
        )
        return run_structured_turn(
            driver=driver, driver_model=model, store=self.store, run_id=run_id,
            workspace_root=self.workspace_root, actor="deliberation:brief",
            system_prompt=_BRIEF_PROMPT, user_prompt=prompt, model_cls=RepoContextBrief,
            trace_path=self._trace(run_id, "deliberation_brief"), max_steps=max_steps,
        )

    def _propose_single_option(
        self,
        *,
        run_id: str,
        spec: GoalSpec,
        repo_brief: RepoContextBrief,
        axis: str,
        slot_index: int,
        option_id: str | None = None,
        custom_constraint: str | None = None,
        max_steps: int = 12,
    ) -> tuple[RouteOption, str]:
        assigned_id = option_id or f"opt-{slot_index}"
        driver, model, label = self._resolve_role_driver(
            run_id=run_id,
            role_candidates=(
                f"design:{axis}", f"proposer:{axis}", axis,
                f"proposer:{slot_index}", "design:proposer", "proposer", "design",
            ),
        )
        custom_line = f"Human custom constraint: {custom_constraint}\n" if custom_constraint else ""
        schema = json.dumps(RouteOption.model_json_schema(), ensure_ascii=False)
        prompt = (
            f"Workspace root: {self.workspace_root}\n"
            f"Assigned constraint_axis={axis!r}, option_id={assigned_id!r}\n"
            f"Axis directive: {_AXIS_DIRECTIVES.get(axis, _AXIS_DIRECTIVES['custom'])}\n"
            f"{custom_line}"
            f"RepoContextBrief:\n{repo_brief.model_dump_json(indent=2)}\n\n"
            f"Frozen GoalSpec:\n{spec.model_dump_json(indent=2)}\n\n"
            f"Return RouteOption JSON matching schema:\n{schema}"
        )

        def normalize(opt: RouteOption) -> RouteOption:
            custom_val = custom_constraint if axis == "custom" else opt.custom_constraint
            return opt.model_copy(
                update={
                    "option_id": assigned_id if option_id else (opt.option_id or assigned_id),
                    "constraint_axis": axis, "custom_constraint": custom_val, "revision_index": 0,
                }
            )

        proposed = run_structured_turn(
            driver=driver, driver_model=model, store=self.store, run_id=run_id,
            workspace_root=self.workspace_root, actor=f"deliberation:proposer:{axis}",
            system_prompt=_PROPOSER_PROMPT, user_prompt=prompt, model_cls=RouteOption,
            trace_path=self._trace(run_id, f"proposer_{assigned_id}"),
            max_steps=max_steps, disable_tools=True, transform=normalize,
        )
        return proposed, label

    def propose_route_options(
        self,
        *,
        run_id: str,
        spec: GoalSpec,
        repo_brief: RepoContextBrief,
        axes: Sequence[RouteAxis] = DEFAULT_ROUTE_AXES,
        max_steps: int = 12,
    ) -> list[RouteOption]:
        """R1: generate 2-3 blind parallel RouteOptions across exclusive constraint axes."""
        if not axes:
            raise ValueError("At least one constraint axis is required.")

        def run_one(item: tuple[int, RouteAxis]) -> tuple[RouteOption, str]:
            idx, axis = item
            return self._propose_single_option(
                run_id=run_id, spec=spec, repo_brief=repo_brief, axis=axis,
                slot_index=idx, option_id=f"opt-{idx}", max_steps=max_steps,
            )

        with ThreadPoolExecutor(max_workers=len(axes)) as pool:
            results = list(pool.map(run_one, enumerate(axes, start=1)))
        options = _apply_near_duplicate_warnings([opt for opt, _ in results])
        for opt, (_, label) in zip(options, results, strict=True):
            self._emit_option_event(run_id, opt, label)
        return options

    def challenge_route_options(
        self,
        *,
        run_id: str,
        spec: GoalSpec,
        repo_brief: RepoContextBrief,
        options: Sequence[RouteOption],
        target_option_id: str | None = None,
        max_steps: int = 12,
        tier: DeliberationTier = "full",
    ) -> DeliberationReview:
        """R2: cold-start read-only challenger checks facts, risks, and real divergences."""
        driver, model, _ = self._resolve_role_driver(
            run_id=run_id,
            role_candidates=(
                "deliberation:challenger", "design:challenger", "challenger", "critic", "reviewer"
            ),
            default_kind="reviewer",
        )
        valid_ids = {opt.option_id for opt in options}
        option_count = len(options)
        max_per_option = _MAX_CHALLENGES_PER_OPTION
        max_total = (
            max_per_option
            if target_option_id
            else min(_MAX_TOTAL_CHALLENGES, max(1, option_count) * max_per_option)
        )
        max_blocking_per_option = _MAX_BLOCKING_PER_OPTION
        max_divergences = 0 if option_count < 2 else _MAX_DIVERGENCES

        target_hint = (
            f"Focus challenges on target_option_id={target_option_id!r}, "
            "contrasting divergences against peers.\n"
            if target_option_id else ""
        )
        divergence_rule = (
            "There is only 1 route option, so set divergences to [] (empty list). "
            "This is a surgical single-file scope: report ONLY genuine factual errors (with "
            "path:line) or blocking correctness defects; return challenges=[] if none exist.\n"
            if option_count < 2 or tier == "surgical"
            else (
                f"Limit divergences to at most {max_divergences} genuinely distinct "
                "architectural axes.\n"
            )
        )
        budget_hint = (
            "Strict challenge budget (enforced deterministically):\n"
            f"- At most {max_per_option} high-signal challenges per option_id.\n"
            f"- At most {max_total} challenges total across all options.\n"
            f"- At most {max_blocking_per_option} severity='blocking' challenge per option_id.\n"
            "- Merge related concerns into one concise challenge instead of enumerating nits.\n"
            f"{divergence_rule}"
        )
        schema = json.dumps(DeliberationReview.model_json_schema(), ensure_ascii=False)
        opts_json = json.dumps([o.model_dump(mode="json") for o in options], ensure_ascii=False)
        prompt = (
            f"Workspace root: {self.workspace_root}\n{target_hint}{budget_hint}"
            f"RepoContextBrief:\n{repo_brief.model_dump_json(indent=2)}\n\n"
            f"Frozen GoalSpec:\n{spec.model_dump_json(indent=2)}\n\n"
            f"Candidate RouteOptions:\n{opts_json}\n\n"
            f"Return DeliberationReview JSON matching schema:\n{schema}"
        )

        def check_targets(review: DeliberationReview) -> list[str]:
            errors = [
                f"challenge {c.challenge_id} unknown option {c.target_option_id}"
                for c in review.challenges if c.target_option_id not in valid_ids
            ]
            if target_option_id:
                errors.extend(
                    f"challenge {c.challenge_id} must target {target_option_id}"
                    for c in review.challenges if c.target_option_id != target_option_id
                )
            if len(review.challenges) > max_total:
                errors.append(
                    f"too many challenges ({len(review.challenges)} > {max_total}); "
                    "merge related issues and keep only the highest-signal items"
                )
            per_opt = Counter(c.target_option_id for c in review.challenges)
            for oid, count in sorted(per_opt.items()):
                if count > max_per_option:
                    errors.append(
                        f"option {oid} has {count} challenges (max {max_per_option}); consolidate"
                    )
            blocking_per_opt = Counter(
                c.target_option_id
                for c in review.challenges
                if c.severity == CritiqueSeverity.BLOCKING
            )
            for oid, count in sorted(blocking_per_opt.items()):
                if count > max_blocking_per_option:
                    errors.append(
                        f"option {oid} has {count} blocking challenges "
                        f"(max {max_blocking_per_option}); downgrade non-fatal risks to warning "
                        "or merge"
                    )
            if len(review.divergences) > max_divergences:
                errors.append(
                    f"too many divergences ({len(review.divergences)} > {max_divergences})"
                )
            for div in review.divergences:
                if unknown := [oid for oid in div.option_ids if oid not in valid_ids]:
                    errors.append(f"divergence {div.divergence_id} unknown {unknown}")
            return errors

        review = run_structured_turn(
            driver=driver, driver_model=model, store=self.store, run_id=run_id,
            workspace_root=self.workspace_root, actor="deliberation:challenger",
            system_prompt=_CHALLENGER_PROMPT, user_prompt=prompt, model_cls=DeliberationReview,
            trace_path=self._trace(run_id, "deliberation_challenger"),
            max_steps=_stage_step_budget(max_steps, _CHALLENGER_STEP_CAP),
            max_validation_retries=2, validation_header="[CHALLENGE VALIDATION FAILED]",
            validation_instruction=(
                "Fix invalid option ids, missing evidence, or challenge budget violations "
                "by consolidating into concise high-signal items."
            ),
            validator=check_targets,
        )
        for ch in review.challenges:
            self._emit(
                run_id, "deliberation.challenge_filed",
                {
                    "challenge_id": ch.challenge_id, "target_option_id": ch.target_option_id,
                    "severity": ch.severity.value, "fact_verified": ch.fact_verified,
                    "evidence_refs": list(ch.evidence_refs),
                    "challenge": ch.model_dump(mode="json"),
                },
                actor="deliberation:challenger",
            )
        return review

    def _revise_single_option(
        self,
        *,
        run_id: str,
        spec: GoalSpec,
        repo_brief: RepoContextBrief,
        option: RouteOption,
        previous_struct: RouteOption | OptionRevision,
        challenges: Sequence[ChallengeItem],
        revision_index: int,
        human_message: str = "",
        max_steps: int = 12,
    ) -> tuple[RouteOption, OptionRevision, str]:
        driver, model, label = self._resolve_role_driver(
            run_id=run_id,
            role_candidates=(
                f"design:{option.constraint_axis}", f"proposer:{option.constraint_axis}",
                option.constraint_axis, "design:proposer", "proposer", "design",
            ),
        )
        hint = f"Human interjection instruction:\n{human_message}\n\n" if human_message else ""
        ch_json = json.dumps([c.model_dump(mode="json") for c in challenges], ensure_ascii=False)
        schema = json.dumps(OptionRevision.model_json_schema(), ensure_ascii=False)
        prompt = (
            f"Workspace root: {self.workspace_root}\n"
            f"Option being revised (blind to peers):\n{option.model_dump_json(indent=2)}\n\n"
            f"Targeted challenges:\n{ch_json}\n\n{hint}"
            f"RepoContextBrief:\n{repo_brief.model_dump_json(indent=2)}\n\n"
            f"Frozen GoalSpec:\n{spec.model_dump_json(indent=2)}\n\n"
            f"Return OptionRevision JSON matching schema:\n{schema}"
        )
        rev = run_structured_turn(
            driver=driver, driver_model=model, store=self.store, run_id=run_id,
            workspace_root=self.workspace_root, actor=f"deliberation:proposer:{option.option_id}",
            system_prompt=_REVISER_PROMPT, user_prompt=prompt, model_cls=OptionRevision,
            trace_path=self._trace(run_id, f"reviser_{option.option_id}_r{revision_index}"),
            max_steps=max_steps, disable_tools=not bool(human_message), max_validation_retries=2,
            validation_header="[ANTI-HANDWAVING REVISION VALIDATION FAILED]",
            validation_instruction=(
                "Answer every challenge and apply real structural changes when claiming 'revised'."
            ),
            transform=lambda r: r.model_copy(
                update={"option_id": option.option_id, "revision_index": revision_index}
            ),
            validator=lambda r: validate_revision_answers(r, challenges, previous=previous_struct),
        )
        return _apply_revision_to_option(option, rev), rev, label

    def revise_route_options(
        self,
        *,
        run_id: str,
        spec: GoalSpec,
        repo_brief: RepoContextBrief,
        options: Sequence[RouteOption],
        review: DeliberationReview,
        max_steps: int = 12,
        require_substantive_challenge: bool = False,
    ) -> tuple[list[RouteOption], dict[str, list[OptionRevision]]]:
        """R3: run 1 round of blind per-option rebuttal against targeted challenges."""
        challenged: list[tuple[RouteOption, list[ChallengeItem]]] = []
        for opt in options:
            ch = [c for c in review.challenges if c.target_option_id == opt.option_id]
            if not ch:
                continue
            if require_substantive_challenge and not any(
                c.severity == CritiqueSeverity.BLOCKING or c.kind == "fact_verification"
                for c in ch
            ):
                continue
            challenged.append((opt, ch))
        if not challenged:
            return _apply_near_duplicate_warnings(options), {}
        self._emit(
            run_id, "deliberation.round_started",
            {"stage": "design_deliberation", "round_index": 1, "trigger": "rebuttal"},
        )
        reviser_steps = _stage_step_budget(max_steps, _REVISER_STEP_CAP)
        with ThreadPoolExecutor(max_workers=len(challenged)) as pool:
            revised = list(
                pool.map(
                    lambda pair: self._revise_single_option(
                        run_id=run_id, spec=spec, repo_brief=repo_brief, option=pair[0],
                        previous_struct=pair[0], challenges=pair[1],
                        revision_index=pair[0].revision_index + 1, max_steps=reviser_steps,
                    ),
                    challenged,
                )
            )
        by_id = {opt.option_id: opt for opt in options}
        revisions: dict[str, list[OptionRevision]] = {}
        for opt, rev, label in revised:
            by_id[opt.option_id] = opt
            revisions[opt.option_id] = [rev]
            self._emit_option_event(run_id, opt, label, revision=rev)
        return _apply_near_duplicate_warnings([by_id[o.option_id] for o in options]), revisions

    def run_deliberation(
        self,
        run_id: str,
        *,
        axes: Sequence[RouteAxis] | None = None,
        max_steps: int = 12,
    ) -> DesignDeliberationState:
        """Execute Stage 2 R0->R1->R2->R3 and persist deliberation-design.json plus audit events."""
        spec = self._require_confirmed_spec(run_id)
        self._emit(
            run_id, "deliberation.round_started",
            {"stage": "design_deliberation", "round_index": 0, "trigger": "initial"},
        )
        brief = self.build_repo_brief(
            run_id, spec, max_steps=_stage_step_budget(max_steps, _BRIEF_STEP_CAP)
        )
        if axes is not None:
            selected_axes = tuple(axes)
            tier: DeliberationTier = (
                "surgical"
                if len(selected_axes) == 1
                else ("focused" if len(selected_axes) == 2 else "full")
            )
            tier_reason = "explicit caller axes"
        else:
            tier, selected_axes, tier_reason = classify_deliberation_tier(spec, brief)
        options = self.propose_route_options(
            run_id=run_id,
            spec=spec,
            repo_brief=brief,
            axes=selected_axes,
            max_steps=_stage_step_budget(max_steps, _PROPOSER_STEP_CAP),
        )
        review = self.challenge_route_options(
            run_id=run_id,
            spec=spec,
            repo_brief=brief,
            options=options,
            max_steps=_stage_step_budget(max_steps, _CHALLENGER_STEP_CAP),
            tier=tier,
        )
        revised_options, revisions = self.revise_route_options(
            run_id=run_id,
            spec=spec,
            repo_brief=brief,
            options=options,
            review=review,
            max_steps=_stage_step_budget(max_steps, _REVISER_STEP_CAP),
            require_substantive_challenge=(tier == "surgical"),
        )
        if self.store.get_run(run_id)["status"] == RunStatus.CANCELLED:
            raise ValueError(f"Run {run_id} was cancelled during deliberation")
        round_idx = 1 if revisions else 0
        state = DesignDeliberationState(
            run_id=run_id, spec_id=spec.spec_id, spec_hash=spec.content_hash,
            repo_brief=brief, options=revised_options, revisions=revisions,
            review=review, round_index=round_idx,
        )
        self._emit(
            run_id, "deliberation.round_completed",
            {
                "stage": "design_deliberation", "round_index": round_idx,
                "trigger": "rebuttal" if revisions else "initial",
                "tier": tier,
                "tier_reason": tier_reason,
                "axes": list(selected_axes),
                "option_count": len(revised_options),
                "challenge_count": len(review.challenges),
                "unresolved_blocking_ids": pending_blocking_challenge_ids(review.challenges),
            },
        )
        self._write_state(state)
        return state

    def dispose_dissent(
        self,
        run_id: str,
        dispositions: Sequence[DissentDispositionRecord],
        *,
        actor: str = "human",
        expected_revision: int | None = None,
    ) -> DesignDeliberationState:
        """Record explicit human dispositions against Stage 2 challenges."""
        if not dispositions:
            raise ValueError("dispose_dissent requires at least one DissentDispositionRecord.")
        state = self._require_state(run_id)
        updated_challenges = _apply_dispositions(state.review.challenges, dispositions)
        self._emit(
            run_id, "deliberation.dissent_disposed",
            {
                "dispositions": [item.model_dump(mode="json") for item in dispositions],
                "unresolved_blocking_ids": pending_blocking_challenge_ids(updated_challenges),
            },
            actor=actor, expected_revision=expected_revision,
        )
        updated = state.model_copy(
            update={"review": state.review.model_copy(update={"challenges": updated_challenges})}
        )
        self._write_state(updated)
        return updated

    def select_direction(
        self,
        run_id: str,
        *,
        selected_option_id: str,
        absorbed_points: Sequence[str] = (),
        instructions: str = "",
        dissent_dispositions: Sequence[DissentDispositionRecord] = (),
        actor: str = "human",
        expected_revision: int | None = None,
    ) -> DirectionDecision:
        """Commit Gate 2a DirectionDecision once all BLOCKING dissents are disposed."""
        state = self._require_state(run_id)
        option = next((opt for opt in state.options if opt.option_id == selected_option_id), None)
        if option is None:
            raise ValueError(f"Unknown route option_id: {selected_option_id!r}")
        if option.invalidated:
            raise DirectionBlockedError(
                f"Cannot select invalidated route {selected_option_id}: {option.invalidated_reason}"
            )
        updated_challenges = _apply_dispositions(state.review.challenges, dissent_dispositions)
        if blocking := pending_blocking_challenge_ids(updated_challenges):
            raise DirectionBlockedError(
                f"Unresolved BLOCKING challenges must be disposed first: {', '.join(blocking)}"
            )
        decision = DirectionDecision(
            spec_hash=state.spec_hash,
            selected_option_id=selected_option_id,
            absorbed_points=[pt.strip() for pt in absorbed_points if pt.strip()],
            instructions=instructions.strip(),
            dissent_dispositions=list(dissent_dispositions),
        )
        self._emit(
            run_id, "deliberation.direction_selected",
            {
                "selected_option_id": decision.selected_option_id,
                "absorbed_points": decision.absorbed_points,
                "dissent_dispositions": [
                    rec.model_dump(mode="json") for rec in decision.dissent_dispositions
                ],
                "decision": decision.model_dump(mode="json"),
            },
            actor=actor, expected_revision=expected_revision,
        )
        self._write_state(
            state.model_copy(
                update={
                    "review": state.review.model_copy(update={"challenges": updated_challenges}),
                    "decision": decision,
                }
            )
        )
        return decision

    def add_option(
        self,
        run_id: str,
        *,
        constraint_description: str,
        option_id: str | None = None,
        actor: str = "human",
        expected_revision: int | None = None,
        max_steps: int = 12,
    ) -> DesignDeliberationState:
        """Append a human-constrained 'custom' RouteOption and run cold-start R2 challenge."""
        cleaned = constraint_description.strip()
        if not cleaned:
            raise ValueError("add_option requires a non-empty constraint_description.")
        del actor
        spec = self._require_confirmed_spec(run_id)
        state = self._require_state(run_id)
        self.store.get_run(run_id, expected_revision=expected_revision)

        existing_ids = {opt.option_id for opt in state.options}
        next_idx = len(state.options) + 1
        assigned_id = option_id or f"opt-{next_idx}"
        while assigned_id in existing_ids:
            next_idx += 1
            assigned_id = f"opt-{next_idx}"

        proposed, label = self._propose_single_option(
            run_id=run_id, spec=spec, repo_brief=state.repo_brief, axis="custom",
            slot_index=next_idx, option_id=assigned_id, custom_constraint=cleaned,
            max_steps=max_steps,
        )
        combined = _apply_near_duplicate_warnings([*state.options, proposed])
        self._emit_option_event(run_id, combined[-1], label, expected_revision=expected_revision)
        extra_review = self.challenge_route_options(
            run_id=run_id, spec=spec, repo_brief=state.repo_brief,
            options=combined, target_option_id=assigned_id, max_steps=max_steps,
        )
        updated = state.model_copy(
            update={
                "options": combined,
                "review": DeliberationReview(
                    challenges=[*state.review.challenges, *extra_review.challenges],
                    divergences=[*state.review.divergences, *extra_review.divergences],
                ),
                "decision": None,
            }
        )
        self._write_state(updated)
        return updated

    def ask_and_repair(
        self,
        run_id: str,
        *,
        message: str,
        stage: Literal["design_deliberation", "design_spec"] = "design_deliberation",
        target_id: str | None = None,
        actor: str = "human",
        expected_revision: int | None = None,
        max_steps: int = 12,
    ) -> DesignDeliberationState | Any:
        """Perform targeted local repair while preserving unrelated options/decisions intact."""
        cleaned = message.strip()
        if not cleaned:
            raise ValueError("ask_and_repair requires a non-empty message.")
        spec = self._require_confirmed_spec(run_id)
        repair_round_id = new_id("rep")
        if stage == "design_spec":
            design_stage = DesignStage(
                store=self.store, provider=self.provider, workspace_root=self.workspace_root,
                artifacts_root=self.artifacts_root, execution_drivers=self.execution_drivers,
                driver_registry=self.driver_registry, model_provider=self.model_provider,
            )
            self._emit(
                run_id, "deliberation.human_interjected",
                {
                    "stage": stage, "target_id": target_id,
                    "message": cleaned, "repair_round_id": repair_round_id,
                },
                actor=actor, stage=stage, expected_revision=expected_revision,
            )
            return design_stage.repair_design(
                run_id=run_id, message=cleaned, target_id=target_id, max_steps=max_steps
            )

        state = self._require_state(run_id)
        target_option_id = _resolve_target_option_id(state, target_id)
        target_opt = next(opt for opt in state.options if opt.option_id == target_option_id)
        owned_challenges = [
            c for c in state.review.challenges if c.target_option_id == target_option_id
        ]
        prev_revs = state.revisions.get(target_option_id, [])
        previous_struct: RouteOption | OptionRevision = prev_revs[-1] if prev_revs else target_opt
        next_round = state.round_index + 1

        self._emit(
            run_id, "deliberation.human_interjected",
            {
                "stage": stage, "target_id": target_id,
                "message": cleaned, "repair_round_id": repair_round_id,
            },
            actor=actor, stage=stage, expected_revision=expected_revision,
        )
        self._emit(
            run_id, "deliberation.round_started",
            {
                "stage": "design_deliberation", "round_index": next_round,
                "trigger": "human_interjection", "target_id": target_option_id,
            },
        )
        revised_opt, revision, label = self._revise_single_option(
            run_id=run_id, spec=spec, repo_brief=state.repo_brief, option=target_opt,
            previous_struct=previous_struct, challenges=owned_challenges,
            revision_index=target_opt.revision_index + 1,
            human_message=cleaned, max_steps=max_steps,
        )
        self._emit_option_event(run_id, revised_opt, label, revision=revision)
        updated_state = state.model_copy(
            update={
                "options": _apply_near_duplicate_warnings(
                    [revised_opt if o.option_id == target_option_id else o for o in state.options]
                ),
                "revisions": {**state.revisions, target_option_id: [*prev_revs, revision]},
                "round_index": next_round,
            }
        )
        self._emit(
            run_id, "deliberation.round_completed",
            {
                "stage": "design_deliberation", "round_index": next_round,
                "trigger": "human_interjection", "target_id": target_option_id,
            },
        )
        self._write_state(updated_state)
        return updated_state


__all__ = [
    "DEFAULT_ROUTE_AXES",
    "DeliberationStage",
    "DeliberationTier",
    "DesignDeliberationState",
    "DirectionBlockedError",
    "RouteAxis",
    "classify_deliberation_tier",
]
