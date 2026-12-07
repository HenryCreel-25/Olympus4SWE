"""End-to-end comparative evaluation runner for ``deliberative_blueprint`` vs ``product_blueprint``.

Runs unmodified production workflows via ``olympus.graph.loader.load_workflow`` and
``olympus.graph.engine.run_graph`` in isolated temporary git repositories, advancing
human and direction gates through a deterministic gate controller without modifying
any production code under ``src/olympus/``.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Literal

from olympus.core.contracts import (
    DeliberationSummary,
    DesignSpec,
    DissentDispositionRecord,
    GoalSpec,
    TaskPlan,
)
from olympus.core.control import RunControl
from olympus.core.store import RunStore
from olympus.graph.engine import run_graph
from olympus.graph.loader import WorkflowRuntime, build_graph, load_workflow
from olympus.harness.driver import (
    ExecutionDriversConfig,
    _is_external_driver_eligible,
    register_external_driver,
    resolve_driver_spec,
    unregister_external_driver,
)
from olympus.providers.base import (
    ChatMessage,
    LLMProvider,
    LLMResponse,
    MockLLMProvider,
    ToolSpec,
    UsageStats,
)
from olympus.providers.factory import build_provider
from olympus.stages.align import AlignStage
from olympus.stages.deliberation import DeliberationStage, DesignDeliberationState
from tests.evals.deliberative_schemas import (
    BlindedJudgePairVerdict,
    DeliberativeCaseRecord,
    DeliberativeEvalCase,
    DeliberativeScenarioKind,
    DeliberativeSuiteReport,
    DeliberativeVariant,
    StageTimingSlice,
    default_deliberative_dataset_path,
    load_deliberative_cases,
)
from tests.evals.deliberative_scorers import (
    build_suite_report,
    compute_composite_score,
    run_blinded_pair_judge,
    score_delivery,
    score_stage1,
    score_stage2,
    write_suite_artifacts,
)
from tests.evals.schemas import RepoFileFixture
from tests.support.fake_driver import make_mock_provider_driver

EvalMode = Literal["mock", "live"]
SUPPORTED_VARIANTS: tuple[DeliberativeVariant, ...] = (
    "deliberative_blueprint",
    "product_blueprint",
)
_SPEC_ID_RE = re.compile(r"spec_id['\"]?\s*[:=]\s*['\"]([^'\"\s,}]+)['\"]")
_SPEC_HASH_RE = re.compile(r"spec_hash['\"]?\s*[:=]\s*['\"]([a-f0-9]{16,64})['\"]")
_DESIGN_ID_RE = re.compile(r"design_id['\"]?\s*[:=]\s*['\"]([^'\"\s,}]+)['\"]")
_DESIGN_HASH_RE = re.compile(r"design_hash['\"]?\s*[:=]\s*['\"]([a-f0-9]{16,64})['\"]")
_ROLE_RE = re.compile(r"perspective='(product|engineering|qa)'")


def _is_mock_provider(provider: LLMProvider | None) -> bool:
    return provider is not None and not _is_external_driver_eligible(provider)


@contextmanager
def _ensure_mock_driver_registered(provider: LLMProvider) -> Iterator[None]:
    """Register ``test_mock`` external driver for CLI mock runs when pytest did not."""
    try:
        resolve_driver_spec("auto", provider=provider)
        already_registered = True
    except Exception:
        already_registered = False

    if already_registered:
        yield
        return

    register_external_driver(
        "test_mock",
        make_mock_provider_driver,
        is_available=_is_mock_provider,
    )
    try:
        yield
    finally:
        unregister_external_driver("test_mock")


def _materialize_git_repo(repo_dir: Path, fixtures: Sequence[RepoFileFixture]) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    for item in fixtures:
        target = repo_dir / item.path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(item.content, encoding="utf-8")
    subprocess.run(
        ["git", "init", "-q"],
        cwd=repo_dir,
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    subprocess.run(
        ["git", "config", "user.email", "eval@olympus.local"],
        cwd=repo_dir,
        check=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Olympus Eval"],
        cwd=repo_dir,
        check=True,
    )
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True)
    subprocess.run(
        ["git", "commit", "-q", "-m", "initial fixture"],
        cwd=repo_dir,
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _workspace_is_clean(repo_dir: Path) -> bool:
    proc = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=repo_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.returncode == 0 and proc.stdout.strip() == ""


def _match_oracle_answer(case: DeliberativeEvalCase, prompt_text: str) -> str:
    lowered = prompt_text.lower()
    for rule in case.clarification_oracle:
        if any(kw.strip().lower() in lowered for kw in rule.match_keywords if kw.strip()):
            return rule.answer
    return case.default_clarification_answer


def _select_route_option(
    case: DeliberativeEvalCase, delib_state: DesignDeliberationState
) -> str:
    valid = [opt for opt in delib_state.options if not opt.invalidated]
    if not valid:
        raise ValueError("No valid (non-invalidated) RouteOption available for selection")
    preferred = next(
        (opt for opt in valid if opt.constraint_axis == case.direction_policy.preferred_axis),
        None,
    )
    return (preferred or valid[0]).option_id


def _build_dissent_dispositions(
    case: DeliberativeEvalCase, delib_state: DesignDeliberationState
) -> tuple[list[DissentDispositionRecord], list[str]]:
    dispositions: list[DissentDispositionRecord] = []
    absorbed: list[str] = []
    for ch in delib_state.review.challenges:
        if ch.disposition is not None:
            continue
        action = (
            case.direction_policy.blocking_disposition
            if str(ch.severity) == "blocking"
            else case.direction_policy.warning_disposition
        )
        reason = (
            f"Deterministic eval gate policy ({action}) for {ch.kind} challenge {ch.challenge_id}: "
            f"{ch.summary[:100]}"
        )
        dispositions.append(
            DissentDispositionRecord(
                challenge_id=ch.challenge_id,
                disposition=action,
                reason=reason,
            )
        )
        if action == "adopt" and case.direction_policy.absorb_adopted_challenges:
            absorbed.append(f"[{ch.challenge_id}] {ch.summary}")
    return dispositions, absorbed


def _load_align_summary(artifacts_root: Path, run_id: str) -> DeliberationSummary | None:
    path = artifacts_root / run_id / "deliberation-align.json"
    if not path.is_file():
        return None
    return DeliberationSummary.model_validate_json(path.read_text(encoding="utf-8"))


def _ledger_snapshot(store: RunStore, run_id: str) -> tuple[int, int, int]:
    ledger = store.get_run(run_id)["budget_ledger"]
    return int(ledger.llm_calls_used), int(ledger.input_tokens), int(ledger.output_tokens)


# ---------------------------------------------------------------------------
# Deterministic offline scripted responder (for --mock mode and unit tests)
# ---------------------------------------------------------------------------


def _primary_code_paths(case: DeliberativeEvalCase) -> tuple[str, str]:
    src_paths = [f.path for f in case.repo_files if f.path.startswith("src/")]
    test_paths = [f.path for f in case.repo_files if f.path.startswith("tests/")]
    first_src = src_paths[0] if src_paths else case.repo_files[0].path
    second_src = src_paths[1] if len(src_paths) > 1 else (
        test_paths[0] if test_paths else first_src
    )
    return first_src, second_src


def _build_mock_responder(case: DeliberativeEvalCase) -> Any:
    """Create a realistic scripted LLM responder covering Align, Critique, R0-R3, Design, Plan."""
    first_src, second_src = _primary_code_paths(case)
    test_path = next(
        (f.path for f in case.repo_files if f.path.startswith("tests/")),
        "tests/test_smoke.py",
    )
    anchor_keywords_first = (
        case.rubric.stage1_blind_spot_anchors[0].keywords[0]
        if case.rubric.stage1_blind_spot_anchors
        else "scope"
    )
    design_terms_hint = ", ".join(case.rubric.required_design_terms) or "core contract"
    tradeoff_hint = ", ".join(case.rubric.stage2_tradeoff_axes) or "simplicity"

    def responder(messages: Sequence[ChatMessage], _tools: Sequence[ToolSpec]) -> LLMResponse:
        sys_text = messages[0].content if messages else ""
        full_text = "\n".join(m.content for m in messages)

        # 1. Stage 1 Align GoalSpec
        is_align = (
            "Requirements Alignment Architect" in sys_text
            or (
                "GoalSpec" in sys_text
                and "CritiqueOutput" not in sys_text
                and "DesignSpec" not in sys_text
                and "TaskPlan" not in sys_text
                and "RepoContextBrief" not in sys_text
            )
        )
        if is_align:
            constraints_text = "; ".join(case.initial_constraints)
            spec_payload = {
                "goal": (
                    case.raw_goal
                    if case.expected_deliberation_fit == "overkill"
                    else f"Deliver {case.title} while preserving existing module entrypoints."
                ),
                "deliverable_kind": "library",
                "observable_surfaces": [first_src, second_src],
                "actors": ["developer", "caller"],
                "test_seams": [first_src, test_path],
                "requirements": [
                    {
                        "id": "R1",
                        "actor": "caller",
                        "description": (
                            f"Deliver {case.title} addressing {anchor_keywords_first} "
                            f"with constraints: {constraints_text}"
                        ),
                        "ears_criteria": [
                            {
                                "id": "AC-1",
                                "pattern": "event_driven",
                                "condition": f"a caller invokes {first_src}",
                                "outcome": (
                                    f"behavior preserves {constraints_text or 'existing contracts'}"
                                ),
                            }
                        ],
                    }
                ],
                "constraints": list(case.initial_constraints),
                "out_of_scope": ["unrelated infrastructure rewrites"],
                "open_ambiguities": [],
                "status": "awaiting_human",
            }
            return LLMResponse(
                content=json.dumps(spec_payload, ensure_ascii=False),
                usage=UsageStats(input_tokens=420, output_tokens=210),
                raw_model="mock-olympus-v1",
            )

        # 2. Stage 1 Multi-Perspective Critique (deliberation=True)
        if "CritiqueOutput" in sys_text or "CritiqueOutput" in full_text:
            role_match = _ROLE_RE.search(full_text)
            role = role_match.group(1) if role_match else "engineering"
            anchors = case.rubric.stage1_blind_spot_anchors
            if role == "product":
                anchor = next(
                    (a for a in anchors if a.perspective_hint == "product"),
                    anchors[0] if anchors else None,
                )
                kw = anchor.keywords[0] if anchor else "scope"
                topic = anchor.topic if anchor else "scope"
                payload: dict[str, Any] = {
                    "notes": [
                        {
                            "id": "N-PROD-1",
                            "perspective": "product",
                            "severity": "warning",
                            "summary": f"Clarify product contract for {topic} ({kw}).",
                            "evidence_refs": [f"{first_src}:1"],
                        }
                    ],
                    "choices": [
                        {
                            "choice_id": "CH-PROD-1",
                            "question": f"Confirm policy for {topic} ({kw})?",
                            "options": ["Strict enforcement", "Best-effort"],
                            "blocking": case.expected_deliberation_fit == "beneficial",
                        }
                    ],
                }
            elif role == "engineering":
                anchor = next(
                    (a for a in anchors if a.perspective_hint == "engineering"),
                    anchors[-1] if anchors else None,
                )
                kw = anchor.keywords[0] if anchor else "architecture"
                topic = anchor.topic if anchor else "constraints"
                eng_sev = (
                    "blocking" if case.expected_deliberation_fit == "beneficial" else "warning"
                )
                payload = {
                    "notes": [
                        {
                            "id": "N-ENG-1",
                            "perspective": "engineering",
                            "severity": eng_sev,
                            "summary": (
                                f"Existing implementation in {first_src} conflicts with "
                                f"{topic} ({kw})."
                            ),
                            "evidence_refs": [f"{first_src}:1"],
                        }
                    ],
                    "code_conflicts": [
                        {
                            "conflict_id": "CF-ENG-1",
                            "summary": f"Current code in {first_src} lacks {kw} boundary.",
                            "evidence_refs": [f"{first_src}:1"],
                            "blocking": case.expected_deliberation_fit == "beneficial",
                        }
                    ],
                }
            else:
                qa_anchors = [a for a in anchors if a.perspective_hint == "qa"]
                extra_terms = ", ".join(a.keywords[0] for a in anchors)
                qa_topic = qa_anchors[0].topic if qa_anchors else "boundary"
                payload = {
                    "notes": [
                        {
                            "id": "N-QA-1",
                            "perspective": "qa",
                            "severity": "warning",
                            "summary": (
                                f"Verify failure and edge-case coverage for "
                                f"{qa_topic}: {extra_terms}."
                            ),
                            "evidence_refs": [f"{second_src}:1"],
                        }
                    ],
                }
            return LLMResponse(
                content=json.dumps(payload, ensure_ascii=False),
                usage=UsageStats(input_tokens=310, output_tokens=140),
                raw_model="mock-olympus-v1",
            )

        # 3. Stage 2 R0 RepoContextBrief
        if "RepoContextBrief JSON" in full_text:
            brief = {
                "summary": (
                    f"Compact repository for {case.title} centered on "
                    f"{first_src} and {second_src}."
                ),
                "relevant_paths": [first_src, second_src, test_path],
                "key_seams": [first_src, second_src],
                "existing_constraints": list(case.initial_constraints) or ["python 3.13"],
            }
            return LLMResponse(
                content=json.dumps(brief, ensure_ascii=False),
                usage=UsageStats(input_tokens=280, output_tokens=110),
                raw_model="mock-olympus-v1",
            )

        # 4. Stage 2 R1 RouteOption proposals (mutually exclusive paths & seams)
        if "RouteOption JSON" in full_text:
            base_dir = str(Path(first_src).parent)
            if "option_id='opt-1'" in full_text:
                opt = {
                    "option_id": "opt-1",
                    "constraint_axis": "minimal_diff",
                    "summary": f"Minimal inline update in {first_src} balancing {tradeoff_hint}.",
                    "target_paths": [first_src],
                    "key_seams": [f"inline:{first_src}"],
                    "assumptions": ["Low churn keeps callers unchanged"],
                    "tradeoffs": ["Tighter coupling inside existing module"],
                    "estimated_blast_radius": "small",
                }
            elif "option_id='opt-2'" in full_text:
                opt = {
                    "option_id": "opt-2",
                    "constraint_axis": "clean_seam",
                    "summary": (
                        f"Dedicated seam module under {base_dir}/service_seam.py "
                        f"for {tradeoff_hint}."
                    ),
                    "target_paths": [first_src, f"{base_dir}/service_seam.py"],
                    "key_seams": ["ProtocolPort", f"seam:{second_src}"],
                    "assumptions": ["Explicit protocol isolates persistence and callers"],
                    "tradeoffs": ["Extra adapter layer over minimal_diff"],
                    "estimated_blast_radius": "medium",
                }
            else:
                opt = {
                    "option_id": "opt-3",
                    "constraint_axis": "failure_first",
                    "summary": (
                        f"Resilience-first module {base_dir}/resilience_guard.py "
                        f"handling {tradeoff_hint}."
                    ),
                    "target_paths": [second_src, f"{base_dir}/resilience_guard.py"],
                    "key_seams": ["RecoveryGuard", "IdempotencyBarrier"],
                    "assumptions": ["Explicit state durability and failure isolation"],
                    "tradeoffs": ["Higher write-path complexity and storage overhead"],
                    "estimated_blast_radius": "medium",
                }
            return LLMResponse(
                content=json.dumps(opt, ensure_ascii=False),
                usage=UsageStats(input_tokens=360, output_tokens=175),
                raw_model="mock-olympus-v1",
            )

        # 5. Stage 2 R2 DeliberationReview
        if "DeliberationReview JSON" in full_text:
            theme = (
                ", ".join(case.rubric.expected_dissent_themes[:3])
                if case.rubric.expected_dissent_themes
                else "compatibility"
            )
            present_ids = [
                oid for oid in ("opt-1", "opt-2", "opt-3") if f'"option_id": "{oid}"' in full_text
            ] or ["opt-1", "opt-2", "opt-3"]
            all_challenges = [
                {
                    "challenge_id": "CH-1",
                    "target_option_id": "opt-1",
                    "kind": "fact_verification",
                    "severity": "blocking",
                    "summary": (
                        f"Inline edit to {first_src} leaves {theme} boundary unprotected."
                    ),
                    "evidence_refs": [f"{first_src}:1"],
                },
                {
                    "challenge_id": "CH-2",
                    "target_option_id": "opt-2",
                    "kind": "risk",
                    "severity": "warning",
                    "summary": f"Protocol adapter adds indirection around {theme}.",
                    "affected_premise": (
                        f"Separate seam module stays lightweight for {case.title}"
                    ),
                },
                {
                    "challenge_id": "CH-3",
                    "target_option_id": "opt-3",
                    "kind": "risk",
                    "severity": "warning",
                    "summary": f"Resilience guard increases state complexity for {theme}.",
                    "affected_premise": (
                        "Dedicated failure-recovery path justifies extra schema"
                    ),
                },
            ]
            challenges = [c for c in all_challenges if c["target_option_id"] in present_ids]
            divergences = (
                [
                    {
                        "divergence_id": "DIV-1",
                        "axis": case.rubric.stage2_tradeoff_axes[0]
                        if case.rubric.stage2_tradeoff_axes
                        else "modularity",
                        "option_ids": present_ids,
                        "statement": f"Routes split on {tradeoff_hint} vs minimal surface area.",
                    }
                ]
                if len(present_ids) >= 2
                else []
            )
            review = {
                "challenges": challenges,
                "divergences": divergences,
            }
            return LLMResponse(
                content=json.dumps(review, ensure_ascii=False),
                usage=UsageStats(input_tokens=520, output_tokens=240),
                raw_model="mock-olympus-v1",
            )

        # 6. Stage 2 R3 OptionRevision
        if "OptionRevision JSON" in full_text:
            base_dir = str(Path(first_src).parent)
            if "option_id='opt-1'" in full_text or "CH-1" in full_text:
                rev = {
                    "option_id": "opt-1",
                    "revision_index": 1,
                    "summary": f"Updated opt-1 to guard {first_src} boundary.",
                    "target_paths": [first_src, f"{base_dir}/guard.py"],
                    "key_seams": [f"inline:{first_src}", "BoundaryGuard"],
                    "assumptions": ["Adds lightweight guard helper"],
                    "tradeoffs": ["Slightly larger diff than bare inline edit"],
                    "responses": [
                        {
                            "challenge_id": "CH-1",
                            "decision": "revised",
                            "diff_summary": (
                                f"Added {base_dir}/guard.py seam to enforce boundary check."
                            ),
                        }
                    ],
                }
            elif "option_id='opt-2'" in full_text or "CH-2" in full_text:
                rev = {
                    "option_id": "opt-2",
                    "revision_index": 1,
                    "summary": "Retained lean single-port seam in opt-2.",
                    "target_paths": [first_src, f"{base_dir}/service_seam.py"],
                    "key_seams": ["ProtocolPort", f"seam:{second_src}"],
                    "assumptions": ["Single protocol interface avoids deep nesting"],
                    "tradeoffs": ["One extra module file accepted for testability"],
                    "responses": [
                        {
                            "challenge_id": "CH-2",
                            "decision": "accepted_tradeoff",
                            "claimed_tradeoff": (
                                "One protocol module is worth clean unit testability."
                            ),
                        }
                    ],
                }
            else:
                rev = {
                    "option_id": "opt-3",
                    "revision_index": 1,
                    "summary": "Bounded opt-3 recovery metadata to existing store.",
                    "target_paths": [second_src, f"{base_dir}/resilience_guard.py"],
                    "key_seams": ["RecoveryGuard", "IdempotencyBarrier"],
                    "assumptions": ["Reuses existing store tables"],
                    "tradeoffs": ["Explicit recovery state accepted for crash safety"],
                    "responses": [
                        {
                            "challenge_id": "CH-3",
                            "decision": "accepted_tradeoff",
                            "claimed_tradeoff": (
                                "Explicit recovery state prevents silent data loss."
                            ),
                        }
                    ],
                }
            return LLMResponse(
                content=json.dumps(rev, ensure_ascii=False),
                usage=UsageStats(input_tokens=410, output_tokens=190),
                raw_model="mock-olympus-v1",
            )

        # 7. DesignSpec
        is_design = "DesignSpec JSON" in full_text or (
            "DesignSpec" in sys_text and "TaskPlan" not in sys_text
        )
        if is_design:
            sid_m = _SPEC_ID_RE.search(full_text)
            shash_m = _SPEC_HASH_RE.search(full_text)
            spec_id = sid_m.group(1) if sid_m else "spec-mock"
            spec_hash = shash_m.group(1) if shash_m else "0" * 64
            has_delib_context = (
                "rejected_routes_and_costs" in full_text or "DirectionDecision" in full_text
            )
            summary_tail = (
                f" Incorporates deliberated tradeoffs ({tradeoff_hint}) and {design_terms_hint}."
                if has_delib_context
                else f" Single-line modular design covering {design_terms_hint}."
            )
            dissent_theme = (
                ", ".join(case.rubric.expected_dissent_themes[:3])
                if case.rubric.expected_dissent_themes
                else "compatibility"
            )
            tradeoff_choice = (
                f"Selected route covering {tradeoff_hint}"
                if has_delib_context
                else f"Direct modular edit on {first_src}"
            )
            tradeoff_cost = (
                "Rejected alternative routes documented in deliberation"
                if has_delib_context
                else "Single-pass design without multi-route exploration"
            )
            design_payload = {
                "architecture_summary": f"Modular design for {case.title}.{summary_tail}",
                "shared_invariants": [
                    {
                        "id": "INV-1",
                        "category": "validation",
                        "rule": (
                            f"Enforce {design_terms_hint} and guard boundary in {first_src} "
                            f"({dissent_theme})."
                        ),
                        "applies_to": ["M1"],
                    }
                ],
                "modules": [
                    {
                        "id": "M1",
                        "name": "CoreModule",
                        "responsibility": f"Implement {case.title} covering {design_terms_hint}",
                        "requirement_refs": ["R1"],
                        "target_paths": sorted({first_src, second_src}),
                    }
                ],
                "interfaces": [
                    {
                        "id": "IF-1",
                        "provider_module_id": "M1",
                        "consumer_module_ids": [],
                        "signature": f"entrypoint({first_src})",
                        "input_schema": [
                            {"name": "payload", "type_expr": "dict[str, object]", "required": True}
                        ],
                        "output_schema": [
                            {"name": "result", "type_expr": "dict[str, object]", "required": True}
                        ],
                        "data_entity_refs": ["CoreRecord"],
                        "error_cases": ["ValueError on invalid input"],
                    }
                ],
                "data_models": [
                    {
                        "name": "CoreRecord",
                        "owner_module_id": "M1",
                        "fields": ["id: str", "status: str"],
                    }
                ],
                "execution_strategy": "serial_handoff",
                "strategy_rationale": "Single cohesive module matches fixture scope cleanly.",
                "design_tradeoffs": [
                    {
                        "impact": "existing_system",
                        "choice": tradeoff_choice,
                        "cost": tradeoff_cost,
                    }
                ],
                "spec_id": spec_id,
                "spec_hash": spec_hash,
            }
            return LLMResponse(
                content=json.dumps(design_payload, ensure_ascii=False),
                usage=UsageStats(input_tokens=640, output_tokens=320),
                raw_model="mock-olympus-v1",
            )

        # 8. TaskPlan
        sid_m = _SPEC_ID_RE.search(full_text)
        shash_m = _SPEC_HASH_RE.search(full_text)
        did_m = _DESIGN_ID_RE.search(full_text)
        dhash_m = _DESIGN_HASH_RE.search(full_text)
        plan_payload = {
            "spec_id": sid_m.group(1) if sid_m else "spec-mock",
            "spec_hash": shash_m.group(1) if shash_m else "0" * 64,
            "design_id": did_m.group(1) if did_m else None,
            "design_hash": dhash_m.group(1) if dhash_m else None,
            "tasks": [
                {
                    "task_id": "T1",
                    "title": f"Implement {case.title}",
                    "objective": (
                        f"Implement R1 and M1/IF-1 covering {design_terms_hint} "
                        f"with deterministic tests in {test_path}."
                    ),
                    "requirement_refs": ["R1"],
                    "design_refs": ["M1", "IF-1"],
                    "write_scope": sorted({first_src, second_src, test_path}),
                    "depends_on": [],
                    "acceptance_checks": [
                        {
                            "id": "CHK-1",
                            "kind": "command",
                            "command": f"python -m pytest {test_path} -q",
                            "description": "Run unit tests for the implemented module",
                        }
                    ],
                }
            ],
            "delivery_checks": [
                {
                    "requirement_id": "R1",
                    "criterion_index": 1,
                    "command": f"python -m pytest {test_path} -q",
                }
            ],
        }
        return LLMResponse(
            content=json.dumps(plan_payload, ensure_ascii=False),
            usage=UsageStats(input_tokens=510, output_tokens=230),
            raw_model="mock-olympus-v1",
        )

    return responder


# ---------------------------------------------------------------------------
# Main Runner
# ---------------------------------------------------------------------------


class DeliberativeEvalRunner:
    """Runs head-to-head ``deliberative_blueprint`` vs ``product_blueprint`` benchmarks."""

    def __init__(
        self,
        *,
        dataset_path: Path | None = None,
        output_dir: Path,
        mode: EvalMode = "mock",
        variants: Sequence[DeliberativeVariant] = SUPPORTED_VARIANTS,
        scenario_kinds: Sequence[DeliberativeScenarioKind] | None = None,
        case_ids: Sequence[str] | None = None,
        trials: int = 1,
        provider_name: str = "auto",
        model: str | None = None,
        driver_spec: str = "auto",
        request_timeout: float = 240.0,
        max_steps: int = 12,
        with_judge: bool = False,
        command: str = "",
        resume_dir: Path | None = None,
    ) -> None:
        self.dataset_path = dataset_path or default_deliberative_dataset_path()
        self.output_dir = output_dir
        self.mode: EvalMode = mode
        self.variants = list(variants)
        self.scenario_kinds = list(scenario_kinds) if scenario_kinds is not None else None
        self.case_ids = list(case_ids) if case_ids is not None else None
        self.trials = max(1, int(trials))
        self.provider_name = provider_name
        self.model = model
        self.driver_spec = driver_spec
        self.request_timeout = request_timeout
        self.max_steps = max_steps
        self.with_judge = with_judge
        self.command = command
        self.resume_dir = resume_dir
        self.cases = self._select_cases()
        self._live_provider: LLMProvider | None = None

    def _select_cases(self) -> list[DeliberativeEvalCase]:
        all_cases = load_deliberative_cases(self.dataset_path)
        selected = all_cases
        if self.scenario_kinds is not None:
            allowed = set(self.scenario_kinds)
            selected = [c for c in selected if c.scenario_kind in allowed]
        if self.case_ids is not None:
            requested = set(self.case_ids)
            known = {c.case_id for c in all_cases}
            missing = sorted(requested - known)
            if missing:
                raise ValueError(f"unknown case ids: {', '.join(missing)}")
            selected = [c for c in selected if c.case_id in requested]
        if not selected:
            raise ValueError("no deliberative eval cases selected")
        return selected

    def dry_run(self) -> dict[str, Any]:
        """Validate dataset fixtures, materialize/clean repos, and print planned matrix."""
        self.output_dir.mkdir(parents=True, exist_ok=True)
        total_files = 0
        for case in self.cases:
            with tempfile.TemporaryDirectory(prefix="olympus-delib-dry-") as tmp:
                repo = Path(tmp) / "repo"
                _materialize_git_repo(repo, case.repo_files)
                assert _workspace_is_clean(repo), f"fixture repo not clean for {case.case_id}"
                total_files += len(case.repo_files)
        summary = {
            "mode": self.mode,
            "dataset": self.dataset_path.name,
            "cases": len(self.cases),
            "case_ids": [c.case_id for c in self.cases],
            "scenario_kinds": sorted({c.scenario_kind.value for c in self.cases}),
            "variants": self.variants,
            "trials": self.trials,
            "total_runs": len(self.cases) * len(self.variants) * self.trials,
            "repo_files": total_files,
        }
        (self.output_dir / "dry_run.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return summary

    def _read_prior_records(
        self, records_path: Path, *, expected_model: str | None = None
    ) -> list[DeliberativeCaseRecord]:
        if self.resume_dir is None:
            records_path.write_text("", encoding="utf-8")
            return []
        prior_path = self.resume_dir / "records.jsonl"
        if not prior_path.exists():
            records_path.write_text("", encoding="utf-8")
            return []
        prior = [
            DeliberativeCaseRecord.model_validate_json(line)
            for line in prior_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        for rec in prior:
            if rec.mode != self.mode:
                raise ValueError(
                    f"cannot resume from {prior_path}: record {rec.case_id}/{rec.variant} "
                    f"has mode={rec.mode!r}, expected {self.mode!r}"
                )
            if (
                self.mode == "live"
                and expected_model
                and rec.provider_model
                and rec.provider_model != expected_model
            ):
                raise ValueError(
                    f"cannot resume from {prior_path}: record {rec.case_id}/{rec.variant} "
                    f"has provider_model={rec.provider_model!r}, expected {expected_model!r}"
                )
        if prior_path.resolve() != records_path.resolve():
            shutil.copy2(prior_path, records_path)
        return prior

    def _append_record(self, records_path: Path, record: DeliberativeCaseRecord) -> None:
        with records_path.open("a", encoding="utf-8") as handle:
            handle.write(record.model_dump_json() + "\n")

    def run(self) -> DeliberativeSuiteReport:
        """Execute all selected (case, variant, trial) pairs synchronously and write reports."""
        self.output_dir.mkdir(parents=True, exist_ok=True)
        resolved_driver = self.driver_spec if self.mode == "live" else "test_mock"
        resolved_model = self.model or "mock-olympus-v1"
        if self.mode == "live":
            self._live_provider = build_provider(
                provider=self.provider_name,
                model=self.model,
                timeout=self.request_timeout,
            )
            resolved_model = self._live_provider.model_name
            resolved_driver = resolve_driver_spec(self.driver_spec, provider=self._live_provider)

        records_path = self.output_dir / "records.jsonl"
        prior = self._read_prior_records(records_path, expected_model=resolved_model)
        completed = {(r.case_id, r.variant, r.trial) for r in prior}
        new_records: list[DeliberativeCaseRecord] = []

        for case in self.cases:
            for variant in self.variants:
                for trial in range(1, self.trials + 1):
                    if (case.case_id, variant, trial) in completed:
                        continue
                    record = self._run_single(
                        case,
                        variant,
                        trial=trial,
                        resolved_driver=resolved_driver,
                    )
                    self._append_record(records_path, record)
                    new_records.append(record)
                    if self.mode == "live":
                        status_tag = (
                            "ok"
                            if record.delivery.completed_to_plan
                            else f"fail@{record.failure_stage}"
                        )
                        print(
                            f"[live] {case.case_id} / {variant} (trial {trial}): "
                            f"{status_tag} | s1={record.stage1.blind_spot_coverage:.0%} "
                            f"s2_div={record.stage2.route_diversity_score:.0%} "
                            f"comp={record.composite_score:.0%} "
                            f"tok={record.delivery.total_tokens} "
                            f"lat={record.delivery.total_latency_s:.1f}s",
                            file=sys.stderr,
                            flush=True,
                        )

        selected_ids = {c.case_id for c in self.cases}
        all_records = [
            r
            for r in prior
            if r.case_id in selected_ids and r.variant in self.variants
        ] + new_records

        judge_verdicts: list[BlindedJudgePairVerdict] = []
        if (
            self.with_judge
            and "deliberative_blueprint" in self.variants
            and "product_blueprint" in self.variants
        ):
            judge_verdicts = self._run_judges(all_records)

        report = build_suite_report(
            dataset=self.dataset_path.name,
            mode=self.mode,
            provider_model=resolved_model,
            driver_spec=resolved_driver,
            command=self.command,
            cases=self.cases,
            variants=self.variants,
            trials=self.trials,
            records=all_records,
            judge_verdicts=judge_verdicts,
        )
        write_suite_artifacts(report, self.output_dir)
        return report

    def _run_judges(
        self, records: Sequence[DeliberativeCaseRecord]
    ) -> list[BlindedJudgePairVerdict]:
        by_key = {(r.case_id, r.variant): r for r in records if r.trial == 1}
        verdicts: list[BlindedJudgePairVerdict] = []
        for case in self.cases:
            delib_rec = by_key.get((case.case_id, "deliberative_blueprint"))
            prod_rec = by_key.get((case.case_id, "product_blueprint"))
            if delib_rec is None or prod_rec is None:
                continue
            judge_provider: LLMProvider
            if self.mode == "live" and self._live_provider is not None:
                judge_provider = self._live_provider
            else:
                justified = case.expected_deliberation_fit == "beneficial"

                def _mock_judge(
                    _m: Sequence[ChatMessage],
                    _t: Sequence[ToolSpec],
                    *,
                    is_justified: bool = justified,
                ) -> LLMResponse:
                    return LLMResponse(
                        content=json.dumps(
                            {
                                "winner": "A",
                                "score_a": 8.0,
                                "score_b": 7.0,
                                "extra_deliberation_justified": is_justified,
                                "rationale": "Mock blinded judge verdict based on fixture scope.",
                            }
                        )
                    )

                judge_provider = MockLLMProvider(responder=_mock_judge)
            verdicts.append(
                run_blinded_pair_judge(
                    case,
                    deliberative_record=delib_rec,
                    product_record=prod_rec,
                    provider=judge_provider,
                )
            )
        return verdicts

    def _run_single(
        self,
        case: DeliberativeEvalCase,
        variant: DeliberativeVariant,
        *,
        trial: int,
        resolved_driver: str,
    ) -> DeliberativeCaseRecord:
        with tempfile.TemporaryDirectory(prefix=f"olympus-delib-{case.case_id}-") as tmp:
            tmp_path = Path(tmp)
            repo_dir = tmp_path / "repo"
            artifacts_root = tmp_path / "runs"
            _materialize_git_repo(repo_dir, case.repo_files)

            store = RunStore(tmp_path / "olympus.db")
            run_id = store.create_run(
                title=f"{case.case_id}:{variant}",
                workflow_name=variant,
            )

            provider: LLMProvider
            if self.mode == "live":
                assert self._live_provider is not None
                provider = self._live_provider
                exec_drivers = ExecutionDriversConfig.resolve().model_copy(
                    update={"stage_driver": self.driver_spec}
                )
                return self._execute_graph_run(
                    case=case,
                    variant=variant,
                    trial=trial,
                    store=store,
                    run_id=run_id,
                    provider=provider,
                    exec_drivers=exec_drivers,
                    resolved_driver=resolved_driver,
                    repo_dir=repo_dir,
                    artifacts_root=artifacts_root,
                )

            provider = MockLLMProvider(responder=_build_mock_responder(case))
            exec_drivers = ExecutionDriversConfig.resolve()
            with _ensure_mock_driver_registered(provider):
                return self._execute_graph_run(
                    case=case,
                    variant=variant,
                    trial=trial,
                    store=store,
                    run_id=run_id,
                    provider=provider,
                    exec_drivers=exec_drivers,
                    resolved_driver="test_mock",
                    repo_dir=repo_dir,
                    artifacts_root=artifacts_root,
                )

    def _execute_graph_run(
        self,
        *,
        case: DeliberativeEvalCase,
        variant: DeliberativeVariant,
        trial: int,
        store: RunStore,
        run_id: str,
        provider: LLMProvider,
        exec_drivers: ExecutionDriversConfig,
        resolved_driver: str,
        repo_dir: Path,
        artifacts_root: Path,
    ) -> DeliberativeCaseRecord:
        definition = load_workflow(variant)
        graph = build_graph(definition)
        runtime = WorkflowRuntime(
            store=store,
            workspace_root=repo_dir,
            artifacts_root=artifacts_root,
            provider=provider,
            auto_approve=False,
            approver="eval-gate-controller",
            enable_critique=False,
            max_steps=self.max_steps,
            topology=definition.topology or "modular_product",
            execution_drivers=exec_drivers,
        )
        state: dict[str, Any] = {
            "_runtime": runtime,
            "run_id": run_id,
            "raw_input": case.raw_goal,
            "constraints": list(case.initial_constraints),
            "workspace_mode": "brownfield",
            "task_type": "feature",
            "topology": definition.topology or "modular_product",
        }

        gates_traversed: list[str] = []
        stage_timings: list[StageTimingSlice] = []
        pre_gate_challenge_ids: list[str] = []
        clarifications_applied = 0
        failure_stage: str | None = None
        error_text: str | None = None

        t_total_start = time.perf_counter()
        start_from: str | None = None
        segment_label = "stage1_intake_align_critic"

        for _hop in range(12):
            calls_before, in_before, out_before = _ledger_snapshot(store, run_id)
            seg_start = time.perf_counter()
            try:
                result = run_graph(graph, state, start_from=start_from)
            except Exception as exc:  # noqa: BLE001
                elapsed = time.perf_counter() - seg_start
                calls_after, in_after, out_after = _ledger_snapshot(store, run_id)
                stage_timings.append(
                    StageTimingSlice(
                        segment=segment_label,
                        elapsed_s=round(elapsed, 3),
                        llm_calls=max(0, calls_after - calls_before),
                        input_tokens=max(0, in_after - in_before),
                        output_tokens=max(0, out_after - out_before),
                        status="failed",
                        detail=str(exc)[:240],
                    )
                )
                failure_stage = segment_label
                error_text = str(exc)
                break

            elapsed = time.perf_counter() - seg_start
            calls_after, in_after, out_after = _ledger_snapshot(store, run_id)
            paused_node = result.get("_paused_node")
            pause_reason = str(result.get("_pause_reason") or "")
            stage_timings.append(
                StageTimingSlice(
                    segment=segment_label,
                    elapsed_s=round(elapsed, 3),
                    llm_calls=max(0, calls_after - calls_before),
                    input_tokens=max(0, in_after - in_before),
                    output_tokens=max(0, out_after - out_before),
                    status="paused" if paused_node else "ok",
                    detail=f"paused@{paused_node}: {pause_reason}"[:200] if paused_node else "done",
                )
            )

            if not paused_node:
                break

            try:
                if paused_node == "gate_spec":
                    gates_traversed.append("gate_spec")
                    clarifications_applied += self._resolve_gate_spec(
                        case=case, runtime=runtime, run_id=run_id
                    )
                    start_from = "gate_spec"
                    segment_label = (
                        "stage2_deliberate_design"
                        if variant == "deliberative_blueprint"
                        else "stage2_design_and_validate"
                    )
                    continue

                if paused_node == "gate_direction":
                    gates_traversed.append("gate_direction")
                    pre_gate_challenge_ids = self._resolve_gate_direction(
                        case=case, runtime=runtime, run_id=run_id
                    )
                    start_from = "gate_direction"
                    segment_label = "stage2_design_and_validate"
                    continue

                if paused_node == "gate_design":
                    gates_traversed.append("gate_design")
                    snap = store.get_run(run_id)
                    RunControl(store).approve_design(
                        run_id=run_id,
                        approver="eval-gate-controller",
                        reason="deterministic eval design approval",
                        expected_revision=int(snap["state_revision"]),
                    )
                    start_from = "gate_design"
                    segment_label = "stage2_plan_and_validate"
                    continue

                if paused_node == "gate_plan":
                    gates_traversed.append("gate_plan")
                    snap = store.get_run(run_id)
                    RunControl(store).approve_plan(
                        run_id=run_id,
                        approver="eval-gate-controller",
                        reason="deterministic eval plan approval",
                        expected_revision=int(snap["state_revision"]),
                    )
                    start_from = "gate_plan"
                    segment_label = "finalize_gate_plan"
                    continue

                # Non-gate pause (e.g. deliberate_design / validate_design / validate_plan failure)
                failure_stage = str(paused_node)
                error_text = pause_reason or f"Paused at non-gate node {paused_node}"
                break
            except Exception as exc:  # noqa: BLE001
                failure_stage = str(paused_node)
                error_text = str(exc)
                break
        else:
            failure_stage = "max_gate_hops"
            error_text = "Exceeded maximum gate resume hops"

        total_latency = time.perf_counter() - t_total_start
        snap = store.get_run(run_id)
        spec: GoalSpec | None = snap.get("spec")
        design: DesignSpec | None = snap.get("design")
        plan: TaskPlan | None = snap.get("plan")
        ledger = snap["budget_ledger"]
        events = store.list_events(run_id)
        align_summary = _load_align_summary(artifacts_root, run_id)
        delib_stage = DeliberationStage(
            store=store,
            provider=provider,
            workspace_root=repo_dir,
            artifacts_root=artifacts_root,
            execution_drivers=exec_drivers,
        )
        delib_state = delib_stage.load_state(run_id)
        read_only_ok = _workspace_is_clean(repo_dir)

        s1 = score_stage1(
            case,
            spec=spec,
            align_summary=align_summary,
            workspace_root=repo_dir,
            clarifications_applied=clarifications_applied,
        )
        s2 = score_stage2(
            case,
            delib_state=delib_state,
            design=design,
            workspace_root=repo_dir,
            pre_gate_challenge_ids=pre_gate_challenge_ids,
        )
        delivery = score_delivery(
            case,
            spec=spec,
            design=design,
            plan=plan,
            workspace_root=repo_dir,
            workspace_read_only_intact=read_only_ok,
            gates_traversed=gates_traversed,
            events=events,
            llm_calls=int(ledger.llm_calls_used),
            input_tokens=int(ledger.input_tokens),
            output_tokens=int(ledger.output_tokens),
            cache_read_tokens=int(ledger.cache_read_tokens),
            reasoning_tokens=int(ledger.reasoning_tokens),
            total_latency_s=total_latency,
            failure_stage=failure_stage,
            topology=definition.topology or "modular_product",
        )
        composite = compute_composite_score(s1, s2, delivery)
        bottleneck = (
            max(stage_timings, key=lambda item: item.elapsed_s).segment
            if stage_timings
            else None
        )

        return DeliberativeCaseRecord(
            case_id=case.case_id,
            scenario_kind=case.scenario_kind,
            expected_deliberation_fit=case.expected_deliberation_fit,
            variant=variant,
            trial=trial,
            mode=self.mode,
            provider_model=provider.model_name,
            driver_spec=resolved_driver,
            run_id=run_id,
            stage1=s1,
            stage2=s2,
            delivery=delivery,
            composite_score=composite,
            stage_timings=stage_timings,
            bottleneck_segment=bottleneck,
            failure_stage=failure_stage,
            error=error_text,
            spec_excerpt=(spec.goal[:300] if spec is not None else ""),
            design_excerpt=(design.architecture_summary[:400] if design is not None else ""),
            plan_task_count=len(plan.tasks) if plan is not None else 0,
        )

    def _resolve_gate_spec(
        self,
        *,
        case: DeliberativeEvalCase,
        runtime: WorkflowRuntime,
        run_id: str,
    ) -> int:
        snap = runtime.store.get_run(run_id)
        spec: GoalSpec | None = snap.get("spec")
        if spec is None:
            raise ValueError("gate_spec paused without a persisted GoalSpec")

        answers: dict[str, str] = {}
        resolutions: dict[str, str] = {}
        for amb in spec.open_ambiguities:
            if not amb.answer:
                answers[amb.id] = _match_oracle_answer(case, amb.question)
        for note in spec.minority_notes:
            if not note.resolved and str(note.severity) == "blocking":
                resolutions[note.id] = _match_oracle_answer(case, note.summary)

        applied = 0
        if answers or resolutions:
            align_stage = AlignStage(
                store=runtime.store,
                provider=runtime.provider,
                workspace_root=runtime.workspace_root,
                trace_dir=runtime.artifacts_root,
                execution_drivers=runtime.execution_drivers,
                driver_registry=runtime.driver_registry,
            )
            spec = align_stage.apply_clarifications(
                run_id=run_id,
                answers=answers,
                resolutions=resolutions,
                actor="eval-gate-controller",
            )
            applied = len(answers) + len(resolutions)

        snap = runtime.store.get_run(run_id)
        blockers = spec.unresolved_blockers()
        RunControl(runtime.store).confirm_spec(
            run_id=run_id,
            approver="eval-gate-controller",
            accept_risk=bool(blockers),
            reason=(
                "eval gate accepted remaining non-oracle blockers"
                if blockers
                else "eval deterministic spec approval"
            ),
            expected_revision=int(snap["state_revision"]),
        )
        return applied

    def _resolve_gate_direction(
        self,
        *,
        case: DeliberativeEvalCase,
        runtime: WorkflowRuntime,
        run_id: str,
    ) -> list[str]:
        delib_stage = DeliberationStage(
            store=runtime.store,
            provider=runtime.provider,
            workspace_root=runtime.workspace_root,
            artifacts_root=runtime.artifacts_root,
            execution_drivers=runtime.execution_drivers,
            driver_registry=runtime.driver_registry,
        )
        delib_state = delib_stage.load_state(run_id)
        if delib_state is None:
            raise ValueError("gate_direction paused without Stage 2 deliberation state")

        pre_ids = [ch.challenge_id for ch in delib_state.review.challenges]
        dispositions, absorbed = _build_dissent_dispositions(case, delib_state)
        if dispositions:
            delib_stage.dispose_dissent(
                run_id,
                dispositions,
                actor="eval-gate-controller",
            )
        selected_id = _select_route_option(case, delib_state)
        delib_stage.select_direction(
            run_id,
            selected_option_id=selected_id,
            absorbed_points=absorbed,
            instructions=case.direction_policy.instructions,
            dissent_dispositions=dispositions,
            actor="eval-gate-controller",
        )
        return pre_ids
