"""Offline Codex CLI protocol tests against a real fixture subprocess."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from olympus.core.contracts import BudgetPolicy, RunMode
from olympus.core.store import RunStore
from olympus.harness import codex
from olympus.harness.codex import CodexDriver, codex_available
from olympus.harness.driver import (
    ActiveTurnHandle,
    DriverRegistry,
    DriverTurnRequest,
    default_driver_factories,
)

_FAKE_CLI = """
import json
import os
import subprocess
import sys
import time
import tomllib
from pathlib import Path

def emit(event):
    print(json.dumps(event), flush=True)

settings = json.load(sys.stdin)
home = Path(os.environ["CODEX_HOME"])
if settings.get("capture"):
    Path(settings["capture"]).write_text(json.dumps({
        "argv": sys.argv[1:],
        "config": tomllib.loads((home / "config.toml").read_text(encoding="utf-8")),
        "home": str(home),
        "unrelated_key": "UNRELATED_API_KEY" in os.environ,
        "prompt_padding": len(settings.get("padding", "")),
    }), encoding="utf-8")
if settings.get("edit"):
    target = Path(settings["edit"])
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("changed", encoding="utf-8")

emit({"type": "turn.started"})
if settings.get("fail"):
    emit({"type": "turn.failed", "error": {"message": "fixture failure"}})
    raise SystemExit(1)
if settings.get("heartbeat"):
    child = subprocess.Popen([sys.executable, "-c", '''
import sys
import time
from pathlib import Path
p = Path(sys.argv[1])
deadline = time.monotonic() + 4
while time.monotonic() < deadline:
    with p.open("a") as stream:
        stream.write(".")
    time.sleep(0.03)
''', settings["heartbeat"]])
    heartbeat = Path(settings["heartbeat"])
    deadline = time.monotonic() + 5
    while not heartbeat.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    emit({"type": "item.started", "item": {
        "id": "command", "type": "command_execution", "status": "in_progress"}})
    child.wait(timeout=10)
    raise SystemExit(2)
if settings.get("tool"):
    item = {"id": "command", "type": "command_execution", "command": "private command"}
    emit({"type": "item.started", "item": item})
    emit({"type": "item.updated", "item": item})
    emit({"type": "item.completed", "item": {**item, "exit_code": 0}})
emit({"type": "item.completed", "item": {
    "id": "reply", "type": "agent_message", "text": "hello " + os.getenv("CODEX_API_KEY", "")}})
usage = {"input_tokens": 31, "cached_input_tokens": 20, "output_tokens": 12,
         "reasoning_output_tokens": 5}
