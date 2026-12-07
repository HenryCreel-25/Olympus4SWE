# Zeus Routing v2 — Spoiler-Free 9-Workflow Evaluation Report

- **Mode**: `live`
- **Model**: `qwen3.8-flash`
- **Cases**: `54` (routing-only intercept; zero downstream tests)

## Headline Scorecard (8 Dimensions)

| Metric | Value |
| --- | ---: |
| Strict Top-1 Accuracy | 93.6% |
| Acceptable-Set Accuracy | 92.6% |
| 10-Class Macro F1 (9 workflows + clarify) | 92.1% |
| Deliberative Overkill Rate | 0.0% |
| Unsafe Mutation FP Rate | 4.5% |
| Parameter & Scope Grounding Score | 93.8% |
| Scope Grounding Hit Rate | 92.1% |
| Hillclimb Auto-Extract Rate | 100.0% |
| Hillclimb Missing-Config Compliance | 100.0% |
| Clarify F1 (Recall / Over-Clarify) | 89.5% (85.7% / 6.4%) |
| Mean Steps / Latency / Tokens | 4.81 / 21.43s / 27453 tok |

## Per-Source Breakdown

| Source | Cases | Strict Top-1 | Acceptable | Delib Overkill | Unsafe Mutation FP |
| --- | ---: | ---: | ---: | ---: | ---: |
| `algotune` | 6 | 100.0% | 100.0% | 0 | 0 |
| `ambig_swe` | 5 | 60.0% | 80.0% | 0 | 1 |
| `blueprint_3tier` | 10 | 100.0% | 100.0% | 0 | 0 |
| `deliberative_blueprint_v1` | 8 | 87.5% | 87.5% | 0 | 0 |
| `featurebench` | 8 | 87.5% | 87.5% | 0 | 0 |
| `investigate` | 5 | 80.0% | 80.0% | 0 | 0 |
| `repo_fast_patch` | 4 | 100.0% | 100.0% | 0 | 0 |
| `swebench_pro` | 8 | 100.0% | 100.0% | 0 | 0 |

## Per-Class F1

| Class | F1 |
| --- | ---: |
| `clarify` | 66.7% |
| `deliberative_blueprint` | 93.3% |
| `full_sdlc_tdd` | 100.0% |
| `investigate` | 80.0% |
| `product_blueprint` | 100.0% |
| `pstack_arena` | 100.0% |
| `pstack_bugfix` | 100.0% |
| `pstack_craft` | 88.9% |
| `pstack_hillclimb` | 100.0% |
| `repo_fast_patch` | 92.3% |

## Misses & Boundary Violations (4)

| Case | Source | Expected | Acceptable | Got | Clarified | Overkill | UnsafeFP |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `V2-FB-03` | `featurebench` | `pstack_craft` | `pstack_arena,pstack_craft` | `clarify` | True | False | False |
| `V2-DB-001` | `deliberative_blueprint_v1` | `deliberative_blueprint` | `deliberative_blueprint,product_blueprint` | `clarify` | True | False | False |
| `V2-INV-05` | `investigate` | `investigate` | `investigate` | `clarify` | True | False | False |
| `V2-AMB-05` | `ambig_swe` | `clarify` | `investigate` | `repo_fast_patch` | False | False | True |
