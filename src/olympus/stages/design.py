"""Input triage and Stage 1.5 (Design): white-box DesignSpec synthesis and freezing."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from olympus.core.contracts import (
    ApprovalRecord,
    ApprovalTarget,
    DesignSpec,
    DirectionDecision,
    GoalSpec,
    InputMaturity,
    RouteOption,
    RunStatus,
    SpecStatus,
    StrictModel,
    TriageResult,
)
from olympus.core.control import RunControl
from olympus.core.dag import validate_design_spec, validate_goal_spec
from olympus.core.store import RunStore
from olympus.harness.driver import (
    AgentDriver,
    DriverRegistry,
    ExecutionDriversConfig,
    ModelProviderFactory,
    default_driver_factories,
    resolve_driver_spec,
)
from olympus.harness.parsing import parse_model_json
from olympus.harness.structured import run_structured_turn
from olympus.providers.base import LLMProvider
from olympus.providers.types import ChatMessage
from olympus.stages.common import (
    default_artifacts_root,
    format_workspace_inventory,
)
from olympus.tools.aci import WorkspaceToolkit

# Free-form prose below this length can never carry a frozen contract.
_MIN_STRUCTURED_CHARS = 400

# Vocabulary that signals the author already reasoned about architecture seams.
_SEAM_MARKERS: tuple[str, ...] = (
    "module",
    "interface",
    "endpoint",
    "schema",
    "database",
    "table",
    "api ",
    "模块",
    "接口",
    "表结构",
    "数据库",
    "服务",
)


class DesignValidationError(ValueError):
    """Raised when a DesignSpec fails the zero-token validation gate twice in a row."""

    def __init__(self, violations: list[str]) -> None:
        self.violations = violations
        super().__init__("; ".join(violations))


class ExtractionProbe(StrictModel):
    """Permissive extraction envelope so a partial LLM answer never crashes triage."""

    goal: dict[str, Any] | None = None
    design: dict[str, Any] | None = None


_DESIGN_SYSTEM_PROMPT = """You are the Stage 1.5 White-Box Solution Architect (Metis) of
Olympus4SWE. Turn the frozen GoalSpec into a DesignSpec v2 JSON object that prevents
implicit decision drift and module boundary conflicts.
Rules:
1. Global invariants (`shared_invariants`): lock at least 1 cross-cutting rule BEFORE
   module slicing (error envelope format, ID scheme, UTC ISO-8601 time encoding, config,
   validation). Categories: `error_envelope`, `id_format`, `time_encoding`, `concurrency`,
   `naming_convention`, `config`, `validation`, `security`.
2. Deep cohesive modules: default to 1-3 modules that hide substantial behavior behind a
   narrow interface. Keep a single-module design when the product is small and cohesive;
   never split into speculative horizontal layers (routes/schemas/services/wrappers).
3. The Deletion Test: do not emit single-caller pass-through wrappers (`ports`, `adapters`,
   `dto`, `facade`) or any layer whose deletion would merely inline one call site. A
   wrapper earns its existence only with >= 2 real callers/adapters or a genuine external
   boundary; otherwise inline it into its caller.
4. Real vs. hypothetical seams: emit `shared_contract_paths` and set
   `execution_strategy='contract_first_parallel'` ONLY when multiple independent modules
   genuinely build in parallel against frozen Wave 0 contracts. For a single deep module
   or a tightly coupled vertical core, choose `serial_handoff` and leave
   `shared_contract_paths` empty; never pay for a speculative Wave 0 contract layer.
   `shared_contract_paths` MUST NOT overlap any module's `target_paths`.
5. Module boundaries: each module owns an exclusive `target_paths` list (repo-relative
   files or directory prefixes). Paths of any two modules MUST NOT overlap.
6. Full coverage: every GoalSpec requirement id appears in at least one module's
   `requirement_refs`; never invent requirement ids.
7. Typed acyclic interface seams: whenever two or more modules exist, declare at least
   one InterfaceContract with provider, consumers, signature, non-empty `input_schema`
   (`SchemaField` list), non-empty `output_schema`, `data_entity_refs`, and non-empty
   `error_cases`. Align each interface directly with the GoalSpec `test_seams` (falling
   back to `observable_surfaces` when none are declared): expose the observable seam the
   product is verified through instead of internal plumbing. Module dependencies
   (`consumer -> provider`) MUST be acyclic (no cycles).
