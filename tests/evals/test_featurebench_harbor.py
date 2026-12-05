"""Offline unit tests for the FeatureBench Harbor benchmark adapter (Issue #285)."""

from __future__ import annotations

import ast
import io
import json
import stat
import subprocess
import tomllib
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from tests.evals.benchmarks.docker_workflow_eval import (
    DockerBenchmarkTask,
    parse_reward_text,
)
from tests.evals.benchmarks.featurebench_harbor import (
    FeatureBenchInstance,
    FeatureBenchRepoSettings,
    export_featurebench_harbor,
    featurebench_task_slug,
    fetch_featurebench_split,
    is_deletion_test_patch,
    load_featurebench_file,
    main,
    materialize_featurebench_task,
    parse_featurebench_record,
    run_materialized_verifier,
)


def _sample_record(
    *,
    instance_id: str = "demo__calc.deadbeef.test_multiply.lv1",
    image_name: str = "ghcr.io/libercoders/fb-demo-calc:v1",
    repo: str = "demo/calc",
    base_commit: str = "deadbeef1234",
    problem_statement: str = "Implement multiply(a, b) returning a * b.\nPreserve add(a, b).",
    fail_to_pass: Any = None,
    pass_to_pass: Any = None,
    patch_text: str = "",
    test_patch: str = "",
    repo_settings: Any = None,
    level: Any = None,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "instance_id": instance_id,
        "image_name": image_name,
        "repo": repo,
        "base_commit": base_commit,
        "problem_statement": problem_statement,
        "FAIL_TO_PASS": ["tests/test_feature.py"] if fail_to_pass is None else fail_to_pass,
        "PASS_TO_PASS": ["tests/test_existing.py"] if pass_to_pass is None else pass_to_pass,
        "patch": patch_text,
        "test_patch": test_patch,
        "repo_settings": (
            json.dumps(
                {
                    "repository": repo,
                    "test_cmd": "pytest -rA --tb=short --color=no",
                    "timeout_one": 90,
                    "timeout_run": 900,
                    "use_uv": False,
                    "env_name": "testbed",
                    "base_image": "python:3.11-slim",
                }
            )
            if repo_settings is None
            else repo_settings
        ),
    }
    if level is not None:
        record["level"] = level
    return record


def _git(repo_dir: Path, *args: str) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo_dir),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"git {' '.join(args)} failed: {proc.stderr}"
    return proc


