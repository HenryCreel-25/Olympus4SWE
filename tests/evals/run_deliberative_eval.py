"""CLI entry point for the deliberative_blueprint vs product_blueprint eval suite.

Examples::

    uv run python -m tests.evals.run_deliberative_eval --dry-run
    uv run python -m tests.evals.run_deliberative_eval --mock
    uv run python -m tests.evals.run_deliberative_eval --live --case-ids DB-001,DB-004,DB-007
"""

from __future__ import annotations

import argparse
import json
import shlex
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from tests.evals.deliberative_runner import SUPPORTED_VARIANTS, DeliberativeEvalRunner, EvalMode
from tests.evals.deliberative_schemas import (
    DeliberativeScenarioKind,
    DeliberativeVariant,
    default_deliberative_dataset_path,
)


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _default_output_dir() -> Path:
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    return _repo_root() / "tests" / "evals" / "results" / f"deliberative-{stamp}"


def _split_csv(raw: str) -> list[str]:
    return [part.strip() for part in raw.split(",") if part.strip()]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m tests.evals.run_deliberative_eval",
        description=(
            "Run head-to-head deliberative_blueprint vs product_blueprint evaluations "
            "and write structured JSON + Markdown comparison reports."
        ),
    )
    parser.add_argument(
        "--dataset",
        type=Path,
        default=None,
        help="Path to a deliberative blueprint JSONL dataset.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--mock", action="store_true", help="Use scripted offline provider (default)."
    )
    mode.add_argument(
        "--live",
        action="store_true",
        help="Use a real LLM provider + external driver resolved by Olympus.",
    )
    parser.add_argument("--provider", default="auto", help="Provider id for --live mode.")
    parser.add_argument("--model", default=None, help="Override live model name.")
    parser.add_argument(
        "--driver",
        default="auto",
        help="External stage driver spec for --live mode (default: auto).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=240.0,
        help="HTTP timeout per LLM request in seconds (default: 240).",
    )
    parser.add_argument(
        "--max-steps",
        type=int,
        default=12,
        help="Max driver steps per structured stage turn (default: 12).",
    )
    parser.add_argument(
        "--variants",
        default=",".join(SUPPORTED_VARIANTS),
        help="Comma-separated variants (deliberative_blueprint, product_blueprint).",
    )
    parser.add_argument(
        "--scenario-kinds",
        default=None,
        help=(
            "Comma-separated scenario kinds "
            "(ambiguous_product, contested_architecture_rfc, control_anti_pattern)."
        ),
    )
    parser.add_argument("--case-ids", default=None, help="Comma-separated case ids.")
    parser.add_argument("--trials", type=int, default=1, help="Trials per (case, variant).")
    parser.add_argument(
        "--with-judge",
        action="store_true",
        help="Run a single-pass blinded pairwise LLM-as-judge over A/B outputs.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate dataset fixtures and materialize temporary repos without running workflows.",
    )
    parser.add_argument(
        "--resume",
        type=Path,
        default=None,
        help="Directory containing records.jsonl; completed runs are skipped.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="Output directory for records.jsonl, summary.json, and summary.md.",
    )
    return parser


def _parse_variants(raw: str) -> list[DeliberativeVariant]:
    parsed: list[DeliberativeVariant] = []
    for item in _split_csv(raw):
        if item == "deliberative_blueprint":
            parsed.append("deliberative_blueprint")
        elif item == "product_blueprint":
            parsed.append("product_blueprint")
        else:
            raise ValueError(
                f"unknown variant {item!r} (expected one of {', '.join(SUPPORTED_VARIANTS)})"
            )
    if not parsed:
        raise ValueError("at least one variant must be specified")
    return parsed


def _parse_scenario_kinds(raw: str | None) -> list[DeliberativeScenarioKind] | None:
    if not raw:
        return None
    return [DeliberativeScenarioKind(item) for item in _split_csv(raw)]


def _emit(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    mode: EvalMode = "live" if args.live else "mock"
    variants = _parse_variants(args.variants)
    scenario_kinds = _parse_scenario_kinds(args.scenario_kinds)
    case_ids = _split_csv(args.case_ids) if args.case_ids else None
    output_dir = args.output_dir or _default_output_dir()
    dataset_path = args.dataset or default_deliberative_dataset_path()
    cmd_args = list(argv) if argv is not None else sys.argv[1:]
    command_str = "uv run python -m tests.evals.run_deliberative_eval " + shlex.join(cmd_args)

    runner = DeliberativeEvalRunner(
        dataset_path=dataset_path,
        output_dir=output_dir,
        mode=mode,
        variants=variants,
        scenario_kinds=scenario_kinds,
        case_ids=case_ids,
        trials=args.trials,
        provider_name=args.provider,
        model=args.model,
        driver_spec=args.driver,
        request_timeout=args.timeout,
        max_steps=args.max_steps,
        with_judge=bool(args.with_judge),
        command=command_str.strip(),
        resume_dir=args.resume,
    )

    if args.dry_run:
        _emit(runner.dry_run())
        return 0

    report = runner.run()
    _emit(
        {
            "output_dir": str(output_dir),
            "dataset": report.dataset,
            "mode": report.mode,
            "provider_model": report.provider_model,
            "driver_spec": report.driver_spec,
            "overall_triangulation_delta": report.overall_triangulation_delta,
            "overall_token_overhead_ratio": report.overall_token_overhead_ratio,
            "overall_latency_overhead_ratio": report.overall_latency_overhead_ratio,
            "by_variant": {
                k: v.model_dump(mode="json") for k, v in report.by_variant.items()
            },
            "top_bottlenecks": [b.model_dump(mode="json") for b in report.top_bottlenecks[:5]],
        }
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
