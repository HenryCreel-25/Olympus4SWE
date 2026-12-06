# Deliberative Blueprint vs Product Blueprint — Baseline Evaluation Report

## Run Metadata

- **Dataset**: `deliberative_blueprint_v1.jsonl` (3 cases: `DB-001, DB-004, DB-007`)
- **Mode**: `live`
- **Model / Driver**: `qwen3.8-flash` / `pi@qwen3.8-flash`
- **Trials per (case, variant)**: `1`
- **Command**: `uv run python -m tests.evals.run_deliberative_eval --live --case-ids DB-001,DB-004,DB-007 --with-judge --output-dir tests/evals/reports/deliberative_blueprint_baseline_v1`

## Head-to-Head Variant Scorecard

| Metric | `deliberative_blueprint` | `product_blueprint` | Delta / Ratio |
| --- | ---: | ---: | ---: |
| End-to-End Completion (to approved TaskPlan) | 100.0% | 100.0% | +0.0% |
| Workspace Read-Only Intact Rate | 100.0% | 100.0% | +0.0% |
| Stage 1 Blind-Spot Coverage (Triangulation) | 100.0% | 100.0% | +0.0% |
| Stage 1 Constraint Retention | 100.0% | 100.0% | +0.0% |
| Stage 1 Mean Perspectives (0-3) | 2.67 | 1.67 | +1.00 |
| Stage 2 Route Diversity Score | 94.5% | 0.0% | delib-only |
| Stage 2 R2-R3 Rebuttal Effectiveness | 100.0% | 0.0% | delib-only |
| Stage 2 Dissent Preservation | 100.0% | 0.0% | delib-only |
| Stage 2 Dissent Disposition Accuracy | 100.0% | 0.0% | delib-only |
| Stage 2 Tradeoff Axis Coverage | 100.0% | 56.7% | +43.3% |
| Required Design Terms Coverage | 100.0% | 100.0% | +0.0% |
| Schema First-Pass Rate | 84.4% | 55.6% | +28.9% |
| Variant-Neutral Composite Score | 100.0% | 91.3% | +8.7% |
| Mean Total Tokens | 318,186 | 102,281 | 3.11x |
| Mean End-to-End Latency (s) | 901.06s | 400.88s | 2.25x |
| Mean LLM Calls | 45.7 | 10.7 | 4.28x |

## Scenario-Kind Breakdown (Deliberative minus Product)

| Scenario Kind | Expected Fit | Cases | Triangulation Delta | Tradeoff Delta | Composite Delta | Token Ratio | Latency Ratio |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `ambiguous_product` | `beneficial` | 1 | +0.0% | +20.0% | +4.0% | 2.46x | 1.77x |
| `contested_architecture_rfc` | `beneficial` | 1 | +0.0% | +60.0% | +12.0% | 2.60x | 2.13x |
| `control_anti_pattern` | `overkill` | 1 | +0.0% | +50.0% | +10.0% | 5.76x | 4.49x |

## Per-Case Results

| Case | Variant | Done | S1 BlindSpot | S2 Diversity | Rebuttal | Dissent Acc | Schema 1st | Composite | Tokens | Latency | Bottleneck / Failure |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| `DB-001` | `deliberative_blueprint` | yes | 100% | 95% | 100% | 100% | 82% | 100% | 331,345 | 1040.83s | stage2_deliberate_design |
| `DB-001` | `product_blueprint` | yes | 100% | 0% | 0% | 0% | 67% | 96% | 134,718 | 588.27s | stage2_design_and_validate |
| `DB-004` | `deliberative_blueprint` | yes | 100% | 95% | 100% | 100% | 100% | 100% | 302,141 | 989.13s | stage2_deliberate_design |
| `DB-004` | `product_blueprint` | yes | 100% | 0% | 0% | 0% | 67% | 88% | 116,338 | 464.31s | stage2_plan_and_validate |
| `DB-007` | `deliberative_blueprint` | yes | 100% | 94% | 100% | 100% | 71% | 100% | 321,073 | 673.21s | stage2_deliberate_design |
| `DB-007` | `product_blueprint` | yes | 100% | 0% | 0% | 0% | 33% | 90% | 55,788 | 150.05s | stage2_plan_and_validate |

## Top Failure & Latency Bottleneck Traces (Optimize Guidance)

| Kind | Case | Variant | Segment | Elapsed | Tokens | Detail |
| --- | --- | --- | --- | ---: | ---: | --- |
| `schema_retry` | `DB-001` | `deliberative_blueprint` | `stage2_deliberate_design` | 1040.83s | 331,345 | 2/11 structured turns required retry (first-pass=82%) |
| `schema_retry` | `DB-007` | `deliberative_blueprint` | `stage2_deliberate_design` | 673.21s | 321,073 | 4/14 structured turns required retry (first-pass=71%) |
| `schema_retry` | `DB-001` | `product_blueprint` | `stage2_design_and_validate` | 588.27s | 134,718 | 1/3 structured turns required retry (first-pass=67%) |
| `schema_retry` | `DB-004` | `product_blueprint` | `stage2_plan_and_validate` | 464.31s | 116,338 | 1/3 structured turns required retry (first-pass=67%) |
| `schema_retry` | `DB-007` | `product_blueprint` | `stage2_plan_and_validate` | 150.05s | 55,788 | 2/3 structured turns required retry (first-pass=33%) |
| `latency_bottleneck` | `DB-001` | `deliberative_blueprint` | `stage2_deliberate_design` | 490.51s | 185,676 | slowest segment=stage2_deliberate_design (490.51s, 36 calls, 185676 tok) |
| `latency_bottleneck` | `DB-001` | `product_blueprint` | `stage2_design_and_validate` | 470.32s | 100,867 | slowest segment=stage2_design_and_validate (470.32s, 5 calls, 100867 tok) |
| `latency_bottleneck` | `DB-004` | `deliberative_blueprint` | `stage2_deliberate_design` | 470.31s | 184,349 | slowest segment=stage2_deliberate_design (470.31s, 32 calls, 184349 tok) |

## Blinded Pairwise LLM-as-Judge Verdicts

| Case | Winner | Deliberative | Product | Justified | Rationale |
| --- | --- | ---: | ---: | --- | --- |
| `DB-001` | `product_blueprint` | 6.5 | 8.5 | yes | Candidate B provides a more cohesive and implementable architecture for the specific constraints. It correctly identifie |
| `DB-004` | `product_blueprint` | 7.5 | 8.8 | yes | Both candidates correctly identify the core architectural requirements: atomic claiming via `BEGIN IMMEDIATE` or similar |
| `DB-007` | `product_blueprint` | 6.0 | 9.5 | yes | Candidate A provides a concise, proportionate design that directly addresses the requirement with minimal complexity, fi |
