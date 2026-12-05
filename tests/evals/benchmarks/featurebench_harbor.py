"""FeatureBench to Harbor benchmark adapter and offline task materializer.

Converts ``LiberCoders/FeatureBench`` records into Harbor-format Docker benchmark
tasks compatible with ``tests.evals.benchmarks.docker_workflow_eval`` while
enforcing strict anti-leakage boundaries:

- Strips ``/root/my_repo`` from the container image during Docker build.
- Applies the feature mask patch, deletes ``FAIL_TO_PASS`` test files, removes
  stale Python bytecode caches, and reinitializes a single-commit git repo in
  ``/testbed``.
- Keeps ``test_patch.diff``, ``spec.json``, ``verify_featurebench.py``, and
  ``test.sh`` strictly on the host under ``tests/`` so they are injected into
  the container only during the post-agent verification phase.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import shlex
import stat
import subprocess
import sys
import urllib.parse
import urllib.request
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

DEFAULT_TEST_CMD = "pytest -rA --tb=short --color=no"
DEFAULT_TIMEOUT_ONE = 120
DEFAULT_TIMEOUT_RUN = 1200
DEFAULT_ENV_NAME = "testbed"
DEFAULT_AGENT_TIMEOUT_SEC = 1800.0
MIN_VERIFIER_TIMEOUT_SEC = 600.0

HF_DATASETS_SERVER_URL = "https://datasets-server.huggingface.co/rows"
HF_FEATUREBENCH_DATASET = "LiberCoders/FeatureBench"
HF_FEATUREBENCH_CONFIG = "default"
HF_FETCH_BATCH_SIZE = 100

_INSTANCE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@+-]*$")
_DOCKER_IMAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/@:+-]*$")
_ENV_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_SPLIT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_SHELL_UNSAFE_CHARS = frozenset(";|&$`<>(){}\\'\"!#~*?\n\r\t\x00")
_SLUG_NON_ALNUM_RE = re.compile(r"[^a-z0-9-]+")
_SLUG_DASH_RUN_RE = re.compile(r"-{2,}")


def _validate_identifier(value: Any, *, field_name: str, pattern: re.Pattern[str]) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{field_name} must be a non-empty string, got {value!r}")
    if value.strip() != value or not pattern.fullmatch(value):
        raise ValueError(f"invalid {field_name}: {value!r}")
    if ".." in value:
        raise ValueError(f"{field_name} must not contain '..': {value!r}")
    return value


def _validate_image_name(value: Any) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"image_name must be a non-empty string, got {value!r}")
    if value.strip() != value or not _DOCKER_IMAGE_RE.fullmatch(value):
        raise ValueError(f"unsafe Docker image_name: {value!r}")
    if any(ch in _SHELL_UNSAFE_CHARS or ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError(f"unsafe Docker image_name: {value!r}")
    return value


def _validate_relative_posix_path(path: Any, *, field_name: str) -> str:
    if not isinstance(path, str) or not path:
        raise ValueError(f"{field_name} entries must be non-empty strings, got {path!r}")
    if path.strip() != path:
        raise ValueError(f"{field_name} path must not have leading/trailing whitespace: {path!r}")
    if any(ch in _SHELL_UNSAFE_CHARS or ord(ch) < 32 or ord(ch) == 127 for ch in path):
        raise ValueError(f"{field_name} path contains unsafe characters: {path!r}")
    file_part = path.split("::", 1)[0]
    if not file_part or file_part.startswith("/"):
        raise ValueError(f"{field_name} path must be relative POSIX path: {path!r}")
    parts = file_part.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"{field_name} path contains invalid segment: {path!r}")
    return path


def _validate_positive_int(value: Any, *, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{field_name} must be a positive integer, got {value!r}")
    return value


def _validate_timeout_sec(value: Any, *, field_name: str, allow_zero: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} must be a finite number, got {value!r}")
    numeric = float(value)
    if not math.isfinite(numeric) or numeric < 0 or (not allow_zero and numeric == 0):
        raise ValueError(f"{field_name} out of range: {value!r}")
    return 0.0 if numeric == 0 else numeric


def _validate_test_cmd(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"test_cmd must be a non-empty string, got {value!r}")
    if any(ch in "\n\r\x00" or (ord(ch) < 32 and ch != "\t") for ch in value):
        raise ValueError(f"test_cmd contains control characters: {value!r}")
    try:
        tokens = shlex.split(value)
    except ValueError as exc:
        raise ValueError(f"test_cmd has invalid shell quoting: {value!r}") from exc
    if not tokens:
        raise ValueError("test_cmd must contain at least one token")
    return value.strip()


def _validate_patch_targets(patch_text: str, *, field_name: str) -> None:
    """Validate that unified diff file headers only reference safe relative paths."""
    if not patch_text:
        return
    for raw_line in patch_text.splitlines():
        if raw_line.startswith("diff --git "):
            rest = raw_line[len("diff --git ") :].strip()
            parts = rest.split(" ")
            if len(parts) == 2 and parts[0].startswith("a/") and parts[1].startswith("b/"):
                _validate_relative_posix_path(parts[0][2:], field_name=field_name)
                _validate_relative_posix_path(parts[1][2:], field_name=field_name)
        elif raw_line.startswith("--- "):
            target = raw_line[4:].split("\t", 1)[0].strip()
            if target == "/dev/null":
                continue
            if target.startswith("a/"):
                target = target[2:]
            _validate_relative_posix_path(target, field_name=field_name)
        elif raw_line.startswith("+++ "):
            target = raw_line[4:].split("\t", 1)[0].strip()
            if target == "/dev/null":
                continue
            if target.startswith("b/"):
                target = target[2:]
            _validate_relative_posix_path(target, field_name=field_name)
        elif raw_line.startswith(("rename from ", "rename to ", "copy from ", "copy to ")):
            target = raw_line.split(" ", 2)[2].strip()
            _validate_relative_posix_path(target, field_name=field_name)


@dataclass(frozen=True)
class FeatureBenchRepoSettings:
    """Per-repository execution metadata from a FeatureBench record."""

    repository: str = ""
    test_cmd: str = DEFAULT_TEST_CMD
    timeout_one: int = DEFAULT_TIMEOUT_ONE
    timeout_run: int = DEFAULT_TIMEOUT_RUN
    use_uv: bool = False
    env_name: str = DEFAULT_ENV_NAME
    base_image: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.repository, str):
            raise ValueError(f"repository must be a string, got {self.repository!r}")
        object.__setattr__(self, "test_cmd", _validate_test_cmd(self.test_cmd))
        object.__setattr__(
            self,
            "timeout_one",
            _validate_positive_int(self.timeout_one, field_name="timeout_one"),
        )
        object.__setattr__(
            self,
            "timeout_run",
            _validate_positive_int(self.timeout_run, field_name="timeout_run"),
        )
        if not isinstance(self.use_uv, bool):
            raise ValueError(f"use_uv must be a bool, got {self.use_uv!r}")
        if self.env_name:
            _validate_identifier(self.env_name, field_name="env_name", pattern=_ENV_NAME_RE)
        if self.base_image:
            _validate_image_name(self.base_image)


@dataclass(frozen=True)
class FeatureBenchInstance:
    """Validated, immutable representation of one FeatureBench dataset record."""

    instance_id: str
    image_name: str
    repo: str
    base_commit: str
    problem_statement: str
    fail_to_pass: tuple[str, ...]
    pass_to_pass: tuple[str, ...]
    patch: str
    test_patch: str
    level: Literal[1, 2]
    repo_settings: FeatureBenchRepoSettings

    def __post_init__(self) -> None:
        _validate_identifier(self.instance_id, field_name="instance_id", pattern=_INSTANCE_ID_RE)
        _validate_image_name(self.image_name)
        if not isinstance(self.repo, str) or not self.repo.strip():
            raise ValueError(f"repo must be a non-empty string, got {self.repo!r}")
        if not isinstance(self.base_commit, str):
            raise ValueError(f"base_commit must be a string, got {self.base_commit!r}")
        if not isinstance(self.problem_statement, str) or not self.problem_statement.strip():
            raise ValueError("problem_statement must be a non-empty string")
        if self.level not in (1, 2):
            raise ValueError(f"level must be 1 or 2, got {self.level!r}")
        for path in self.fail_to_pass:
            _validate_relative_posix_path(path, field_name="fail_to_pass")
        for path in self.pass_to_pass:
            _validate_relative_posix_path(path, field_name="pass_to_pass")
        if not isinstance(self.patch, str):
            raise ValueError(f"patch must be a string, got {type(self.patch).__name__}")
        if not isinstance(self.test_patch, str):
            raise ValueError(f"test_patch must be a string, got {type(self.test_patch).__name__}")
        _validate_patch_targets(self.patch, field_name="patch")
        _validate_patch_targets(self.test_patch, field_name="test_patch")
        if not isinstance(self.repo_settings, FeatureBenchRepoSettings):
            raise ValueError("repo_settings must be a FeatureBenchRepoSettings instance")


@dataclass(frozen=True)
class FeatureBenchExportSummary:
    """Summary returned after materializing FeatureBench Harbor task directories."""

    output_dir: Path
    tasks_written: int
    skipped_lv2: int
    task_dirs: tuple[Path, ...]


def _parse_path_list(raw_value: Any, *, field_name: str) -> tuple[str, ...]:
    if raw_value is None or raw_value == "":
        return ()
    if isinstance(raw_value, str):
        try:
            decoded = json.loads(raw_value)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{field_name} string must be valid JSON list: {exc}") from exc
        raw_value = decoded
    if not isinstance(raw_value, (list, tuple)):
        raise ValueError(f"{field_name} must be a list of paths, got {type(raw_value).__name__}")
    return tuple(
        _validate_relative_posix_path(item, field_name=field_name) for item in raw_value
    )


def _parse_repo_settings(raw_value: Any, *, fallback_repo: str) -> FeatureBenchRepoSettings:
    if raw_value is None or raw_value == "":
        return FeatureBenchRepoSettings(repository=fallback_repo)
    if isinstance(raw_value, FeatureBenchRepoSettings):
        return raw_value
    if isinstance(raw_value, str):
        try:
            decoded = json.loads(raw_value)
        except json.JSONDecodeError as exc:
            raise ValueError(f"repo_settings string must be valid JSON object: {exc}") from exc
        raw_value = decoded
    if not isinstance(raw_value, Mapping):
        raise ValueError(
            f"repo_settings must be a mapping or JSON object string, got {type(raw_value).__name__}"
        )

    repository = str(raw_value.get("repository") or fallback_repo)
    raw_test_cmd = raw_value.get("test_cmd")
    test_cmd = str(raw_test_cmd) if raw_test_cmd else DEFAULT_TEST_CMD

    raw_timeout_one = raw_value.get("timeout_one", DEFAULT_TIMEOUT_ONE)
    timeout_one = DEFAULT_TIMEOUT_ONE if raw_timeout_one is None else raw_timeout_one
    raw_timeout_run = raw_value.get("timeout_run", DEFAULT_TIMEOUT_RUN)
    timeout_run = DEFAULT_TIMEOUT_RUN if raw_timeout_run is None else raw_timeout_run

    raw_use_uv = raw_value.get("use_uv", False)
    if raw_use_uv is None:
        use_uv = False
    elif isinstance(raw_use_uv, bool):
        use_uv = raw_use_uv
    else:
        raise ValueError(f"repo_settings.use_uv must be a bool, got {raw_use_uv!r}")

    raw_env_name = raw_value.get("env_name")
    env_name = str(raw_env_name) if raw_env_name else DEFAULT_ENV_NAME

    raw_base_image = raw_value.get("base_image")
    base_image = str(raw_base_image) if raw_base_image else ""

    return FeatureBenchRepoSettings(
        repository=repository,
        test_cmd=test_cmd,
        timeout_one=timeout_one,
        timeout_run=timeout_run,
        use_uv=use_uv,
        env_name=env_name,
        base_image=base_image,
    )


def _infer_level(raw_level: Any, instance_id: str) -> Literal[1, 2]:
    if raw_level is not None and raw_level != "":
        if isinstance(raw_level, bool):
            raise ValueError(f"invalid level: {raw_level!r}")
        if raw_level in (1, "1"):
            return 1
        if raw_level in (2, "2"):
            return 2
        if isinstance(raw_level, str):
            normalized = raw_level.strip().lower()
            if normalized in ("1", "lv1", "level1", "level_1"):
                return 1
            if normalized in ("2", "lv2", "level2", "level_2"):
                return 2
        raise ValueError(f"unsupported FeatureBench level: {raw_level!r}")

    lowered = instance_id.lower()
    if lowered.endswith((".lv2", "_lv2", "-lv2")):
        return 2
    if lowered.endswith((".lv1", "_lv1", "-lv1")):
        return 1
    return 1


def parse_featurebench_record(raw: Mapping[str, Any]) -> FeatureBenchInstance:
    """Parse and strictly validate a raw FeatureBench dataset record."""
    if not isinstance(raw, Mapping):
        raise ValueError(f"FeatureBench record must be a mapping, got {type(raw).__name__}")

    instance_id = _validate_identifier(
        raw.get("instance_id"), field_name="instance_id", pattern=_INSTANCE_ID_RE
    )
    image_name = _validate_image_name(raw.get("image_name"))

    repo_raw = raw.get("repo")
    if not isinstance(repo_raw, str) or not repo_raw.strip():
        raise ValueError(f"repo must be a non-empty string, got {repo_raw!r}")
    repo = repo_raw.strip()

    base_commit_raw = raw.get("base_commit", "")
    if base_commit_raw is None:
        base_commit = ""
    elif isinstance(base_commit_raw, str):
        base_commit = base_commit_raw.strip()
    else:
        raise ValueError(f"base_commit must be a string, got {base_commit_raw!r}")

    problem_statement = raw.get("problem_statement")
    if not isinstance(problem_statement, str) or not problem_statement.strip():
        raise ValueError("problem_statement must be a non-empty string")

    raw_f2p = raw.get("FAIL_TO_PASS") if "FAIL_TO_PASS" in raw else raw.get("fail_to_pass")
    raw_p2p = raw.get("PASS_TO_PASS") if "PASS_TO_PASS" in raw else raw.get("pass_to_pass")
    fail_to_pass = _parse_path_list(raw_f2p, field_name="FAIL_TO_PASS")
    pass_to_pass = _parse_path_list(raw_p2p, field_name="PASS_TO_PASS")

    patch_raw = raw.get("patch", "")
    test_patch_raw = raw.get("test_patch", "")
    patch = "" if patch_raw is None else patch_raw
    test_patch = "" if test_patch_raw is None else test_patch_raw
    if not isinstance(patch, str):
        raise ValueError(f"patch must be a string, got {type(patch).__name__}")
    if not isinstance(test_patch, str):
        raise ValueError(f"test_patch must be a string, got {type(test_patch).__name__}")

    level = _infer_level(raw.get("level"), instance_id)
    repo_settings = _parse_repo_settings(raw.get("repo_settings"), fallback_repo=repo)

    return FeatureBenchInstance(
        instance_id=instance_id,
        image_name=image_name,
        repo=repo,
        base_commit=base_commit,
        problem_statement=problem_statement,
        fail_to_pass=fail_to_pass,
        pass_to_pass=pass_to_pass,
        patch=patch,
        test_patch=test_patch,
        level=level,
        repo_settings=repo_settings,
    )


def _unwrap_hf_row(item: Any) -> Mapping[str, Any]:
    if isinstance(item, Mapping) and isinstance(item.get("row"), Mapping):
        return item["row"]
    if isinstance(item, Mapping):
        return item
    raise ValueError(f"expected record object, got {type(item).__name__}")


def load_featurebench_file(path: Path | str) -> list[FeatureBenchInstance]:
    """Load FeatureBench records from JSONL, JSON array, or HF datasets-server JSON."""
    source = Path(path).expanduser().resolve()
    text = source.read_text(encoding="utf-8")
    stripped = text.strip()
    if not stripped:
        return []

    parsed: Any = None
    whole_json_ok = False
    if stripped[0] in "[{":
        try:
            parsed = json.loads(stripped)
            whole_json_ok = True
        except json.JSONDecodeError:
            whole_json_ok = False

    records: list[Mapping[str, Any]] = []
    if whole_json_ok:
        if isinstance(parsed, list):
            records = [_unwrap_hf_row(item) for item in parsed]
        elif isinstance(parsed, Mapping):
            rows = parsed.get("rows")
            if isinstance(rows, list):
                records = [_unwrap_hf_row(item) for item in rows]
            else:
                records = [_unwrap_hf_row(parsed)]
        else:
            raise ValueError(
                f"unsupported FeatureBench JSON payload type: {type(parsed).__name__}"
            )
    else:
        for line_no, line in enumerate(text.splitlines(), start=1):
            content = line.strip()
            if not content:
                continue
            try:
                decoded = json.loads(content)
            except json.JSONDecodeError as exc:
                raise ValueError(f"invalid JSONL at {source}:{line_no}: {exc}") from exc
            records.append(_unwrap_hf_row(decoded))

    return [parse_featurebench_record(rec) for rec in records]


def fetch_featurebench_split(
    split: str = "lite",
    *,
    limit: int | None = None,
    offset: int = 0,
    timeout_sec: float = 30.0,
) -> list[FeatureBenchInstance]:
    """Fetch paginated rows from HuggingFace datasets-server for FeatureBench."""
    _validate_identifier(split, field_name="split", pattern=_SPLIT_NAME_RE)
    if isinstance(offset, bool) or offset < 0:
        raise ValueError(f"offset must be >= 0, got {offset!r}")
    if limit is not None and (isinstance(limit, bool) or limit < 0):
        raise ValueError(f"limit must be >= 0 or None, got {limit!r}")
    timeout = _validate_timeout_sec(timeout_sec, field_name="timeout_sec", allow_zero=False)
    if limit == 0:
        return []

    instances: list[FeatureBenchInstance] = []
    current_offset = offset

    while True:
        remaining = HF_FETCH_BATCH_SIZE if limit is None else min(
            HF_FETCH_BATCH_SIZE, limit - len(instances)
        )
        if remaining <= 0:
            break
        query = urllib.parse.urlencode(
            {
                "dataset": HF_FEATUREBENCH_DATASET,
                "config": HF_FEATUREBENCH_CONFIG,
                "split": split,
                "offset": current_offset,
                "length": remaining,
            },
            safe="/",
        )
        url = f"{HF_DATASETS_SERVER_URL}?{query}"
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            payload = json.loads(resp.read().decode("utf-8"))

        if not isinstance(payload, Mapping) or not isinstance(payload.get("rows"), list):
            raise ValueError(f"unexpected datasets-server response payload from {url}")
        rows = payload["rows"]
        if not rows:
            break

        for row_item in rows:
            instances.append(parse_featurebench_record(_unwrap_hf_row(row_item)))
            if limit is not None and len(instances) >= limit:
                return instances

        current_offset += len(rows)
        num_rows_total = payload.get("num_rows_total")
        if len(rows) < remaining:
            break
        if isinstance(num_rows_total, int) and current_offset >= num_rows_total:
            break

    return instances


def is_deletion_test_patch(test_patch: str) -> bool:
    """Return True when ``test_patch`` deletes test files (needs ``git apply -R``)."""
    if not test_patch.strip():
        return False
    deleted_files = 0
    added_files = 0
    for line in test_patch.splitlines():
        if line.startswith("deleted file mode ") or line == "+++ /dev/null":
            deleted_files += 1
        elif line.startswith("new file mode ") or line == "--- /dev/null":
            added_files += 1
    return deleted_files > 0 and added_files == 0


def featurebench_task_slug(instance_id: str) -> str:
    """Convert a FeatureBench ``instance_id`` to a deterministic Harbor directory slug."""
    _validate_identifier(instance_id, field_name="instance_id", pattern=_INSTANCE_ID_RE)
    digest = hashlib.sha256(instance_id.encode("utf-8")).hexdigest()[:8]
    normalized = _SLUG_NON_ALNUM_RE.sub("-", instance_id.lower())
    normalized = _SLUG_DASH_RUN_RE.sub("-", normalized).strip("-")
    if not normalized:
        normalized = "fb"
    prefix = normalized[:55].rstrip("-")
    if not prefix:
        prefix = "fb"
    return f"{prefix}-{digest}"


def _toml_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _render_task_toml(
    instance: FeatureBenchInstance,
    *,
    agent_timeout_sec: float,
    verifier_timeout_sec: float,
) -> str:
    difficulty = f"lv{instance.level}"
    lines = [
        "[metadata]",
        f"benchmark = {_toml_string('featurebench')}",
        f"instance_id = {_toml_string(instance.instance_id)}",
        f"repo = {_toml_string(instance.repo)}",
        f"base_commit = {_toml_string(instance.base_commit)}",
        f"level = {instance.level}",
        f"category = {_toml_string('feature_implementation')}",
        f"difficulty = {_toml_string(difficulty)}",
        f"language = {_toml_string('python')}",
        f"source_image = {_toml_string(instance.image_name)}",
        f"fail_to_pass_count = {len(instance.fail_to_pass)}",
        f"pass_to_pass_count = {len(instance.pass_to_pass)}",
        "",
        "[environment]",
        "# docker_image omitted intentionally so environment/Dockerfile is built and cached.",
        "",
        "[agent]",
        f"timeout_sec = {agent_timeout_sec:g}",
        "",
        "[verifier]",
        f"timeout_sec = {verifier_timeout_sec:g}",
        "",
    ]
    return "\n".join(lines)


def _render_instruction_md(instance: FeatureBenchInstance) -> str:
    header_commit = f" (`{instance.base_commit}`)" if instance.base_commit else ""
    parts = [
        f"# FeatureBench Task: {instance.instance_id}",
        "",
        f"- Repository: `{instance.repo}`{header_commit}",
        "- Workspace: `/testbed`",
        "- Network access: disabled",
        "",
        "## Problem Statement",
        "",
        instance.problem_statement.rstrip("\n"),
        "",
        "## Workspace Instructions",
        "",
        "- Implement the required changes inside `/testbed`.",
        "- Do not rely on external network access.",
        "- Keep existing functionality intact while satisfying the specification above.",
        "",
    ]
    return "\n".join(parts)


def _render_dockerfile(instance: FeatureBenchInstance, *, has_mask_patch: bool) -> str:
    lines = [f"FROM {instance.image_name}", ""]
    if instance.level == 1:
        if has_mask_patch:
            lines.append("COPY mask.patch /tmp/fb_mask.patch")
        steps: list[str] = [
            "set -eu",
            "if [ -d /root/my_repo ]; then rm -rf /testbed && cp -a /root/my_repo /testbed; fi",
            "rm -rf /root/my_repo",
            "cd /testbed",
        ]
        if has_mask_patch:
            steps.append(
                "git -c safe.directory=/testbed apply --whitespace=fix /tmp/fb_mask.patch"
            )
            steps.append("rm -f /tmp/fb_mask.patch")
        if instance.fail_to_pass:
            file_targets = sorted(
                {path.split("::", 1)[0] for path in instance.fail_to_pass}
            )
            quoted = " ".join(shlex.quote(path) for path in file_targets)
            steps.append(f"rm -f -- {quoted}")
        steps.extend(
            [
                "find /testbed -type d -name '__pycache__' -exec rm -rf {} +",
                r"find /testbed -type f \( -name '*.pyc' -o -name '*.pyo' \) -delete",
                "rm -rf /testbed/.git",
                "git -C /testbed init",
                'git -C /testbed config user.name "FeatureBench"',
                'git -C /testbed config user.email "fb@bench.com"',
                "git -C /testbed add -A",
                'git -C /testbed commit -m "FeatureBench baseline" --allow-empty',
            ]
        )
        joined = " \\\n    && ".join(steps)
        lines.append(f"RUN {joined}")
        lines.append("")
        lines.append("WORKDIR /testbed")
        lines.append("")
        return "\n".join(lines)

    # Level 2: scratch repo with zero source leakage.
    readme_line = shlex.quote(f"# {instance.repo}\n")
    lv2_steps = [
        "set -eu",
        "rm -rf /root/my_repo /testbed",
        "mkdir -p /testbed",
        f"printf '%s' {readme_line} > /testbed/README.md",
        "git -C /testbed init",
        'git -C /testbed config user.name "FeatureBench"',
        'git -C /testbed config user.email "fb@bench.com"',
        "git -C /testbed add -A",
        'git -C /testbed commit -m "FeatureBench baseline" --allow-empty',
    ]
    joined_lv2 = " \\\n    && ".join(lv2_steps)
    lines.append(f"RUN {joined_lv2}")
    lines.append("")
    lines.append("WORKDIR /testbed")
    lines.append("")
    return "\n".join(lines)


def _render_spec_dict(instance: FeatureBenchInstance) -> dict[str, Any]:
    return {
        "env_name": instance.repo_settings.env_name,
        "fail_to_pass": list(instance.fail_to_pass),
        "instance_id": instance.instance_id,
        "level": instance.level,
        "pass_to_pass": list(instance.pass_to_pass),
        "test_cmd": instance.repo_settings.test_cmd,
        "test_patch_is_deletion": is_deletion_test_patch(instance.test_patch),
        "timeout_one": instance.repo_settings.timeout_one,
        "use_uv": instance.repo_settings.use_uv,
    }


def _render_test_sh(instance: FeatureBenchInstance) -> str:
    env_name = shlex.quote(instance.repo_settings.env_name or DEFAULT_ENV_NAME)
    return "\n".join(
        [
            "#!/usr/bin/env bash",
            "set -euo pipefail",
            "",
            "mkdir -p /logs/verifier",
            "",
            "if [ -f /opt/miniconda3/etc/profile.d/conda.sh ]; then",
            "  # shellcheck disable=SC1091",
            "  source /opt/miniconda3/etc/profile.d/conda.sh",
            f"  conda activate {env_name} >/dev/null 2>&1 || true",
            "elif [ -f /opt/conda/etc/profile.d/conda.sh ]; then",
            "  # shellcheck disable=SC1091",
            "  source /opt/conda/etc/profile.d/conda.sh",
            f"  conda activate {env_name} >/dev/null 2>&1 || true",
            "fi",
            "",
            'PYTHON_BIN="$(command -v python3 || command -v python || true)"',
            'if [ -z "$PYTHON_BIN" ]; then',
            '  printf "0.0\\n" > /logs/verifier/reward.txt',
            '  echo "error: neither python3 nor python found in PATH" >&2',
            "  exit 1",
            "fi",
            "",
            '"$PYTHON_BIN" /tests/verify_featurebench.py \\',
            "  --spec /tests/spec.json \\",
            "  --test-patch /tests/test_patch.diff \\",
            "  --repo-dir /testbed \\",
            "  --reward-file /logs/verifier/reward.txt \\",
            "  --result-file /logs/verifier/featurebench_result.json",
            "",
        ]
    )


def render_verify_featurebench_script() -> str:
    """Return the standalone Python 3.10+ stdlib-only container verifier script."""
    return '''#!/usr/bin/env python3
"""Standalone FeatureBench verifier executed inside the Harbor container."""

from __future__ import annotations

import argparse
import json
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

_SHELL_UNSAFE_CHARS = frozenset(";|&$`<>(){}\\\\'\\"!#~*?\\n\\r\\t\\x00")


def _tail(text: str, *, max_chars: int = 4000) -> str:
    if len(text) <= max_chars:
        return text
    return text[-max_chars:]


def _safe_repo_target(repo_dir: Path, raw_path: str) -> Path:
    if not raw_path or raw_path.strip() != raw_path:
        raise ValueError(f"invalid test path: {raw_path!r}")
    if any(ch in _SHELL_UNSAFE_CHARS or ord(ch) < 32 or ord(ch) == 127 for ch in raw_path):
        raise ValueError(f"unsafe test path: {raw_path!r}")
    file_part = raw_path.split("::", 1)[0]
    if not file_part or file_part.startswith("/"):
        raise ValueError(f"test path must be relative: {raw_path!r}")
    parts = file_part.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"test path contains invalid segment: {raw_path!r}")
    repo_root = repo_dir.resolve()
    candidate = (repo_root / file_part).resolve()
    if not candidate.is_relative_to(repo_root):
        raise ValueError(f"test path escapes repo root: {raw_path!r}")
    return candidate


def _write_outputs(
    reward_file: Path,
    result_file: Path,
    reward: float,
    payload: dict[str, Any],
) -> None:
    reward_file.parent.mkdir(parents=True, exist_ok=True)
    result_file.parent.mkdir(parents=True, exist_ok=True)
    reward_file.write_text(f"{reward:.1f}\\n", encoding="utf-8")
    result_file.write_text(
        json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\\n",
        encoding="utf-8",
    )


def _build_test_argv(test_cmd: str, targets: list[str], *, use_uv: bool) -> list[str]:
    tokens = shlex.split(test_cmd)
    if not tokens:
        raise ValueError("test_cmd is empty")
    if use_uv and tokens[0] != "uv":
        tokens = ["uv", "run", *tokens]
    elif tokens[0] == "pytest" and shutil.which("pytest") is None:
        tokens = [sys.executable, "-m", "pytest", *tokens[1:]]
    return [*tokens, *targets]


def _run_suite(
    *,
    name: str,
    test_cmd: str,
    targets: list[str],
    repo_dir: Path,
    use_uv: bool,
    timeout_one: int,
) -> dict[str, Any]:
    if not targets:
        return {
            "name": name,
            "targets": [],
            "skipped": True,
            "passed": True,
            "exit_code": 0,
            "timed_out": False,
            "duration_sec": 0.0,
            "stdout_tail": "",
            "stderr_tail": "",
        }
    argv = _build_test_argv(test_cmd, targets, use_uv=use_uv)
    suite_timeout = max(60, int(timeout_one) * max(len(targets), 1))
    started = time.monotonic()
    try:
        proc = subprocess.run(
            argv,
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            timeout=suite_timeout,
            check=False,
        )
        duration = round(time.monotonic() - started, 3)
        return {
            "name": name,
            "command": argv,
            "targets": targets,
            "skipped": False,
            "passed": proc.returncode == 0,
            "exit_code": proc.returncode,
            "timed_out": False,
            "duration_sec": duration,
            "stdout_tail": _tail(proc.stdout or ""),
            "stderr_tail": _tail(proc.stderr or ""),
        }
    except subprocess.TimeoutExpired as exc:
        duration = round(time.monotonic() - started, 3)
        stdout = (
            exc.stdout.decode("utf-8", errors="replace")
            if isinstance(exc.stdout, bytes)
            else (exc.stdout or "")
        )
        stderr = (
            exc.stderr.decode("utf-8", errors="replace")
            if isinstance(exc.stderr, bytes)
            else (exc.stderr or "")
        )
        return {
            "name": name,
            "command": argv,
            "targets": targets,
            "skipped": False,
            "passed": False,
            "exit_code": 124,
            "timed_out": True,
            "duration_sec": duration,
            "stdout_tail": _tail(stdout),
            "stderr_tail": _tail(stderr),
        }


def verify(
    *,
    spec_path: Path,
    test_patch_path: Path,
    repo_dir: Path,
    reward_file: Path,
    result_file: Path,
    lv2_base_tests_dir: Path,
) -> int:
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    instance_id = str(spec.get("instance_id") or "")
    level = int(spec.get("level") or 1)
    fail_to_pass = [str(p) for p in (spec.get("fail_to_pass") or [])]
    pass_to_pass = [str(p) for p in (spec.get("pass_to_pass") or [])]
    test_cmd = str(spec.get("test_cmd") or "pytest -rA --tb=short --color=no")
    timeout_one = int(spec.get("timeout_one") or 120)
    use_uv = bool(spec.get("use_uv", False))
    test_patch_is_deletion = bool(spec.get("test_patch_is_deletion", False))

    result: dict[str, Any] = {
        "instance_id": instance_id,
        "level": level,
        "reward": 0.0,
        "status": "failed",
        "fail_to_pass": None,
        "pass_to_pass": None,
        "error": None,
    }

    if level == 2:
        if not lv2_base_tests_dir.is_dir() or not any(lv2_base_tests_dir.iterdir()):
            result["status"] = "lv2_missing_base_tests"
            result["error"] = (
                "Level 2 verification requires base repository tests bundled under "
                f"{lv2_base_tests_dir}; /root/my_repo is intentionally absent from the image."
            )
            _write_outputs(reward_file, result_file, 0.0, result)
            return 0
        result["status"] = "lv2_unsupported"
        result["error"] = "Level 2 automated test execution is not enabled in offline verifier."
        _write_outputs(reward_file, result_file, 0.0, result)
        return 0

    if not fail_to_pass:
        result["status"] = "empty_fail_to_pass"
        result["error"] = "spec.json has no fail_to_pass test targets."
        _write_outputs(reward_file, result_file, 0.0, result)
        return 0

    # Step 1: remove any agent-created or modified files at FAIL_TO_PASS paths.
    try:
        removed_paths: list[str] = []
        for rel_path in fail_to_pass:
            target = _safe_repo_target(repo_dir, rel_path)
            if target.is_symlink() or target.is_file():
                target.unlink()
                removed_paths.append(rel_path)
            elif target.is_dir():
                shutil.rmtree(target)
                removed_paths.append(rel_path)
        for rel_path in pass_to_pass:
            _safe_repo_target(repo_dir, rel_path)
        result["removed_agent_f2p_paths"] = removed_paths
    except ValueError as exc:
        result["status"] = "invalid_spec_path"
        result["error"] = str(exc)
        _write_outputs(reward_file, result_file, 0.0, result)
        return 0

    # Step 2: restore golden FAIL_TO_PASS tests via test_patch.diff.
    patch_text = test_patch_path.read_text(encoding="utf-8") if test_patch_path.is_file() else ""
    if patch_text.strip():
        apply_cmd = ["git", "-c", f"safe.directory={repo_dir.resolve()}", "apply"]
        if test_patch_is_deletion:
            apply_cmd.append("-R")
        apply_cmd.extend(["--whitespace=fix", str(test_patch_path.resolve())])
        apply_proc = subprocess.run(
            apply_cmd,
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        result["test_patch_apply"] = {
            "command": apply_cmd,
            "exit_code": apply_proc.returncode,
            "stdout_tail": _tail(apply_proc.stdout or ""),
            "stderr_tail": _tail(apply_proc.stderr or ""),
        }
        if apply_proc.returncode != 0:
            result["status"] = "test_patch_apply_failed"
            result["error"] = f"git apply failed with exit code {apply_proc.returncode}"
            _write_outputs(reward_file, result_file, 0.0, result)
            return 0

    # Step 3: run FAIL_TO_PASS tests.
    f2p_result = _run_suite(
        name="fail_to_pass",
        test_cmd=test_cmd,
        targets=fail_to_pass,
        repo_dir=repo_dir,
        use_uv=use_uv,
        timeout_one=timeout_one,
    )
    result["fail_to_pass"] = f2p_result

    if not f2p_result["passed"]:
        result["status"] = "fail_to_pass_failed"
        result["pass_to_pass"] = {
            "name": "pass_to_pass",
            "targets": pass_to_pass,
            "skipped": True,
            "skipped_reason": "fail_to_pass_failed",
            "passed": False,
        }
        _write_outputs(reward_file, result_file, 0.0, result)
        return 0

    # Step 4: run PASS_TO_PASS tests.
    p2p_result = _run_suite(
        name="pass_to_pass",
        test_cmd=test_cmd,
        targets=pass_to_pass,
        repo_dir=repo_dir,
        use_uv=use_uv,
        timeout_one=timeout_one,
    )
    result["pass_to_pass"] = p2p_result

    passed = bool(f2p_result["passed"]) and bool(p2p_result["passed"])
    reward = 1.0 if passed else 0.0
    result["reward"] = reward
    result["status"] = "passed" if passed else "pass_to_pass_failed"
    _write_outputs(reward_file, result_file, reward, result)
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Verify a FeatureBench task inside Harbor.")
    parser.add_argument("--spec", type=Path, default=Path("/tests/spec.json"))
    parser.add_argument("--test-patch", type=Path, default=Path("/tests/test_patch.diff"))
    parser.add_argument("--repo-dir", type=Path, default=Path("/testbed"))
    parser.add_argument("--reward-file", type=Path, default=Path("/logs/verifier/reward.txt"))
    parser.add_argument(
        "--result-file",
        type=Path,
        default=Path("/logs/verifier/featurebench_result.json"),
    )
    parser.add_argument(
        "--lv2-base-tests-dir",
        type=Path,
        default=Path("/tests/lv2_base_tests"),
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    return verify(
        spec_path=args.spec,
        test_patch_path=args.test_patch,
        repo_dir=args.repo_dir,
        reward_file=args.reward_file,
        result_file=args.result_file,
        lv2_base_tests_dir=args.lv2_base_tests_dir,
    )


if __name__ == "__main__":
    raise SystemExit(main())
'''


def run_materialized_verifier(
    task_dir: Path | str,
    *,
    repo_dir: Path | str,
    reward_file: Path | str,
    result_file: Path | str,
    lv2_base_tests_dir: Path | str | None = None,
    python_executable: str | None = None,
    timeout_sec: float = 120.0,
) -> subprocess.CompletedProcess[str]:
    """Execute a materialized Harbor task's ``tests/verify_featurebench.py`` offline."""
    root = Path(task_dir).expanduser().resolve()
    script_path = root / "tests" / "verify_featurebench.py"
    spec_path = root / "tests" / "spec.json"
    test_patch_path = root / "tests" / "test_patch.diff"
    argv = [
        python_executable or sys.executable,
        str(script_path),
        "--spec",
        str(spec_path),
        "--test-patch",
        str(test_patch_path),
        "--repo-dir",
        str(Path(repo_dir).expanduser().resolve()),
        "--reward-file",
        str(Path(reward_file).expanduser().resolve()),
        "--result-file",
        str(Path(result_file).expanduser().resolve()),
    ]
    if lv2_base_tests_dir is not None:
        argv.extend(["--lv2-base-tests-dir", str(Path(lv2_base_tests_dir).expanduser().resolve())])
    return subprocess.run(
        argv,
        capture_output=True,
        text=True,
        timeout=timeout_sec,
        check=False,
    )