terminal = {"type": "turn.completed", "usage": usage if not settings.get("no_usage") else {}}
emit(terminal)
emit(terminal)
"""


@pytest.fixture
def fake_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> CodexDriver:
    source = tmp_path / "fixture_cli.py"
    source.write_text(_FAKE_CLI, encoding="utf-8")
    command = codex._CodexTurn._command
    monkeypatch.setattr(codex, "_checked_binary", lambda _binary: Path(sys.executable))
    monkeypatch.setattr(
        codex._CodexTurn, "_command", lambda turn: [sys.executable, str(source), *command(turn)[1:]]
    )
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "empty-codex-home"))
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("CODEX_API_KEY", raising=False)
    return CodexDriver()


def _request(tmp_path: Path, settings: dict[str, Any], **overrides: Any) -> DriverTurnRequest:
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    values: dict[str, Any] = {
        "workspace_path": workspace,
        "env_root": workspace,
        "system_prompt": 'Follow the rules, including "quoted text".',
        "user_prompt": json.dumps(settings),
        "actor": "worker",
        "task_id": "task_example",
        "write_scope": ["allowed"],
    }
    return DriverTurnRequest(**(values | overrides))


def _store(tmp_path: Path, **limits: int) -> tuple[RunStore, str]:
    store = RunStore(tmp_path / "test.db")
    run_id = store.create_run(
        title="Codex test", mode=RunMode.SIMULATION, budget_policy=BudgetPolicy(**limits)
    )
    return store, run_id


def test_codex_registry_streams_and_settles_once(
    tmp_path: Path, fake_cli: CodexDriver, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, run_id = _store(tmp_path, max_llm_calls=1)
    registry = DriverRegistry(factories=default_driver_factories(store=store, run_id=run_id))
    driver, model = registry.resolve("codex@gpt-test")
    assert isinstance(driver, CodexDriver)
    assert model == "gpt-test"
    monkeypatch.setenv("CODEX_API_KEY", "fixture-only-key")
    monkeypatch.setenv("UNRELATED_API_KEY", "must-not-inherit")
    capture = tmp_path / "child.json"
    trace = tmp_path / "trace.jsonl"
    events: list[tuple[str, dict[str, Any]]] = []
    request = _request(
        tmp_path,
        {"capture": str(capture), "padding": "a" * 100_000, "tool": True, "edit": "allowed/a"},
        model=model,
        trace_path=trace,
    )
    result = driver.run_turn(request, on_event=lambda kind, data: events.append((kind, data)))
    assert result.completed
    assert result.final_content == "hello [REDACTED]"
    assert result.steps_taken == 1
    assert [kind for kind, _ in events] == [
        "agent.tool_started",
        "agent.tool_finished",
        "text_delta",
        "llm",
        "receipt",
    ]
    ledger = store.get_run(run_id)["budget_ledger"]
    assert (ledger.llm_calls_used, ledger.llm_calls_reserved, ledger.total_tokens) == (1, 0, 43)
    assert (ledger.input_tokens, ledger.cache_read_tokens, ledger.reasoning_tokens) == (11, 20, 5)
    assert result.receipt["llm"]["total_tokens"] == 43
    assert result.receipt["tools"][0]["tool"] == "shell"
    trace_contents = trace.read_text(encoding="utf-8")
    assert "fixture-only-key" not in trace_contents
    assert "private command" not in trace_contents
    child = json.loads(capture.read_text(encoding="utf-8"))
    assert child["argv"][-1] == "-"
    assert "workspace-write" in child["argv"]
    assert child["config"]["model"] == model
    assert '"quoted text"' in child["config"]["developer_instructions"]
    assert "CODEX_*" in child["config"]["shell_environment_policy"]["exclude"]
    assert child["prompt_padding"] == 100_000
    assert not child["unrelated_key"]
    assert not Path(child["home"]).exists()
    assert driver.run_turn(request).stop_reason.startswith("budget_exhausted")


@pytest.mark.parametrize(
    ("path", "strict", "forbidden", "allowed"),
    [
        ("other.txt", True, [], False),
        ("other.txt", False, [], True),
        ("allowed/blocked.txt", False, ["allowed/blocked.txt"], False),
    ],
)
def test_codex_diff_gate(
    tmp_path: Path,
    fake_cli: CodexDriver,
    path: str,
    strict: bool,
    forbidden: list[str],
    allowed: bool,
) -> None:
    request = _request(tmp_path, {"edit": path}, strict_scope=strict, forbidden_globs=forbidden)
    (request.workspace_path / "existing.txt").write_text("pre-existing", encoding="utf-8")
    result = fake_cli.run_turn(request)
    assert result.completed is allowed
    if not allowed:
        assert "Diff Gate rejected" in result.stop_reason
        assert path in result.stop_reason
        assert "existing.txt" not in result.stop_reason


@pytest.mark.parametrize("settings", [{"fail": True}, {"no_usage": True}])
def test_codex_failed_or_unknown_usage(
    tmp_path: Path, fake_cli: CodexDriver, settings: dict[str, bool]
) -> None:
    store, run_id = _store(tmp_path)
    result = CodexDriver(store=store, run_id=run_id).run_turn(_request(tmp_path, settings))
    assert not result.completed
    assert result.stop_reason.startswith("codex_error:")
    ledger = store.get_run(run_id)["budget_ledger"]
    assert (ledger.llm_calls_reserved, ledger.unknown_outcome_calls) == (0, 1)


def test_codex_read_only_and_budget_crossing(tmp_path: Path, fake_cli: CodexDriver) -> None:
    capture = tmp_path / "child.json"
    request = _request(tmp_path, {"capture": str(capture)}, disable_tools=True)
    store, run_id = _store(tmp_path, max_total_tokens=42)
    result = CodexDriver(store=store, run_id=run_id).run_turn(request)
    child = json.loads(capture.read_text(encoding="utf-8"))
    assert "read-only" in child["argv"]
    assert child["config"]["features"]["shell_tool"] is False
    assert result.stop_reason.startswith("budget_exhausted")
    assert store.get_run(run_id)["budget_ledger"].total_tokens == 43


def test_codex_cancel_reclaims_child(tmp_path: Path, fake_cli: CodexDriver) -> None:
    heartbeat = tmp_path / "heartbeat"
    active: list[ActiveTurnHandle] = []
    ready = threading.Event()

    def on_event(kind: str, _payload: dict[str, Any]) -> None:
        if kind == "agent.tool_started":
            ready.set()

    def cancel() -> None:
        if ready.wait(5):
            active[0].cancel(reason="test")

    canceller = threading.Thread(target=cancel)
    canceller.start()
    result = fake_cli.run_turn(
        _request(tmp_path, {"heartbeat": str(heartbeat)}),
        on_event=on_event,
        on_handle=active.append,
    )
    canceller.join(timeout=6)
    assert ready.is_set()
    assert not active[0].supports_steer
    assert result.stop_reason == "cancelled"
    time.sleep(0.1)
    size = heartbeat.stat().st_size
    time.sleep(0.15)
    assert heartbeat.stat().st_size == size


def test_codex_probe_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    binary = tmp_path / "codex.exe"
    binary.write_bytes(b"fixture")
    monkeypatch.setenv("OLYMPUS_CODEX_BIN", str(binary))
    monkeypatch.setattr(codex.shutil, "which", lambda name: name if Path(name).is_file() else None)
    commands: list[list[str]] = []

    def run(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        commands.append(command)
        output = (
            b"codex-cli 1.0.0" if command[-1] == "--version" else (b"--sandbox --ephemeral --json")
        )
        return subprocess.CompletedProcess(command, 0, stdout=output)

    monkeypatch.setattr(codex.subprocess, "run", run)
    assert codex_available()
    assert codex_available()
    assert len(commands) == 2
    binary.write_bytes(b"replacement")
    assert codex_available()
    assert len(commands) == 4
    assert not codex_available(binary=str(tmp_path / "missing"))