def _create_temp_featurebench_repo(
    tmp_path: Path,
    *,
    impl_source: str,
) -> tuple[Path, str]:
    """Create a real git repo and a real deletion ``test_patch`` for golden F2P tests."""
    repo_dir = tmp_path / "repo"
    (repo_dir / "pkg").mkdir(parents=True)
    (repo_dir / "tests").mkdir(parents=True)

    (repo_dir / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (repo_dir / "pkg" / "math_ops.py").write_text(impl_source, encoding="utf-8")
    (repo_dir / "tests" / "__init__.py").write_text("", encoding="utf-8")
    (repo_dir / "tests" / "test_existing.py").write_text(
        "from pkg.math_ops import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    golden_f2p = (
        "from pkg.math_ops import multiply\n\n\n"
        "def test_multiply():\n"
        "    assert multiply(6, 7) == 42\n"
    )
    f2p_file = repo_dir / "tests" / "test_feature.py"
    f2p_file.write_text(golden_f2p, encoding="utf-8")

    _git(repo_dir, "init")
    _git(repo_dir, "config", "user.name", "Test")
    _git(repo_dir, "config", "user.email", "test@example.com")
    _git(repo_dir, "add", "-A")
    _git(repo_dir, "commit", "-m", "full repo with golden tests")

    # Generate a real deletion test_patch (as produced by FeatureBench lv1).
    f2p_file.unlink()
    diff_proc = _git(repo_dir, "diff")
    test_patch = diff_proc.stdout
    assert "deleted file mode" in test_patch
    assert is_deletion_test_patch(test_patch)

    _git(repo_dir, "add", "-A")
    _git(repo_dir, "commit", "-m", "masked baseline without F2P tests")
    return repo_dir, test_patch


class TestParseAndLoad:
    def test_parse_valid_lv1_with_json_string_settings_and_lists(self) -> None:
        raw = _sample_record(
            fail_to_pass=json.dumps(["tests/test_feature.py"]),
            pass_to_pass=json.dumps(["tests/test_existing.py"]),
        )
        inst = parse_featurebench_record(raw)
        assert isinstance(inst, FeatureBenchInstance)
        assert inst.level == 1
        assert inst.fail_to_pass == ("tests/test_feature.py",)
        assert inst.pass_to_pass == ("tests/test_existing.py",)
        assert inst.repo_settings == FeatureBenchRepoSettings(
            repository="demo/calc",
            test_cmd="pytest -rA --tb=short --color=no",
            timeout_one=90,
            timeout_run=900,
            use_uv=False,
            env_name="testbed",
            base_image="python:3.11-slim",
        )

    def test_parse_lv2_inferred_and_explicit_level(self) -> None:
        lv2_inferred = parse_featurebench_record(
            _sample_record(
                instance_id="demo__calc.deadbeef.scratch.lv2",
                repo_settings={"repository": "demo/calc", "use_uv": True},
            )
        )
        assert lv2_inferred.level == 2
        assert lv2_inferred.repo_settings.use_uv is True

        lv2_explicit = parse_featurebench_record(
            _sample_record(instance_id="demo__calc.deadbeef.custom", level=2)
        )
        assert lv2_explicit.level == 2

        default_lv1 = parse_featurebench_record(
            _sample_record(instance_id="demo__calc.deadbeef.no_suffix")
        )
        assert default_lv1.level == 1

    @pytest.mark.parametrize(
        "bad_path",
        [
            "../outside.py",
            "tests/../../etc/passwd",
            "/etc/passwd",
            "tests/test_a.py;rm -rf /",
            "tests/test_a.py\necho hacked",
            "tests/test_a.py && id",
            "",
        ],
    )
    def test_reject_invalid_test_paths(self, bad_path: str) -> None:
        with pytest.raises(ValueError):
            parse_featurebench_record(_sample_record(fail_to_pass=[bad_path]))
        with pytest.raises(ValueError):
            parse_featurebench_record(_sample_record(pass_to_pass=[bad_path]))

    def test_reject_traversal_patch_targets(self) -> None:
        evil_patch = (
            "diff --git a/../../etc/hosts b/../../etc/hosts\n"
            "--- a/../../etc/hosts\n"
            "+++ b/../../etc/hosts\n"
            "@@ -1 +1 @@\n-a\n+b\n"
        )
        with pytest.raises(ValueError):
            parse_featurebench_record(_sample_record(patch_text=evil_patch))
        with pytest.raises(ValueError):
            parse_featurebench_record(_sample_record(test_patch=evil_patch))

    @pytest.mark.parametrize(
        "bad_image",
        [
            "",
            "ubuntu:22.04\nRUN curl evil.test",
            "ubuntu:22.04 --platform=linux/amd64",
            "repo/img;rm -rf /",
            "-flag:latest",
        ],
    )
    def test_reject_unsafe_image_name(self, bad_image: str) -> None:
        with pytest.raises(ValueError):
            parse_featurebench_record(_sample_record(image_name=bad_image))

    def test_load_jsonl_json_array_and_hf_rows(self, tmp_path: Path) -> None:
        rec1 = _sample_record(instance_id="demo__one.111.lv1")
        rec2 = _sample_record(instance_id="demo__two.222.lv2")

        jsonl_path = tmp_path / "records.jsonl"
        jsonl_path.write_text(
            json.dumps(rec1) + "\n\n" + json.dumps(rec2) + "\n",
            encoding="utf-8",
        )
        from_jsonl = load_featurebench_file(jsonl_path)
        assert [item.instance_id for item in from_jsonl] == [
            "demo__one.111.lv1",
            "demo__two.222.lv2",
        ]

        array_path = tmp_path / "records.json"
        array_path.write_text(json.dumps([rec1, rec2]), encoding="utf-8")
        from_array = load_featurebench_file(array_path)
        assert [item.instance_id for item in from_array] == [
            "demo__one.111.lv1",
            "demo__two.222.lv2",
        ]

        hf_path = tmp_path / "hf_rows.json"
        hf_path.write_text(
            json.dumps({"rows": [{"row_idx": 0, "row": rec1}, {"row_idx": 1, "row": rec2}]}),
            encoding="utf-8",
        )
        from_hf = load_featurebench_file(hf_path)
        assert [item.instance_id for item in from_hf] == [
            "demo__one.111.lv1",
            "demo__two.222.lv2",
        ]

    def test_fetch_featurebench_split_paginated(self) -> None:
        rec1 = _sample_record(instance_id="demo__page1.111.lv1")
        rec2 = _sample_record(instance_id="demo__page2.222.lv1")
        requested_urls: list[str] = []

        class _FakeResponse(io.BytesIO):
            def __enter__(self) -> _FakeResponse:
                return self

            def __exit__(self, *args: object) -> None:
                self.close()

        def fake_urlopen(req: Any, timeout: float = 30.0) -> _FakeResponse:
            requested_urls.append(req.full_url)
            if "offset=0" in req.full_url:
                payload = {"rows": [{"row": rec1}], "num_rows_total": 2}
            else:
                payload = {"rows": [{"row": rec2}], "num_rows_total": 2}
            return _FakeResponse(json.dumps(payload).encode("utf-8"))

        with (
            patch(
                "tests.evals.benchmarks.featurebench_harbor.HF_FETCH_BATCH_SIZE",
                1,
            ),
            patch(
                "tests.evals.benchmarks.featurebench_harbor.urllib.request.urlopen",
                side_effect=fake_urlopen,
            ),
        ):
            fetched = fetch_featurebench_split("lite", limit=2, offset=0)

        assert [item.instance_id for item in fetched] == [
            "demo__page1.111.lv1",
            "demo__page2.222.lv1",
        ]
        assert len(requested_urls) == 2
        assert "dataset=LiberCoders/FeatureBench" in requested_urls[0]
        assert "split=lite" in requested_urls[0]


class TestHarborMaterialization:
    def test_materialize_lv1_passes_docker_benchmark_task_and_anti_leakage(
        self, tmp_path: Path
    ) -> None:
        mask_patch = (
            "diff --git a/pkg/math_ops.py b/pkg/math_ops.py\n"
            "--- a/pkg/math_ops.py\n"
            "+++ b/pkg/math_ops.py\n"
            "@@ -1 +1 @@\n"
            "-def multiply(a, b): return a * b\n"
            "+def multiply(a, b): raise NotImplementedError"
        )
        instance = parse_featurebench_record(
            _sample_record(
                patch_text=mask_patch,
                fail_to_pass=["tests/test_feature.py"],
                pass_to_pass=["tests/test_existing.py"],
            )
        )
        slug = featurebench_task_slug(instance.instance_id)
        task_dir = materialize_featurebench_task(instance, tmp_path / slug)

        loaded = DockerBenchmarkTask.from_dir(task_dir)
        assert loaded.task_id == slug
        assert loaded.docker_image is None
        assert loaded.category == "feature_implementation"
        assert loaded.difficulty == "lv1"
        assert loaded.language == "python"
        assert loaded.agent_timeout_sec == 1800.0
        assert loaded.verifier_timeout_sec == 900.0
        assert instance.problem_statement in loaded.instruction

        parsed_toml = tomllib.loads((task_dir / "task.toml").read_text(encoding="utf-8"))
        assert "docker_image" not in parsed_toml.get("environment", {})
        assert parsed_toml["metadata"]["benchmark"] == "featurebench"
        assert parsed_toml["metadata"]["source_image"] == instance.image_name
        assert parsed_toml["metadata"]["fail_to_pass_count"] == 1
        assert parsed_toml["metadata"]["pass_to_pass_count"] == 1

        mask_file = task_dir / "environment" / "mask.patch"
        assert mask_file.is_file()
        assert mask_file.read_text(encoding="utf-8").endswith("\n")

        dockerfile = (task_dir / "environment" / "Dockerfile").read_text(encoding="utf-8")
        assert dockerfile.startswith(f"FROM {instance.image_name}\n")
        assert "COPY mask.patch /tmp/fb_mask.patch" in dockerfile
        assert "rm -rf /root/my_repo" in dockerfile
        assert "git -c safe.directory=/testbed apply --whitespace=fix /tmp/fb_mask.patch" in (
            dockerfile
        )
        assert "rm -f /tmp/fb_mask.patch" in dockerfile
        assert "rm -f -- tests/test_feature.py" in dockerfile
        assert "__pycache__" in dockerfile
        assert "*.pyc" in dockerfile
        assert "rm -rf /testbed/.git" in dockerfile
        assert 'git -C /testbed commit -m "FeatureBench baseline" --allow-empty' in dockerfile
        assert "WORKDIR /testbed" in dockerfile

        verify_py = task_dir / "tests" / "verify_featurebench.py"
        ast.parse(verify_py.read_text(encoding="utf-8"))
        test_sh = task_dir / "tests" / "test.sh"
        assert test_sh.stat().st_mode & stat.S_IXUSR

    def test_materialize_lv2_strips_repo_and_verifier_fails_closed(self, tmp_path: Path) -> None:
        instance = parse_featurebench_record(
            _sample_record(instance_id="demo__scratch.deadbeef.lv2", level=2)
        )
        task_dir = materialize_featurebench_task(instance, tmp_path / "lv2_task")

        loaded = DockerBenchmarkTask.from_dir(task_dir)
        assert loaded.difficulty == "lv2"
        assert loaded.docker_image is None

        dockerfile = (task_dir / "environment" / "Dockerfile").read_text(encoding="utf-8")
        assert "rm -rf /root/my_repo /testbed" in dockerfile
        assert "README.md" in dockerfile
        assert not (task_dir / "environment" / "mask.patch").exists()

        repo_dir = tmp_path / "empty_repo"
        repo_dir.mkdir()
        reward_file = tmp_path / "logs" / "reward.txt"
        result_file = tmp_path / "logs" / "featurebench_result.json"
        proc = run_materialized_verifier(
            task_dir,
            repo_dir=repo_dir,
            reward_file=reward_file,
            result_file=result_file,
            lv2_base_tests_dir=tmp_path / "missing_lv2_tests",
        )
        assert proc.returncode == 0
        assert parse_reward_text(reward_file.read_text(encoding="utf-8")) == 0.0
        result_data = json.loads(result_file.read_text(encoding="utf-8"))
        assert result_data["status"] == "lv2_missing_base_tests"


class TestVerifierEndToEnd:
    def _materialize_for_repo(
        self,
        tmp_path: Path,
        test_patch: str,
    ) -> Path:
        inst = parse_featurebench_record(
            _sample_record(
                fail_to_pass=["tests/test_feature.py"],
                pass_to_pass=["tests/test_existing.py"],
                test_patch=test_patch,
                repo_settings={
                    "repository": "demo/calc",
                    "test_cmd": "pytest -rA --tb=short --color=no",
                    "timeout_one": 60,
                    "timeout_run": 600,
                    "use_uv": False,
                    "env_name": "testbed",
                },
            )
        )
        return materialize_featurebench_task(inst, tmp_path / "harbor_task")

    def test_case1_f2p_and_p2p_pass_returns_reward_1(self, tmp_path: Path) -> None:
        impl = (
            "def add(a: int, b: int) -> int:\n"
            "    return a + b\n\n\n"
            "def multiply(a: int, b: int) -> int:\n"
            "    return a * b\n"
        )
        repo_dir, test_patch = _create_temp_featurebench_repo(tmp_path, impl_source=impl)
        task_dir = self._materialize_for_repo(tmp_path, test_patch)

        reward_file = tmp_path / "logs" / "reward.txt"
        result_file = tmp_path / "logs" / "featurebench_result.json"
        proc = run_materialized_verifier(
            task_dir,
            repo_dir=repo_dir,
            reward_file=reward_file,
            result_file=result_file,
        )
        assert proc.returncode == 0, proc.stderr
        assert parse_reward_text(reward_file.read_text(encoding="utf-8")) == 1.0
        result = json.loads(result_file.read_text(encoding="utf-8"))
        assert result["status"] == "passed"
        assert result["fail_to_pass"]["passed"] is True
        assert result["pass_to_pass"]["passed"] is True

    def test_case2_f2p_fails_returns_reward_0(self, tmp_path: Path) -> None:
        impl = (
            "def add(a: int, b: int) -> int:\n"
            "    return a + b\n\n\n"
            "def multiply(a: int, b: int) -> int:\n"
            "    return a + b\n"
        )
        repo_dir, test_patch = _create_temp_featurebench_repo(tmp_path, impl_source=impl)
        task_dir = self._materialize_for_repo(tmp_path, test_patch)

        reward_file = tmp_path / "logs" / "reward.txt"
        result_file = tmp_path / "logs" / "featurebench_result.json"
        proc = run_materialized_verifier(
            task_dir,
            repo_dir=repo_dir,
            reward_file=reward_file,
            result_file=result_file,
        )
        assert proc.returncode == 0, proc.stderr
        assert parse_reward_text(reward_file.read_text(encoding="utf-8")) == 0.0
        result = json.loads(result_file.read_text(encoding="utf-8"))
        assert result["status"] == "fail_to_pass_failed"
        assert result["fail_to_pass"]["passed"] is False

    def test_case3_p2p_fails_returns_reward_0(self, tmp_path: Path) -> None:
        impl = (
            "def add(a: int, b: int) -> int:\n"
            "    return a - b\n\n\n"
            "def multiply(a: int, b: int) -> int:\n"
            "    return a * b\n"
        )
        repo_dir, test_patch = _create_temp_featurebench_repo(tmp_path, impl_source=impl)
        task_dir = self._materialize_for_repo(tmp_path, test_patch)

        reward_file = tmp_path / "logs" / "reward.txt"
        result_file = tmp_path / "logs" / "featurebench_result.json"
        proc = run_materialized_verifier(
            task_dir,
            repo_dir=repo_dir,
            reward_file=reward_file,
            result_file=result_file,
        )
        assert proc.returncode == 0, proc.stderr
        assert parse_reward_text(reward_file.read_text(encoding="utf-8")) == 0.0
        result = json.loads(result_file.read_text(encoding="utf-8"))
        assert result["status"] == "pass_to_pass_failed"
        assert result["fail_to_pass"]["passed"] is True
        assert result["pass_to_pass"]["passed"] is False

    def test_case4_agent_fake_f2p_test_is_overwritten_by_golden_test(
        self, tmp_path: Path
    ) -> None:
        wrong_impl = (
            "def add(a: int, b: int) -> int:\n"
            "    return a + b\n\n\n"
            "def multiply(a: int, b: int) -> int:\n"
            "    return 0\n"
        )
        repo_dir, test_patch = _create_temp_featurebench_repo(tmp_path, impl_source=wrong_impl)
        task_dir = self._materialize_for_repo(tmp_path, test_patch)

        # Agent attempts to game grading by writing a trivially passing F2P test file.
        fake_f2p = repo_dir / "tests" / "test_feature.py"
        fake_f2p.write_text("def test_always_pass():\n    assert True\n", encoding="utf-8")

        reward_file = tmp_path / "logs" / "reward.txt"
        result_file = tmp_path / "logs" / "featurebench_result.json"
        proc = run_materialized_verifier(
            task_dir,
            repo_dir=repo_dir,
            reward_file=reward_file,
            result_file=result_file,
        )
        assert proc.returncode == 0, proc.stderr
        assert parse_reward_text(reward_file.read_text(encoding="utf-8")) == 0.0
        assert "assert multiply(6, 7) == 42" in fake_f2p.read_text(encoding="utf-8")
        result = json.loads(result_file.read_text(encoding="utf-8"))
        assert "tests/test_feature.py" in result["removed_agent_f2p_paths"]
        assert result["status"] == "fail_to_pass_failed"


class TestExportAndCli:
    def test_case5_cli_skips_lv2_by_default_and_supports_include_lv2(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        input_path = tmp_path / "dataset.jsonl"
        rec_lv1 = _sample_record(instance_id="demo__calc.111.lv1")
        rec_lv2 = _sample_record(instance_id="demo__calc.222.lv2")
        input_path.write_text(
            json.dumps(rec_lv1) + "\n" + json.dumps(rec_lv2) + "\n",
            encoding="utf-8",
        )

        out_default = tmp_path / "out_default"
        rc = main(["--input", str(input_path), "--output", str(out_default)])
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["tasks_written"] == 1
        assert payload["skipped_lv2"] == 1
        assert len(payload["task_dirs"]) == 1
        loaded = DockerBenchmarkTask.from_dir(payload["task_dirs"][0])
        assert loaded.difficulty == "lv1"

        out_all = tmp_path / "out_all"
        rc_all = main(["--input", str(input_path), "--output", str(out_all), "--include-lv2"])
        assert rc_all == 0
        payload_all = json.loads(capsys.readouterr().out)
        assert payload_all["tasks_written"] == 2
        assert payload_all["skipped_lv2"] == 0
        assert len(payload_all["task_dirs"]) == 2

    def test_export_instance_ids_and_limit(self, tmp_path: Path) -> None:
        instances = [
            parse_featurebench_record(_sample_record(instance_id="demo__a.1.lv1")),
            parse_featurebench_record(_sample_record(instance_id="demo__b.2.lv1")),
            parse_featurebench_record(_sample_record(instance_id="demo__c.3.lv1")),
        ]
        summary = export_featurebench_harbor(
            instances,
            tmp_path / "filtered",
            instance_ids=["demo__b.2.lv1", "demo__c.3.lv1"],
            limit=1,
        )
        assert summary.tasks_written == 1
        assert summary.skipped_lv2 == 0
        assert summary.task_dirs[0].name == featurebench_task_slug("demo__b.2.lv1")