def _ensure_trailing_newline(text: str) -> str:
    if not text:
        return ""
    return text if text.endswith("\n") else f"{text}\n"


def materialize_featurebench_task(
    instance: FeatureBenchInstance,
    task_dir: Path | str,
    *,
    agent_timeout_sec: float = DEFAULT_AGENT_TIMEOUT_SEC,
    verifier_timeout_sec: float | None = None,
) -> Path:
    """Materialize one ``FeatureBenchInstance`` into a Harbor-format task directory."""
    validated_agent_timeout = _validate_timeout_sec(
        agent_timeout_sec, field_name="agent_timeout_sec", allow_zero=True
    )
    resolved_verifier_timeout = (
        _validate_timeout_sec(
            verifier_timeout_sec, field_name="verifier_timeout_sec", allow_zero=False
        )
        if verifier_timeout_sec is not None
        else max(MIN_VERIFIER_TIMEOUT_SEC, float(instance.repo_settings.timeout_run))
    )

    root = Path(task_dir).expanduser().resolve()
    env_dir = root / "environment"
    tests_dir = root / "tests"
    env_dir.mkdir(parents=True, exist_ok=True)
    tests_dir.mkdir(parents=True, exist_ok=True)

    has_mask_patch = instance.level == 1 and bool(instance.patch.strip())
    mask_patch_path = env_dir / "mask.patch"
    if has_mask_patch:
        mask_patch_path.write_text(_ensure_trailing_newline(instance.patch), encoding="utf-8")
    elif mask_patch_path.exists():
        mask_patch_path.unlink()

    (root / "task.toml").write_text(
        _render_task_toml(
            instance,
            agent_timeout_sec=validated_agent_timeout,
            verifier_timeout_sec=resolved_verifier_timeout,
        ),
        encoding="utf-8",
    )
    (root / "instruction.md").write_text(_render_instruction_md(instance), encoding="utf-8")
    (env_dir / "Dockerfile").write_text(
        _render_dockerfile(instance, has_mask_patch=has_mask_patch),
        encoding="utf-8",
    )

    (tests_dir / "test_patch.diff").write_text(
        _ensure_trailing_newline(instance.test_patch),
        encoding="utf-8",
    )
    (tests_dir / "spec.json").write_text(
        json.dumps(_render_spec_dict(instance), indent=2, sort_keys=True, ensure_ascii=False)
        + "\n",
        encoding="utf-8",
    )

    verify_py = tests_dir / "verify_featurebench.py"
    verify_py.write_text(render_verify_featurebench_script(), encoding="utf-8")
    verify_py.chmod(stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH)

    test_sh = tests_dir / "test.sh"
    test_sh.write_text(_render_test_sh(instance), encoding="utf-8")
    test_sh.chmod(stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH)

    return root


