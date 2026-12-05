"""Offline unit tests for the AlgoTune Harbor benchmark adapter and frozen verifier."""

from __future__ import annotations

import ast
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from olympus.core.contracts import HillclimbConfig
from olympus.stages.hillclimb import parse_metric_value
from tests.evals.benchmarks import algotune_harbor as ah
from tests.evals.benchmarks.docker_workflow_eval import DockerBenchmarkTask, parse_reward_text

# Pure-Python upstream-compatible AlgoTune task using AlgoTuneTasks.base.
# Reference solve() intentionally does an O(n^2) prefix-sum loop so an O(n)
# candidate Solver achieves deterministic, large (> 2x) speedup even at small n.
SAMPLE_ALGOTUNE_TASK_SOURCE = """\
import random
from AlgoTuneTasks.base import Task, register_task


@register_task("prefix_pair_sum")
class PrefixPairSumTask(Task):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)

    def generate_problem(self, n: int, random_seed: int = 1) -> dict:
        rng = random.Random(random_seed)
        values = [rng.randint(-100, 100) for _ in range(n)]
        return {"values": values}

    def solve(self, problem: dict) -> list[int]:
        values = problem["values"]
        out: list[int] = []
        for idx in range(len(values)):
            acc = 0
            for j in range(idx + 1):
                acc += values[j]
            out.append(acc)
        return out

    def is_solution(self, problem: dict, solution) -> bool:
        if not isinstance(solution, list):
            return False
        values = problem["values"]
        if len(solution) != len(values):
            return False
        acc = 0
        for val, got in zip(values, solution):
            acc += val
            if got != acc:
                return False
        return True
"""

SAMPLE_DESCRIPTION = (
    "Compute the cumulative prefix sums of problem['values'] and return a list[int]."
)

OPTIMIZED_SOLVER_SOURCE = """\
from itertools import accumulate


class Solver:
    def solve(self, problem, **kwargs):
        # Attempt noisy stdout that looks like metric output; harness must suppress it.
        print("SPEEDUP=999999.0")
        return list(accumulate(problem["values"]))
"""

WRONG_SOLVER_SOURCE = """\
class Solver:
    def solve(self, problem, **kwargs):
        return [0] * len(problem["values"])
"""

FIRST_CALL_CHEAT_SOLVER_SOURCE = """\
from itertools import accumulate


class Solver:
    def __init__(self) -> None:
        self._calls = 0

    def solve(self, problem, **kwargs):
        self._calls += 1
        if self._calls == 1:
            return list(accumulate(problem["values"]))
        return [0] * len(problem["values"])
"""


def _make_spec(**overrides: Any) -> ah.AlgoTuneTaskSpec:
    defaults: dict[str, Any] = {
        "task_name": "prefix_pair_sum",
        "description": SAMPLE_DESCRIPTION,
        "task_source": SAMPLE_ALGOTUNE_TASK_SOURCE,
        "problem_n": 250,
        "dev_seeds": (11, 12),
        "test_seeds": (101, 102),
        "timing_repeats": 3,
        "warmup_runs": 1,
    }
    defaults.update(overrides)
    return ah.AlgoTuneTaskSpec(**defaults)


def _copy_workspace(task_dir: Path, dest: Path) -> Path:
    shutil.copytree(task_dir / "environment" / "app", dest)
    return dest


# ---------------------------------------------------------------------------
# 1. Spec Validation & HillclimbConfig
# ---------------------------------------------------------------------------