8. Data ownership: every DataEntity names the module id that owns it; fields are concrete.
9. Explicit execution strategy: set `execution_strategy` to `'contract_first_parallel'`
   or `'serial_handoff'` per rule 4, plus a concrete `strategy_rationale` (>= 10 chars).
10. Stay white-box & cohesive: name real files/directories, make each module deep rather
    than wide, and set `spec_id` and `spec_hash` to the frozen prompt values.
11. Language Mirroring & Greenfield Paths: Match the natural language of the GoalSpec for
    human-facing text (`architecture_summary`, `name`, `responsibility`, `notes`,
    `strategy_rationale`, `risks_and_tradeoffs`); for greenfield products unrelated to the
    host workspace, choose clean standalone repo-relative `target_paths`.
12. Human design review: write `architecture_summary` in one or two sentences. In
    `design_tradeoffs`, record each consequential decision affecting the existing system,
    deployment or rollback. Use impact `existing_system`, `deployment` or `rollback`, and
    state both the selected `choice` and its concrete `cost` (what gets harder or more
    expensive, or which capability is reduced). Match the GoalSpec language. Base entries on
    the proposed design and known constraints. Use [] if no such decision applies.
13. Honor every resolved `open_ambiguities` answer and the declared `deliverable_kind` /
    `observable_surfaces`: when `deliverable_kind='web_app'`, at least one module MUST own a
    user-facing web UI surface in its `target_paths` (served entrypoint, page, or static
    asset); never design backend-only modules for a `web_app`.