def export_featurebench_harbor(
    instances: Sequence[FeatureBenchInstance],
    output_dir: Path | str,
    *,
    include_lv2: bool = False,
    instance_ids: Sequence[str] | None = None,
    limit: int | None = None,
    agent_timeout_sec: float = DEFAULT_AGENT_TIMEOUT_SEC,
    verifier_timeout_sec: float | None = None,
) -> FeatureBenchExportSummary:
    """Export FeatureBench instances into Harbor task directories under ``output_dir``."""
    if limit is not None and (isinstance(limit, bool) or limit < 0):
        raise ValueError(f"limit must be >= 0 or None, got {limit!r}")
    out_root = Path(output_dir).expanduser().resolve()
    out_root.mkdir(parents=True, exist_ok=True)

    id_filter = set(instance_ids) if instance_ids is not None else None
    written_dirs: list[Path] = []
    seen_slugs: set[str] = set()
    skipped_lv2 = 0

    for instance in instances:
        if id_filter is not None and instance.instance_id not in id_filter:
            continue
        if instance.level == 2 and not include_lv2:
            skipped_lv2 += 1
            continue
        if limit is not None and len(written_dirs) >= limit:
            break
        slug = featurebench_task_slug(instance.instance_id)
        if slug in seen_slugs:
            raise ValueError(
                f"duplicate FeatureBench task slug {slug!r} for instance {instance.instance_id!r}"
            )
        seen_slugs.add(slug)
        task_dir = materialize_featurebench_task(
            instance,
            out_root / slug,
            agent_timeout_sec=agent_timeout_sec,
            verifier_timeout_sec=verifier_timeout_sec,
        )
        written_dirs.append(task_dir)

    return FeatureBenchExportSummary(
        output_dir=out_root,
        tasks_written=len(written_dirs),
        skipped_lv2=skipped_lv2,
        task_dirs=tuple(written_dirs),
    )