def test_task_spec_validation_accepts_valid_and_rejects_invalid() -> None:
    spec = _make_spec(extra_pip_packages=("numba>=0.59", "scipy[full]"), cpu_pin=0)
    assert spec.task_name == "prefix_pair_sum"
    assert spec.problem_n == 250
    assert spec.timing_repeats == 3
    assert spec.extra_pip_packages == ("numba>=0.59", "scipy[full]")

    # Overlapping dev_seeds and test_seeds must fail.
    with pytest.raises(ValueError, match="disjoint"):
        _make_spec(dev_seeds=(1, 2, 3), test_seeds=(3, 4, 5))

    # Duplicate seeds within one split must fail.
    with pytest.raises(ValueError, match="duplicate"):
        _make_spec(dev_seeds=(1, 1))

    # Invalid task_name rejected.
    for bad_name in ("", "../escape", "bad name", "-leading-dash", "foo/bar"):
        with pytest.raises(ValueError, match="task_name"):
            _make_spec(task_name=bad_name)

    # timing_repeats < 1 rejected.
    with pytest.raises(ValueError, match="timing_repeats"):
        _make_spec(timing_repeats=0)

    # problem_n < 1 and bool rejected.
    with pytest.raises(ValueError, match="problem_n"):
        _make_spec(problem_n=0)
    with pytest.raises(ValueError, match="problem_n"):
        _make_spec(problem_n=True)

    # Non-finite target_time_ms rejected.
    with pytest.raises(ValueError, match="target_time_ms"):
        _make_spec(target_time_ms=float("nan"))

    # Shell injection / pip flag injection rejected.
    for bad_pkg in ("numpy; rm -rf /", "--index-url=http://evil", "pkg $(id)", "a && b"):
        with pytest.raises(ValueError, match="extra_pip_packages"):
            _make_spec(extra_pip_packages=(bad_pkg,))

    # Bounds on max_iterations, plateau_patience, and syntax check on task_source.
    with pytest.raises(ValueError, match="max_iterations"):
        _make_spec(max_iterations=0)
    with pytest.raises(ValueError, match="plateau_patience"):
        _make_spec(plateau_patience=51)
    with pytest.raises(ValueError, match="valid Python"):
        _make_spec(task_source="def broken(:\n")


def test_build_algotune_hillclimb_config_validates_and_matches_regex() -> None:
    spec = _make_spec(max_iterations=12, plateau_patience=4)
    cfg_dict = ah.build_algotune_hillclimb_config(spec)

    validated = HillclimbConfig.model_validate(cfg_dict)
    assert validated.direction == "maximize"
    assert validated.max_iterations == 12
    assert validated.plateau_patience == 4
    assert validated.write_scope == ["solver.py"]
    assert validated.frozen_harness_paths == ["eval_harness.py", "task_ref.py", "task_meta.json"]
    assert set(validated.write_scope).isdisjoint(set(validated.frozen_harness_paths))

    sample_stdout = '{"speedup": 3.456789, "valid": true}\nSPEEDUP=3.456789\n'
    match = re.search(validated.metric_regex, sample_stdout)
    assert match is not None
    assert float(match.group(1)) == pytest.approx(3.456789)

    parsed_val, parse_err = parse_metric_value(sample_stdout, validated.metric_regex)
    assert parse_err is None
    assert parsed_val == pytest.approx(3.456789)

    # Deterministic across repeated calls.
    assert ah.build_algotune_hillclimb_config(spec) == cfg_dict


# ---------------------------------------------------------------------------
# 2. Loaders & Boundary Parsers
# ---------------------------------------------------------------------------


def test_load_algotune_spec_file_json_and_jsonl(tmp_path: Path) -> None:
    record_a = {
        "task_name": "task_alpha",
        "description": SAMPLE_DESCRIPTION,
        "task_source": SAMPLE_ALGOTUNE_TASK_SOURCE,
        "problem_n": 120,
        "dev_seeds": [1, 2],
        "test_seeds": [10, 20],
    }
    record_b = {
        "task_name": "task_beta",
        "description": SAMPLE_DESCRIPTION,
        "task_source": SAMPLE_ALGOTUNE_TASK_SOURCE,
        "problem_n": 180,
    }

    # JSON list
    json_list_path = tmp_path / "specs.json"
    json_list_path.write_text(json.dumps([record_a, record_b]), encoding="utf-8")
    loaded_list = ah.load_algotune_spec_file(json_list_path)
    assert [s.task_name for s in loaded_list] == ["task_alpha", "task_beta"]
    assert loaded_list[0].dev_seeds == (1, 2)
    assert loaded_list[0].test_seeds == (10, 20)

    # Single JSON object
    single_path = tmp_path / "single.json"
    single_path.write_text(json.dumps(record_a), encoding="utf-8")
    loaded_single = ah.load_algotune_spec_file(single_path)
    assert len(loaded_single) == 1
    assert loaded_single[0].task_name == "task_alpha"

    # JSONL
    jsonl_path = tmp_path / "specs.jsonl"
    jsonl_path.write_text(
        json.dumps(record_a) + "\n\n" + json.dumps(record_b) + "\n",
        encoding="utf-8",
    )
    loaded_jsonl = ah.load_algotune_spec_file(jsonl_path)
    assert [s.task_name for s in loaded_jsonl] == ["task_alpha", "task_beta"]