14. Output ONLY a single JSON object conforming to DesignSpec (no $comment/$schema/extra keys)."""


def _parse_structured_payload(raw_input: str | dict[str, Any]) -> dict[str, Any] | None:
    """Deterministically try JSON then YAML before falling back to prose handling."""
    if isinstance(raw_input, dict):
        return raw_input
    text = raw_input.strip()
    if not text:
        return None
    if text.startswith(("{", "[")):
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, dict):
            return parsed
    if ":" in text:
        try:
            parsed_yaml = yaml.safe_load(text)
        except yaml.YAMLError:
            parsed_yaml = None
        if isinstance(parsed_yaml, dict):
            return parsed_yaml
    return None


def _missing_seam_reasons(goal: GoalSpec) -> list[str]:
    reasons = [
        "Input describes WHAT the product must do but not HOW it is carved up: "
        "no module boundaries or exclusive target_paths.",
        "No interface contracts: provider/consumer seams, signatures, and error cases are "
        "undefined.",
        "No data ownership map: entities and their owning module are unspecified.",
    ]
    if goal.deliverable_kind is None:
        reasons.append("deliverable_kind is not frozen, so observable surfaces stay ambiguous.")
    if not goal.observable_surfaces:
        reasons.append("observable_surfaces are not frozen, so acceptance cannot be bound.")
    return reasons


def _classify_payload(payload: dict[str, Any]) -> TriageResult | None:
    design: DesignSpec | None = None
    try:
        design = DesignSpec.model_validate(payload)
    except ValidationError:
        design = None
    if design is not None and not validate_design_spec(design):
        return TriageResult(
            maturity=InputMaturity.DESIGN_SPEC_READY,
            reasons=[
                f"Valid DesignSpec with {len(design.modules)} module(s) and "
                f"{len(design.interfaces)} interface contract(s).",
                "Module target_paths are disjoint and requirement coverage is complete.",
            ],
            extracted_design=design,
        )

    try:
        goal = GoalSpec.model_validate(payload)
    except ValidationError:
        return None

    violations = validate_goal_spec(goal, strict_ears=False, require_out_of_scope=False)
    if violations:
        return None
    return TriageResult(
        maturity=InputMaturity.GOAL_SPEC_READY,
        reasons=_missing_seam_reasons(goal),
        extracted_goal=goal,
    )


def _looks_structured(text: str) -> bool:
    if len(text) < _MIN_STRUCTURED_CHARS:
        return False
    lowered = text.lower()
    return any(marker in lowered for marker in _SEAM_MARKERS)


def _probe_with_provider(
    text: str,
    *,
    provider: LLMProvider,
    workspace_root: Path,
) -> TriageResult | None:
    """One structured extraction probe; any failure downgrades instead of crashing."""
    _ = workspace_root
    goal_schema = json.dumps(GoalSpec.model_json_schema(), ensure_ascii=False)
    design_schema = json.dumps(DesignSpec.model_json_schema(), ensure_ascii=False)
    user_prompt = (
        "Decide whether the input already contains a frozen DesignSpec (modules, target "
        "paths, interfaces) or a frozen GoalSpec (requirements with verifiable acceptance "
        'criteria). Return ONLY JSON: {"design": <DesignSpec|null>, "goal": <GoalSpec|null>}. '
        "Never invent module boundaries that the input does not support; leave both null "
        "when the text is just a raw idea. Preserve design_tradeoffs only when the input "
        "explicitly supports both the selected choice and its cost.\n"
        f"DesignSpec schema: {design_schema}\n"
        f"GoalSpec schema: {goal_schema}\n\n"
        f"Input:\n{text}"
    )
    system_prompt = (
        "You are the Olympus4SWE intake triager. Never trust filenames or UI claims; "
        "judge only the actual content. Prefer returning null over inventing detail."
    )
    messages: list[ChatMessage] = [
        ChatMessage(role="system", content=system_prompt),
        ChatMessage(role="user", content=user_prompt),
    ]
    design: DesignSpec | None = None
    goal: GoalSpec | None = None
    fallback_design: DesignSpec | None = None
    fallback_goal: GoalSpec | None = None
    for attempt in range(2):
        try:
            response = provider.complete(messages=messages)
        except Exception:  # noqa: BLE001 - any provider failure downgrades or uses valid prior
            break
        try:
            probe = parse_model_json(response.content, ExtractionProbe)
        except (ValueError, json.JSONDecodeError, ValidationError) as exc:
            if attempt == 1:
                break
            messages.append(ChatMessage(role="assistant", content=response.content))
            messages.append(
                ChatMessage(
                    role="user",
                    content=(
                        f"Your previous response failed schema validation ({exc}). "
                        'Return ONLY a single valid JSON object: {"design": <DesignSpec|null>, '
                        '"goal": <GoalSpec|null>}.'
                    ),
                )
            )
            continue

        inner_err: ValidationError | None = None
        design = None
        goal = None
        if probe.design is not None:
            try:
                design = DesignSpec.model_validate(probe.design)
            except ValidationError as exc:
                inner_err = exc
        if probe.goal is not None:
            try:
                goal = GoalSpec.model_validate(probe.goal)
            except ValidationError as exc:
                inner_err = inner_err or exc
        if inner_err is not None and attempt == 0:
            fallback_design = design
            fallback_goal = goal
            messages.append(ChatMessage(role="assistant", content=response.content))
            messages.append(
                ChatMessage(
                    role="user",
                    content=(
                        f"Your previous response failed nested schema validation ({inner_err}). "
                        'Return ONLY a single valid JSON object: {"design": <DesignSpec|null>, '
                        '"goal": <GoalSpec|null>}.'
                    ),
                )
            )
            continue
        break

    design = design or fallback_design
    goal = goal or fallback_goal

    if design is not None and not validate_design_spec(design):
        return TriageResult(
            maturity=InputMaturity.DESIGN_SPEC_READY,
            reasons=[
                "Provider extraction produced a valid DesignSpec with disjoint module "
                "paths and at least one seam.",
            ],
            extracted_design=design,
        )

    if goal is not None and not validate_goal_spec(
        goal, strict_ears=False, require_out_of_scope=False
    ):
        return TriageResult(
            maturity=InputMaturity.GOAL_SPEC_READY,
            reasons=[
                "Provider extraction produced a valid GoalSpec, but the design seams "
                "below are still missing.",
                *_missing_seam_reasons(goal),
            ],
            extracted_goal=goal,
        )
    return None


def triage_input(
    raw_input: str | dict[str, Any],
    *,
    provider: LLMProvider | None = None,
    store: RunStore | None = None,
    run_id: str | None = None,
    workspace_root: Path | str | None = None,
    workspace_mode: str | None = None,
    task_type: str | None = None,
    base_ref: str | None = None,
    scope_paths: list[str] | None = None,
) -> TriageResult:
    """Classify an input as raw intent, a frozen GoalSpec, or a frozen DesignSpec.

    Filenames and UI labels are never trusted: only deterministic schema validation of the
    actual content decides maturity. Explicit scope bindings are accepted so intake and
    downstream stages receive identical deterministic context.
    """
    del workspace_mode, task_type, base_ref, scope_paths
    result = _classify(raw_input, provider=provider, workspace_root=workspace_root)
    if store is not None and run_id is not None:
        store.append_event(
            run_id=run_id,
            stage="align",
            event_type="intake.triaged",
            actor="intake",
            payload={
                "maturity": result.maturity.value,
                "reasons": result.reasons,
                "has_goal": result.extracted_goal is not None,
                "has_design": result.extracted_design is not None,
            },
        )
    return result


def _classify(
    raw_input: str | dict[str, Any],
    *,
    provider: LLMProvider | None,
    workspace_root: Path | str | None,
) -> TriageResult:
    payload = _parse_structured_payload(raw_input)
    if payload is not None:
        classified = _classify_payload(payload)
        if classified is not None:
            return classified
        return TriageResult(
            maturity=InputMaturity.RAW_INTENT,
            reasons=[
                "Structured payload does not satisfy either frozen contract: it is missing "
                "verifiable acceptance criteria, exclusive module paths, or interface seams.",
            ],
        )

    text = raw_input if isinstance(raw_input, str) else json.dumps(raw_input, ensure_ascii=False)
    if not _looks_structured(text):
        return TriageResult(
            maturity=InputMaturity.RAW_INTENT,
            reasons=[
                "Free-form intent without frozen requirements, module boundaries, or "
                "interface contracts.",
                "Stage 1 Align must synthesize an EARS GoalSpec before any design work.",
            ],
        )

    if provider is not None:
        root = Path(workspace_root).resolve() if workspace_root is not None else Path.cwd()
        probed = _probe_with_provider(text, provider=provider, workspace_root=root)
        if probed is not None:
            return probed
        return TriageResult(
            maturity=InputMaturity.RAW_INTENT,
            reasons=[
                "Input is detailed but the extraction probe could not produce a fully valid "
                "GoalSpec or DesignSpec.",
                "Fall back to Stage 1 Align so blocking ambiguities can be surfaced first.",
            ],
        )

    return TriageResult(
        maturity=InputMaturity.RAW_INTENT,
        reasons=[
            "Detailed prose without a machine-checkable contract; no provider available to "
            "probe for one.",
        ],
    )


_MAX_DIRECTION_ABSORBED_POINTS = 5
_MAX_DIRECTION_ADOPTED_DISPOSITIONS = 5
_MAX_DIRECTION_REJECTED_TRADEOFFS = 3
_MAX_DIRECTION_ITEM_CHARS = 220
_MAX_DIRECTION_REASON_CHARS = 160


def _truncate_inline(text: str, limit: int) -> str:
    cleaned = " ".join(text.split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(1, limit - 1)].rstrip() + "…"


def _load_challenge_targets(run_dir: Path) -> dict[str, str]:
    """Read optional challenge_id -> target_option_id map from Stage 2 deliberation artifact."""
    path = run_dir / "deliberation-design.json"
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    challenges = (payload.get("review") or {}).get("challenges")
    if not isinstance(challenges, list):
        return {}
    targets: dict[str, str] = {}
    for item in challenges:
        if isinstance(item, dict):
            cid = item.get("challenge_id")
            oid = item.get("target_option_id")
            if isinstance(cid, str) and cid and isinstance(oid, str) and oid:
                targets[cid] = oid
    return targets


def _format_direction_context(
    *,
    decision: DirectionDecision | None,
    selected_option: RouteOption | None,
    rejected_options: Sequence[RouteOption],
    challenge_targets: Mapping[str, str] | None = None,
) -> str:
    if decision is None and selected_option is None:
        return ""
    lines = ["Stage 2 Selected Direction Context:"]
    if decision is not None:
        lines.append(f"- decision_id: {decision.decision_id}")
        lines.append(f"- selected_option_id: {decision.selected_option_id}")
        if decision.absorbed_points:
            trimmed_points = [
                _truncate_inline(pt, _MAX_DIRECTION_ITEM_CHARS)
                for pt in decision.absorbed_points[:_MAX_DIRECTION_ABSORBED_POINTS]
            ]
            if len(decision.absorbed_points) > _MAX_DIRECTION_ABSORBED_POINTS:
                omitted = len(decision.absorbed_points) - _MAX_DIRECTION_ABSORBED_POINTS
                trimmed_points.append(
                    f"({omitted} additional absorbed point(s) omitted for brevity)"
                )
            lines.append(f"- absorbed_points: {json.dumps(trimmed_points, ensure_ascii=False)}")
        if decision.instructions:
            lines.append(f"- human_instructions: {decision.instructions.strip()}")
        if decision.dissent_dispositions:
            target_map = challenge_targets or {}
            absorbed_blob = "\n".join(decision.absorbed_points)
            adopted: list[dict[str, str]] = []
            other_route_adopted = 0
            for rec in decision.dissent_dispositions:
                if rec.disposition != "adopt":
                    continue
                target_opt = target_map.get(rec.challenge_id)
                explicitly_absorbed = bool(
                    re.search(
                        rf"(?<![A-Za-z0-9_-]){re.escape(rec.challenge_id)}(?![A-Za-z0-9_-])",
                        absorbed_blob,
                    )
                )
                if (
                    target_opt is not None
                    and target_opt != decision.selected_option_id
                    and not explicitly_absorbed
                ):
                    other_route_adopted += 1
                    continue
                adopted.append(
                    {
                        "challenge_id": rec.challenge_id,
                        "reason": _truncate_inline(rec.reason, _MAX_DIRECTION_REASON_CHARS),
                    }
                )
            accept_risk_count = sum(
                1 for rec in decision.dissent_dispositions if rec.disposition == "accept_risk"
            )
            deferred_count = sum(
                1
                for rec in decision.dissent_dispositions
                if rec.disposition == "defer_out_of_scope"
            )
            if adopted:
                lines.append(
                    "- adopted_dissents: "
                    + json.dumps(
                        adopted[:_MAX_DIRECTION_ADOPTED_DISPOSITIONS],
                        ensure_ascii=False,
                    )
                )
            if accept_risk_count or deferred_count or other_route_adopted:
                summary_parts = [
                    f"accept_risk={accept_risk_count}",
                    f"defer_out_of_scope={deferred_count}",
                ]
                if other_route_adopted:
                    summary_parts.append(f"non_selected_route_adopted={other_route_adopted}")
                lines.append(
                    f"- non_adopted_dissents_summary: {', '.join(summary_parts)} "
                    "(do NOT add modules or wrappers for non-selected, accepted-risk, or "
                    "deferred items)"
                )
    if selected_option is not None:
        compact_selected = {
            "option_id": selected_option.option_id,
            "constraint_axis": selected_option.constraint_axis,
            "summary": _truncate_inline(selected_option.summary, 280),
            "target_paths": list(selected_option.target_paths),
            "key_seams": list(selected_option.key_seams),
            "assumptions": [
                _truncate_inline(item, _MAX_DIRECTION_REASON_CHARS)
                for item in selected_option.assumptions[:6]
            ],
            "tradeoffs": [
                _truncate_inline(item, _MAX_DIRECTION_REASON_CHARS)
                for item in selected_option.tradeoffs[:4]
            ],
        }
        lines.append(
            "- selected_route: " + json.dumps(compact_selected, ensure_ascii=False)
        )
    if rejected_options:
        lines.append(
            "- rejected_routes_and_costs (preserve relevant tradeoff costs in design_tradeoffs): "
            + json.dumps(
                [
                    {
                        "option_id": opt.option_id,
                        "constraint_axis": opt.constraint_axis,
                        "summary": _truncate_inline(opt.summary, 180),
                        "tradeoffs": [
                            _truncate_inline(t, _MAX_DIRECTION_REASON_CHARS)
                            for t in opt.tradeoffs[:_MAX_DIRECTION_REJECTED_TRADEOFFS]
                        ],
                        "invalidated": opt.invalidated,
                    }
                    for opt in rejected_options
                ],
                ensure_ascii=False,
            )
        )
    lines.append(
        "- cohesion_guard: Implement adopted points as internal invariants, state transitions, "
        "or transaction guards inside deep cohesive modules; do NOT split a single-transaction "
        "core into extra modules or pass-through wrappers just to mirror individual challenges."
    )
    return "\n".join(lines) + "\n\n"


class DesignStage:
    """White-box design synthesis bound to a frozen GoalSpec."""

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

    def _run_dir(self, run_id: str) -> Path:
        return self.artifacts_root / run_id

    def _resolve_driver(self, run_id: str) -> tuple[AgentDriver, str | None]:
        spec = resolve_driver_spec(self.execution_drivers.stage_driver, provider=self.provider)
        factories = default_driver_factories(
            store=self.store,
            run_id=run_id,
            provider=self.provider,
            execution_drivers=self.execution_drivers,
            model_provider=self.model_provider,
        )
        return (self.driver_registry or DriverRegistry()).with_factories(factories).resolve(spec)

    def _require_confirmed_spec(self, run_id: str) -> GoalSpec:
        snap = self.store.get_run(run_id)
        spec: GoalSpec | None = snap["spec"]
        if spec is None:
            raise ValueError(f"Run {run_id} has no GoalSpec; complete Stage 1 (Align) first.")
        approved = self.store.is_approved(
            run_id=run_id,
            target=ApprovalTarget.GOAL_SPEC,
            target_id=spec.spec_id,
            target_hash=spec.content_hash,
        )
        if not approved and spec.status != SpecStatus.CONFIRMED:
            raise ValueError(
                f"GoalSpec {spec.spec_id} ({spec.content_hash}) is not human-approved."
            )
        return spec

    def _synthesize_design(
        self,
        *,
        run_id: str,
        spec: GoalSpec,
        user_prompt: str,
        actor: str,
        trace_name: str,
        auto_approve: bool = False,
        approver: str = "zeus",
        selected_option_id: str | None = None,
        decision_ref: str | None = None,
        max_steps: int = 16,
    ) -> DesignSpec:
        self.store.set_run_status(
            run_id,
            RunStatus.DESIGNING,
            actor="design",
            stage="design",
            detail={"spec_id": spec.spec_id, "spec_hash": spec.content_hash},
        )
        driver, driver_model = self._resolve_driver(run_id)
        trace_path = self._run_dir(run_id) / "traces" / f"{trace_name}.jsonl"

        def stamp_binding(candidate: DesignSpec) -> DesignSpec:
            updates: dict[str, Any] = {
                "spec_id": spec.spec_id,
                "spec_hash": spec.content_hash,
                "status": SpecStatus.AWAITING_HUMAN,
            }
            if selected_option_id is not None:
                updates["selected_option_id"] = selected_option_id
            if decision_ref is not None:
                updates["decision_ref"] = decision_ref
            return candidate.model_copy(update=updates)

        def design_gate(candidate: DesignSpec) -> list[str]:
            return validate_design_spec(candidate, spec, strict_v2=True)

        def raise_exhausted(candidate: DesignSpec, violations: list[str]) -> DesignSpec:
            raise DesignValidationError(violations)

        design = run_structured_turn(
            driver=driver,
            driver_model=driver_model,
            store=self.store,
            run_id=run_id,
            workspace_root=self.workspace_root,
            actor=actor,
            system_prompt=_DESIGN_SYSTEM_PROMPT,
            user_prompt=user_prompt,
            model_cls=DesignSpec,
            trace_path=trace_path,
            max_steps=max_steps,
            max_validation_retries=2,
            validation_header="[DESIGN VALIDATION FAILED]",
            validation_instruction=(
                "Fix every violation and return a valid DesignSpec JSON object."
            ),
            transform=stamp_binding,
            validator=design_gate,
            on_validation_exhausted=raise_exhausted,
        )
        self.store.save_design(run_id, design, actor="design")
        self.store.set_run_status(
            run_id,
            RunStatus.AWAITING_HUMAN,
            actor="design",
            stage="design",
            detail={
                "design_id": design.design_id,
                "design_hash": design.content_hash,
                "module_count": len(design.modules),
            },
        )
        if auto_approve:
            self.approve_design(
                run_id=run_id,
                approver=approver,
                reason="auto_approve flag",
            )
        return design

    def propose_design(
        self,
        run_id: str,
        auto_approve: bool = False,
        approver: str = "zeus",
        max_steps: int = 16,
        *,
        decision: DirectionDecision | None = None,
        selected_option: RouteOption | None = None,
        rejected_options: Sequence[RouteOption] = (),
    ) -> DesignSpec:
        """Draft a DesignSpec, optionally anchored to a Stage 2 DirectionDecision."""
        spec = self._require_confirmed_spec(run_id)
        toolkit = WorkspaceToolkit(self.workspace_root, read_only=True)
        inventory = format_workspace_inventory(toolkit)
        schema_json = json.dumps(DesignSpec.model_json_schema(), ensure_ascii=False)
        deliberation_block = _format_direction_context(
            decision=decision,
            selected_option=selected_option,
            rejected_options=rejected_options,
            challenge_targets=_load_challenge_targets(self._run_dir(run_id)),
        )
        base_prompt = (
            f"Workspace root: {self.workspace_root}\n"
            f"{inventory}\n"
            f"Frozen GoalSpec:\n{spec.model_dump_json(indent=2)}\n\n"
            f"{deliberation_block}"
            f"Set spec_id='{spec.spec_id}' and spec_hash='{spec.content_hash}'.\n"
            f"Return DesignSpec JSON matching schema:\n{schema_json}"
        )
        return self._synthesize_design(
            run_id=run_id,
            spec=spec,
            user_prompt=base_prompt,
            actor="design:architect",
            trace_name="designer",
            auto_approve=auto_approve,
            approver=approver,
            selected_option_id=decision.selected_option_id if decision else None,
            decision_ref=decision.decision_id if decision else None,
            max_steps=max_steps,
        )

    def repair_design(
        self,
        *,
        run_id: str,
        message: str,
        target_id: str | None = None,
        max_steps: int = 16,
    ) -> DesignSpec:
        """Repair the current DesignSpec locally in response to human feedback."""
        spec = self._require_confirmed_spec(run_id)
        current: DesignSpec | None = self.store.get_run(run_id).get("design")
        if current is None:
            raise ValueError(f"Run {run_id} has no DesignSpec to repair.")
        toolkit = WorkspaceToolkit(self.workspace_root, read_only=True)
        inventory = format_workspace_inventory(toolkit)
        schema_json = json.dumps(DesignSpec.model_json_schema(), ensure_ascii=False)
        focus = f"Targeted item id: {target_id}\n" if target_id else ""
        prompt = (
            f"Workspace root: {self.workspace_root}\n"
            f"{inventory}\n"
            f"{focus}"
            f"Human interjection feedback:\n{message.strip()}\n\n"
            "Revise ONLY what is needed to satisfy the feedback while preserving unaffected "
            "modules, interfaces, and chosen direction.\n"
            f"Current DesignSpec:\n{current.model_dump_json(indent=2)}\n\n"
            f"Frozen GoalSpec:\n{spec.model_dump_json(indent=2)}\n\n"
            f"Return DesignSpec JSON matching schema:\n{schema_json}"
        )
        return self._synthesize_design(
            run_id=run_id,
            spec=spec,
            user_prompt=prompt,
            actor="design:repair",
            trace_name="designer_repair",
            selected_option_id=current.selected_option_id,
            decision_ref=current.decision_ref,
            max_steps=max_steps,
        )

    def approve_design(
        self,
        run_id: str,
        approver: str = "zeus",
        reason: str = "",
        *,
        expected_revision: int | None = None,
        expected_target_hash: str | None = None,
    ) -> ApprovalRecord:
        """Freeze the current DesignSpec and record a hash-bound approval."""
        return RunControl(self.store).approve_design(
            run_id=run_id,
            approver=approver,
            reason=reason,
            expected_revision=expected_revision,
            expected_target_hash=expected_target_hash,
        )


__all__ = [
    "DesignStage",
    "DesignValidationError",
    "ExtractionProbe",
    "triage_input",
]