def build_arg_parser() -> argparse.ArgumentParser:
    """Build CLI argument parser for exporting FeatureBench Harbor tasks."""
    parser = argparse.ArgumentParser(
        prog="python -m tests.evals.benchmarks.featurebench_harbor",
        description="Convert FeatureBench dataset records into Harbor Docker benchmark tasks.",
    )
    parser.add_argument(
        "--input",
        type=Path,
        default=None,
        help="Path to local FeatureBench JSONL, JSON array, or HF rows JSON file.",
    )
    parser.add_argument(
        "--fetch",
        action="store_true",
        help="Fetch rows from HuggingFace datasets-server (LiberCoders/FeatureBench).",
    )
    parser.add_argument(
        "--split",
        type=str,
        default="lite",
        help="HuggingFace dataset split to fetch when --fetch is used (default: lite).",
    )
    parser.add_argument(
        "--offset",
        type=int,
        default=0,
        help="Starting row offset when --fetch is used (default: 0).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        required=True,
        help="Destination directory for materialized Harbor task subdirectories.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Maximum number of Harbor tasks to export.",
    )
    parser.add_argument(
        "--instance-id",
        action="append",
        dest="instance_ids",
        default=None,
        help="Filter to specific instance_id (repeatable).",
    )
    parser.add_argument(
        "--include-lv2",
        action="store_true",
        help="Include Level 2 (from-scratch) FeatureBench tasks in addition to Level 1.",
    )
    parser.add_argument(
        "--agent-timeout",
        type=float,
        default=DEFAULT_AGENT_TIMEOUT_SEC,
        help=f"Agent timeout in seconds (default: {DEFAULT_AGENT_TIMEOUT_SEC:g}).",
    )
    parser.add_argument(
        "--verifier-timeout",
        type=float,
        default=None,
        help="Override verifier timeout in seconds (default: max(600, timeout_run)).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for exporting FeatureBench tasks to Harbor format."""
    args = build_arg_parser().parse_args(argv)
    if (args.input is None) == (not args.fetch):
        print("error: provide exactly one of --input or --fetch", file=sys.stderr)
        return 2

    if args.input is not None:
        instances = load_featurebench_file(args.input)
    else:
        fetch_limit = args.limit if (args.include_lv2 and not args.instance_ids) else None
        instances = fetch_featurebench_split(
            args.split,
            limit=fetch_limit,
            offset=args.offset,
        )

    summary = export_featurebench_harbor(
        instances,
        args.output,
        include_lv2=args.include_lv2,
        instance_ids=args.instance_ids,
        limit=args.limit,
        agent_timeout_sec=args.agent_timeout,
        verifier_timeout_sec=args.verifier_timeout,
    )
    print(
        json.dumps(
            {
                "output_dir": str(summary.output_dir),
                "tasks_written": summary.tasks_written,
                "skipped_lv2": summary.skipped_lv2,
                "task_dirs": [str(path) for path in summary.task_dirs],
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