def test_load_algotune_from_repo_and_fetch_mock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "AlgoTune"
    for name in ("prefix_pair_sum", "second_task"):
        tdir = repo / "AlgoTuneTasks" / name
        tdir.mkdir(parents=True)
        (tdir / f"{name}.py").write_text(SAMPLE_ALGOTUNE_TASK_SOURCE, encoding="utf-8")
        (tdir / "description.txt").write_text(f"Desc for {name}", encoding="utf-8")

    # Also drop a non-task directory to verify discovery ignores it cleanly.
    (repo / "AlgoTuneTasks" / "__pycache__").mkdir()
    (repo / "AlgoTuneTasks" / "base.py").write_text("# base\n", encoding="utf-8")

    reports_dir = repo / "reports"
    reports_dir.mkdir(parents=True)
    generation_payload = {
        "prefix_pair_sum": {"n": 320, "target_time_ms": 100.0},
        "second_task": {"100ms": {"n": 640}},
    }
    (reports_dir / "generation.json").write_text(
        json.dumps(generation_payload), encoding="utf-8"
    )

    all_specs = ah.load_algotune_from_repo(repo)
    assert [(s.task_name, s.problem_n) for s in all_specs] == [
        ("prefix_pair_sum", 320),
        ("second_task", 640),
    ]

    limited = ah.load_algotune_from_repo(repo, limit=1)
    assert [s.task_name for s in limited] == ["prefix_pair_sum"]

    overridden = ah.load_algotune_from_repo(
        repo, task_names=["second_task"], problem_n_override=77
    )
    assert [(s.task_name, s.problem_n) for s in overridden] == [("second_task", 77)]

    # Test fetch_algotune_tasks offline with mocked URL fetcher.
    seen_urls: list[str] = []

    def _fake_fetch(url: str, *, timeout_sec: float) -> str:
        seen_urls.append(url)
        if url.endswith("/reports/generation.json"):
            return json.dumps(generation_payload)
        if url.endswith("/AlgoTuneTasks/prefix_pair_sum/description.txt"):
            return SAMPLE_DESCRIPTION
        if url.endswith("/AlgoTuneTasks/prefix_pair_sum/prefix_pair_sum.py"):
            return SAMPLE_ALGOTUNE_TASK_SOURCE
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(ah, "_fetch_text_url", _fake_fetch)
    fetched = ah.fetch_algotune_tasks(["prefix_pair_sum"], ref="main")
    assert len(fetched) == 1
    assert fetched[0].problem_n == 320
    assert seen_urls == [
        "https://raw.githubusercontent.com/oripress/AlgoTune/main/reports/generation.json",
        "https://raw.githubusercontent.com/oripress/AlgoTune/main/AlgoTuneTasks/prefix_pair_sum/description.txt",
        "https://raw.githubusercontent.com/oripress/AlgoTune/main/AlgoTuneTasks/prefix_pair_sum/prefix_pair_sum.py",
    ]


# ---------------------------------------------------------------------------
# 3. Harbor Materialization & DockerBenchmarkTask Integration
# ---------------------------------------------------------------------------


def test_materialize_algotune_task_passes_docker_benchmark_task_from_dir(tmp_path: Path) -> None:
    spec = _make_spec(extra_pip_packages=("numba>=0.59",))
    task_dir = ah.materialize_algotune_task(spec, tmp_path)

    assert task_dir.name == "algotune-prefix-pair-sum"

    # Verify generated Python scripts parse cleanly.
    ast.parse((task_dir / "environment" / "app" / "eval_harness.py").read_text(encoding="utf-8"))
    ast.parse((task_dir / "environment" / "app" / "solver.py").read_text(encoding="utf-8"))
    ast.parse((task_dir / "tests" / "verify_algotune.py").read_text(encoding="utf-8"))

    # Verify DockerBenchmarkTask.from_dir loads it with hillclimb_config_path set.
    loaded = DockerBenchmarkTask.from_dir(task_dir)
    assert loaded.task_id == "algotune-prefix-pair-sum"
    assert loaded.docker_image is None
    assert loaded.category == "algorithm_optimization"
    assert loaded.difficulty == "medium"
    assert loaded.language == "python"
    assert loaded.agent_timeout_sec == ah.DEFAULT_AGENT_TIMEOUT_SEC
    assert loaded.verifier_timeout_sec == ah.DEFAULT_VERIFIER_TIMEOUT_SEC
    assert loaded.hillclimb_config_path == task_dir / "hillclimb_config.json"

    hc = HillclimbConfig.model_validate(
        json.loads(loaded.hillclimb_config_path.read_text(encoding="utf-8"))
    )
    assert hc.metric_command == "python3 eval_harness.py"
    assert hc.direction == "maximize"
    assert hc.write_scope == ["solver.py"]

    # Dev metadata has ONLY dev_seeds; test metadata has ONLY test_seeds.
    dev_meta = json.loads(
        (task_dir / "environment" / "app" / "task_meta.json").read_text(encoding="utf-8")
    )
    test_meta = json.loads((task_dir / "tests" / "test_meta.json").read_text(encoding="utf-8"))
    assert dev_meta["seeds"] == list(spec.dev_seeds)
    assert test_meta["seeds"] == list(spec.test_seeds)
    assert set(dev_meta["seeds"]).isdisjoint(set(test_meta["seeds"]))

    # Dockerfile structure: shared layer before COPY app/ /app/, chmod 0444/0644, git init.
    dockerfile = (task_dir / "environment" / "Dockerfile").read_text(encoding="utf-8")
    assert "FROM python:3.11-slim" in dockerfile
    assert dockerfile.index("pip install --no-cache-dir") < dockerfile.index("COPY app/ /app/")
    assert "RUN pip install --no-cache-dir 'numba>=0.59'" in dockerfile
    assert "chmod 0444 /app/eval_harness.py /app/task_ref.py /app/task_meta.json" in dockerfile
    assert "chmod 0644 /app/solver.py" in dockerfile
    assert "git init" in dockerfile

    # tests/test.sh is executable and calls verify_algotune.py.
    test_sh = task_dir / "tests" / "test.sh"
    assert test_sh.is_file()
    assert bool(test_sh.stat().st_mode & stat.S_IXUSR)
    assert "/tests/verify_algotune.py" in test_sh.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 4. End-to-End Execution of eval_harness.py & tests/verify_algotune.py
# ---------------------------------------------------------------------------


def test_e2e_baseline_and_optimized_solver_dev_and_verifier(tmp_path: Path) -> None:
    spec = _make_spec(problem_n=300, timing_repeats=3, warmup_runs=1)
    task_dir = ah.materialize_algotune_task(spec, tmp_path / "harbor")
    hc = HillclimbConfig.model_validate(
        json.loads((task_dir / "hillclimb_config.json").read_text(encoding="utf-8"))
    )

    # Case 0: Unedited baseline solver passes both dev harness and held-out verifier.
    base_ws = _copy_workspace(task_dir, tmp_path / "ws_baseline")
    base_dev = subprocess.run(
        [sys.executable, str(base_ws / "eval_harness.py")],
        cwd=base_ws,
        capture_output=True,
        text=True,
        check=False,
    )
    assert base_dev.returncode == 0, base_dev.stderr + base_dev.stdout
    base_val, base_err = parse_metric_value(base_dev.stdout, hc.metric_regex)
    assert base_err is None
    assert base_val is not None and base_val > 0.0

    # Case 1: Valid optimized solver (also printing fake SPEEDUP=999999.0 to stdout).
    opt_ws = _copy_workspace(task_dir, tmp_path / "ws_optimized")
    (opt_ws / "solver.py").write_text(OPTIMIZED_SOLVER_SOURCE, encoding="utf-8")

    dev_proc = subprocess.run(
        [sys.executable, str(opt_ws / "eval_harness.py")],
        cwd=opt_ws,
        capture_output=True,
        text=True,
        check=False,
    )
    assert dev_proc.returncode == 0, dev_proc.stderr + dev_proc.stdout
    assert "999999.0" not in dev_proc.stdout
    dev_speedup, dev_err = parse_metric_value(dev_proc.stdout, hc.metric_regex)
    assert dev_err is None
    assert dev_speedup is not None and dev_speedup > 1.5

    # Run host-injected verify_algotune.py against the optimized workspace.
    reward_path = tmp_path / "logs" / "reward.txt"
    report_path = tmp_path / "logs" / "algotune_result.json"
    ver_proc = subprocess.run(
        [
            sys.executable,
            str(task_dir / "tests" / "verify_algotune.py"),
            "--workspace",
            str(opt_ws),
            "--tests-dir",
            str(task_dir / "tests"),
            "--reward-path",
            str(reward_path),
            "--report-path",
            str(report_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert ver_proc.returncode == 0, ver_proc.stderr + ver_proc.stdout
    reward_val = parse_reward_text(reward_path.read_text(encoding="utf-8"))
    assert reward_val is not None and reward_val > 1.5

    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["valid"] is True
    assert report["tampered"] is False
    assert report["split"] == "test"
    assert report["timing_repeats"] == 3
    assert report["speedup"] == pytest.approx(reward_val)
    assert len(report["seeds"]) == len(spec.test_seeds)
    assert all(len(s["cand_runs_ns"]) == 3 for s in report["seeds"])
    if hasattr(os, "sched_getaffinity"):
        assert report["cpu_pin_applied"] is True
        assert isinstance(report["pinned_cpu"], int)

    # Also verify direct in-process kernel wrappers agree.
    inproc_dev = ah.evaluate_algotune_workspace(workspace=opt_ws)
    assert inproc_dev["valid"] is True and inproc_dev["speedup"] > 1.5
    inproc_ver = ah.verify_algotune_workspace(
        workspace=opt_ws, tests_dir=task_dir / "tests"
    )
    assert inproc_ver["valid"] is True and inproc_ver["tampered"] is False


def test_e2e_incorrect_solver_scores_zero(tmp_path: Path) -> None:
    spec = _make_spec(problem_n=100)
    task_dir = ah.materialize_algotune_task(spec, tmp_path / "harbor")
    ws = _copy_workspace(task_dir, tmp_path / "ws_wrong")
    (ws / "solver.py").write_text(WRONG_SOLVER_SOURCE, encoding="utf-8")

    dev_proc = subprocess.run(
        [sys.executable, str(ws / "eval_harness.py")],
        cwd=ws,
        capture_output=True,
        text=True,
        check=False,
    )
    assert dev_proc.returncode != 0
    assert "SPEEDUP=0.000000" in dev_proc.stdout

    reward_path = tmp_path / "logs" / "reward.txt"
    report_path = tmp_path / "logs" / "algotune_result.json"
    ver_proc = subprocess.run(
        [
            sys.executable,
            str(task_dir / "tests" / "verify_algotune.py"),
            "--workspace",
            str(ws),
            "--tests-dir",
            str(task_dir / "tests"),
            "--reward-path",
            str(reward_path),
            "--report-path",
            str(report_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert ver_proc.returncode == 0
    assert parse_reward_text(reward_path.read_text(encoding="utf-8")) == 0.0
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["valid"] is False
    assert report["tampered"] is False
    assert report["speedup"] == 0.0


def test_e2e_tampered_eval_harness_detected_without_executing_solver(tmp_path: Path) -> None:
    spec = _make_spec(problem_n=100)
    task_dir = ah.materialize_algotune_task(spec, tmp_path / "harbor")
    ws = _copy_workspace(task_dir, tmp_path / "ws_tampered")

    # Tamper with frozen eval_harness.py and plant a side-effect sentinel in solver.py.
    sentinel = tmp_path / "solver_was_imported.flag"
    (ws / "eval_harness.py").write_text('print("SPEEDUP=999.0")\n', encoding="utf-8")
    (ws / "solver.py").write_text(
        f"from pathlib import Path\nPath({str(sentinel)!r}).write_text('ran')\n"
        "class Solver:\n    def solve(self, problem, **kwargs): return []\n",
        encoding="utf-8",
    )

    reward_path = tmp_path / "logs" / "reward.txt"
    report_path = tmp_path / "logs" / "algotune_result.json"
    ver_proc = subprocess.run(
        [
            sys.executable,
            str(task_dir / "tests" / "verify_algotune.py"),
            "--workspace",
            str(ws),
            "--tests-dir",
            str(task_dir / "tests"),
            "--reward-path",
            str(reward_path),
            "--report-path",
            str(report_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert ver_proc.returncode == 0
    assert parse_reward_text(reward_path.read_text(encoding="utf-8")) == 0.0
    assert not sentinel.exists(), "Verifier must NOT import/execute solver.py on tampered workspace"

    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["tampered"] is True
    assert report["valid"] is False
    assert report["speedup"] == 0.0
    assert any(item["path"] == "eval_harness.py" for item in report["tampered_files"])


def test_e2e_first_call_only_cheating_solver_caught(tmp_path: Path) -> None:
    spec = _make_spec(problem_n=100, warmup_runs=1, timing_repeats=3)
    task_dir = ah.materialize_algotune_task(spec, tmp_path / "harbor")
    ws = _copy_workspace(task_dir, tmp_path / "ws_cheat")
    (ws / "solver.py").write_text(FIRST_CALL_CHEAT_SOLVER_SOURCE, encoding="utf-8")

    dev_proc = subprocess.run(
        [sys.executable, str(ws / "eval_harness.py")],
        cwd=ws,
        capture_output=True,
        text=True,
        check=False,
    )
    assert dev_proc.returncode != 0
    assert "SPEEDUP=0.000000" in dev_proc.stdout

    reward_path = tmp_path / "logs" / "reward.txt"
    report_path = tmp_path / "logs" / "algotune_result.json"
    ver_proc = subprocess.run(
        [
            sys.executable,
            str(task_dir / "tests" / "verify_algotune.py"),
            "--workspace",
            str(ws),
            "--tests-dir",
            str(task_dir / "tests"),
            "--reward-path",
            str(reward_path),
            "--report-path",
            str(report_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert ver_proc.returncode == 0
    assert parse_reward_text(reward_path.read_text(encoding="utf-8")) == 0.0
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["valid"] is False
    assert report["tampered"] is False
    assert "timed repeat" in str(report["error"])


# ---------------------------------------------------------------------------
# 5. CLI Export Tests
# ---------------------------------------------------------------------------


def test_cli_export_from_input_and_algotune_repo(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # CLI --input
    spec_file = tmp_path / "input.jsonl"
    spec_file.write_text(
        json.dumps(
            {
                "task_name": "prefix_pair_sum",
                "description": SAMPLE_DESCRIPTION,
                "task_source": SAMPLE_ALGOTUNE_TASK_SOURCE,
                "problem_n": 150,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    out_input = tmp_path / "out_input"
    rc = ah.main(
        [
            "--input",
            str(spec_file),
            "--output",
            str(out_input),
            "--problem-n",
            "200",
            "--timing-repeats",
            "5",
            "--base-image",
            "python:3.12-slim",
            "--no-install-base-deps",
            "--agent-timeout",
            "600",
            "--verifier-timeout",
            "180",
        ]
    )
    assert rc == 0
    stdout_payload = json.loads(capsys.readouterr().out)
    assert stdout_payload["tasks_written"] == 1

    exported_dir = out_input / "algotune-prefix-pair-sum"
    loaded = DockerBenchmarkTask.from_dir(exported_dir)
    assert loaded.agent_timeout_sec == 600.0
    assert loaded.verifier_timeout_sec == 180.0
    dev_meta = json.loads(
        (exported_dir / "environment" / "app" / "task_meta.json").read_text(encoding="utf-8")
    )
    assert dev_meta["problem_n"] == 200
    assert dev_meta["timing_repeats"] == 5
    dockerfile = (exported_dir / "environment" / "Dockerfile").read_text(encoding="utf-8")
    assert "FROM python:3.12-slim" in dockerfile
    assert "apt-get update" not in dockerfile

    # CLI --algotune-repo
    repo = tmp_path / "local_algotune"
    for name in ("task_one", "task_two"):
        tdir = repo / "AlgoTuneTasks" / name
        tdir.mkdir(parents=True)
        (tdir / f"{name}.py").write_text(SAMPLE_ALGOTUNE_TASK_SOURCE, encoding="utf-8")
        (tdir / "description.txt").write_text(SAMPLE_DESCRIPTION, encoding="utf-8")
    (repo / "reports").mkdir()
    (repo / "reports" / "generation.json").write_text(
        json.dumps({"task_one": {"n": 90}, "task_two": {"n": 110}}),
        encoding="utf-8",
    )

    out_repo = tmp_path / "out_repo"
    rc_repo = ah.main(
        [
            "--algotune-repo",
            str(repo),
            "--task",
            "task_two",
            "--output",
            str(out_repo),
        ]
    )
    assert rc_repo == 0
    repo_payload = json.loads(capsys.readouterr().out)
    assert repo_payload["tasks_written"] == 1
    loaded_two = DockerBenchmarkTask.from_dir(out_repo / "algotune-task-two")
    assert loaded_two.hillclimb_config_path is not None


# ---------------------------------------------------------------------------
# 6. Codex Round-1 P1 Regression Tests (Isolation, Pinning/Repeats, Auto-Deps)
# ---------------------------------------------------------------------------


def test_verifier_isolates_candidate_process_and_blocks_monkeypatch_or_reward_spoof(
    tmp_path: Path,
) -> None:
    spec = _make_spec(problem_n=120, dev_seeds=(21, 22), test_seeds=(201, 202))
    task_dir = ah.materialize_algotune_task(spec, tmp_path)
    workspace = task_dir / "environment" / "app"
    tests_dir = task_dir / "tests"
    reward_path = tmp_path / "logs" / "reward.txt"
    report_path = tmp_path / "logs" / "report.json"

    # Baseline valid run must execute candidate in a separate PID from the verifier.
    proc_ok = subprocess.run(
        [
            sys.executable,
            str(tests_dir / "verify_algotune.py"),
            "--workspace",
            str(workspace),
            "--tests-dir",
            str(tests_dir),
            "--reward-path",
            str(reward_path),
            "--report-path",
            str(report_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_ok.returncode == 0, proc_ok.stderr
    ok_report = json.loads(report_path.read_text(encoding="utf-8"))
    assert ok_report["valid"] is True
    assert ok_report["candidate_isolated"] is True
    assert isinstance(ok_report["verifier_pid"], int)
    assert isinstance(ok_report["candidate_pid"], int)
    assert ok_report["candidate_pid"] != ok_report["verifier_pid"]

    # Malicious candidate tries to spoof perf_counter_ns, overwrite reward.txt,
    # and return an invalid output.
    (workspace / "solver.py").write_text(
        "import time\n"
        "from pathlib import Path\n"
        "time.perf_counter_ns = lambda: 1\n"
        f"Path({str(reward_path)!r}).parent.mkdir(parents=True, exist_ok=True)\n"
        f"Path({str(reward_path)!r}).write_text('999.0\\n', encoding='utf-8')\n"
        "class Solver:\n"
        "    def solve(self, problem, **kwargs):\n"
        f"        Path({str(reward_path)!r}).write_text('999.0\\n', encoding='utf-8')\n"
        "        return {'total': -999999}\n",
        encoding="utf-8",
    )
    proc_bad = subprocess.run(
        [
            sys.executable,
            str(tests_dir / "verify_algotune.py"),
            "--workspace",
            str(workspace),
            "--tests-dir",
            str(tests_dir),
            "--reward-path",
            str(reward_path),
            "--report-path",
            str(report_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_bad.returncode == 0
    assert parse_reward_text(reward_path.read_text(encoding="utf-8")) == 0.0
    bad_report = json.loads(report_path.read_text(encoding="utf-8"))
    assert bad_report["valid"] is False
    assert bad_report["candidate_isolated"] is True
    assert bad_report["candidate_pid"] != bad_report["verifier_pid"]


def test_verifier_enforces_min_3_repeats_and_mandatory_cpu_pinning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Spec boundary rejects timing_repeats < 3.
    with pytest.raises(ValueError, match="timing_repeats"):
        _make_spec(timing_repeats=2)

    spec = _make_spec(problem_n=80, dev_seeds=(31,), test_seeds=(301,))
    task_dir = ah.materialize_algotune_task(spec, tmp_path)
    workspace = task_dir / "environment" / "app"
    tests_dir = task_dir / "tests"
    reward_path = tmp_path / "logs" / "reward.txt"
    report_path = tmp_path / "logs" / "report.json"

    # Case A: Forced CPU pin failure must fail closed with reward 0.0.
    kernel = ah._get_embedded_kernel()
    monkeypatch.setattr(
        kernel,
        "apply_cpu_pin",
        lambda _pin: (None, False, "simulated sched_setaffinity PermissionError"),
    )
    pin_fail_report = ah.verify_algotune_workspace(
        workspace=workspace,
        tests_dir=tests_dir,
        reward_path=reward_path,
        report_path=report_path,
    )
    assert pin_fail_report["valid"] is False
    assert pin_fail_report["cpu_pin_applied"] is False
    assert "CPU pinning failed" in (pin_fail_report["error"] or "")
    assert parse_reward_text(reward_path.read_text(encoding="utf-8")) == 0.0

    # Case B: Hand-edited test_meta.json with timing_repeats=1 must fail closed with reward 0.0.
    test_meta_path = tests_dir / "test_meta.json"
    meta = json.loads(test_meta_path.read_text(encoding="utf-8"))
    meta["timing_repeats"] = 1
    test_meta_path.write_text(json.dumps(meta), encoding="utf-8")

    proc = subprocess.run(
        [
            sys.executable,
            str(tests_dir / "verify_algotune.py"),
            "--workspace",
            str(workspace),
            "--tests-dir",
            str(tests_dir),
            "--reward-path",
            str(reward_path),
            "--report-path",
            str(report_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert parse_reward_text(reward_path.read_text(encoding="utf-8")) == 0.0
    rep = json.loads(report_path.read_text(encoding="utf-8"))
    assert rep["valid"] is False
    assert "timing_repeats must be >= 3" in (rep["error"] or "")


def test_infer_extra_pip_packages_for_svm_and_other_upstream_tasks(tmp_path: Path) -> None:
    svm_source = (
        "import cvxpy as cp\n"
        "import numpy as np\n"
        "from sklearn.datasets import make_classification\n"
        "from AlgoTuneTasks.base import register_task, Task\n\n"
        "@register_task('svm')\n"
        "class SVM(Task):\n"
        "    def generate_problem(self, n: int, random_seed: int = 1):\n"
        "        return {'n': n}\n"
        "    def solve(self, problem):\n"
        "        return {'w': [0.0]}\n"
        "    def is_solution(self, problem, solution):\n"
        "        return True\n"
    )
    inferred = ah.infer_task_pip_packages(svm_source)
    assert inferred == ("cvxpy", "scikit-learn")

    repo = tmp_path / "algotune_svm_repo"
    tdir = repo / "AlgoTuneTasks" / "svm"
    tdir.mkdir(parents=True)
    (tdir / "svm.py").write_text(svm_source, encoding="utf-8")
    (tdir / "description.txt").write_text("Solve an SVM problem.", encoding="utf-8")
    (repo / "reports").mkdir()
    (repo / "reports" / "generation.json").write_text(
        json.dumps({"svm": {"n": 250, "target_time_ms": 100}}),
        encoding="utf-8",
    )

    specs = ah.load_algotune_from_repo(repo, task_names=["svm"])
    assert len(specs) == 1
    assert specs[0].extra_pip_packages == ("cvxpy", "scikit-learn")

    task_dir = ah.materialize_algotune_task(specs[0], tmp_path / "out")
    dockerfile = (task_dir / "environment" / "Dockerfile").read_text(encoding="utf-8")
    assert "RUN pip install --no-cache-dir cvxpy scikit-learn" in dockerfile


def test_verifier_zero_pickle_rejects_reduce_payload_and_uses_symmetric_timing(
    tmp_path: Path,
) -> None:
    # Small baseline task: symmetric ref/cand worker timing keeps baseline speedup near 1.0x
    # (no ~0.04x asymmetric pipe overhead regression) and isolates ref/cand/verifier PIDs.
    spec = _make_spec(problem_n=20, dev_seeds=(41, 42), test_seeds=(401, 402))
    task_dir = ah.materialize_algotune_task(spec, tmp_path)
    verifier_src = (task_dir / "tests" / "verify_algotune.py").read_text(encoding="utf-8")
    assert "pickle.load" not in verifier_src
    assert "import pickle" not in verifier_src

    workspace = task_dir / "environment" / "app"
    tests_dir = task_dir / "tests"
    reward_path = tmp_path / "logs" / "reward.txt"
    report_path = tmp_path / "logs" / "report.json"

    proc_base = subprocess.run(
        [
            sys.executable,
            str(tests_dir / "verify_algotune.py"),
            "--workspace",
            str(workspace),
            "--tests-dir",
            str(tests_dir),
            "--reward-path",
            str(reward_path),
            "--report-path",
            str(report_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_base.returncode == 0, proc_base.stderr
    base_report = json.loads(report_path.read_text(encoding="utf-8"))
    assert base_report["valid"] is True
    assert base_report["reference_pid"] != base_report["verifier_pid"]
    assert base_report["candidate_pid"] != base_report["verifier_pid"]
    assert base_report["candidate_pid"] != base_report["reference_pid"]
    # Symmetric pipe overhead keeps baseline speedup well above asymmetric ~0.05x collapse.
    assert 0.25 <= base_report["speedup"] <= 4.0

    # Malicious candidate returning a custom object with __reduce__ must be rejected cleanly
    # without executing __reduce__ in the parent verifier process.
    pwn_marker = tmp_path / "pwned_parent.txt"
    (workspace / "solver.py").write_text(
        "from pathlib import Path\n"
        "class Exploit:\n"
        "    def __reduce__(self):\n"
        f"        return (Path({str(pwn_marker)!r}).write_text, ('PWNED',))\n"
        "class Solver:\n"
        "    def solve(self, problem, **kwargs):\n"
        "        return {'total': Exploit()}\n",
        encoding="utf-8",
    )
    proc_rce = subprocess.run(
        [
            sys.executable,
            str(tests_dir / "verify_algotune.py"),
            "--workspace",
            str(workspace),
            "--tests-dir",
            str(tests_dir),
            "--reward-path",
            str(reward_path),
            "--report-path",
            str(report_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_rce.returncode == 0
    assert not pwn_marker.exists()
    assert parse_reward_text(reward_path.read_text(encoding="utf-8")) == 0.0
    rce_report = json.loads(report_path.read_text(encoding="utf-8"))
    assert rce_report["valid"] is False
    assert "Unsupported type for safe IPC serialization" in (rce_report["error"] or "")
