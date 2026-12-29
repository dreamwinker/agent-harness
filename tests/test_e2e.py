"""test_e2e.py — 端到端：真实数据库 + 真实 CLI 入口。

M1 的验收条款在这里逐条落地：≥5 条事件、五段齐全、终态 succeeded、
inspect 能读出可读时间线、事件能重放出同一终态。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from harness import __version__
from harness.artifacts import llm_idem_key
from harness.cli import app
from harness.execution.identity import CallIdentity
from harness.fsm import EventKind, Phase, StepEvent, StepState, TaskStatus, apply
from harness.llm.mock import MockProvider
from harness.runtime import Runtime, TaskSpec
from harness.store import Store

pytestmark = [pytest.mark.db, pytest.mark.e2e]

TASK_FILE = Path(__file__).resolve().parents[1] / "evals" / "tasks" / "task-001.yaml"
runner = CliRunner()

REQUIRED_KINDS = {
    EventKind.LLM_REQUEST,
    EventKind.LLM_RESPONSE,
    EventKind.TOOL_CALL,
    EventKind.TOOL_RESULT,
    EventKind.NOTE,
}


def test_版本命令() -> None:
    result = runner.invoke(app, ["version"])
    assert result.exit_code == 0
    assert result.stdout.strip() == __version__


def test_帮助列出三个子命令() -> None:
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    for command in ("init", "run", "inspect"):
        assert command in result.stdout


async def test_端到端成功(store: Store) -> None:
    spec = TaskSpec.from_yaml(TASK_FILE)
    result = await Runtime(store, MockProvider(), spec, model="mock-model").run()

    assert result.status is TaskStatus.SUCCEEDED
    assert result.events >= 5
    assert result.tool_calls == 3

    events = await store.list_events(result.task_id)
    assert [event.seq for event in events] == list(range(1, len(events) + 1))
    assert len(events) == result.events

    kinds = {event.kind for event in events}
    assert kinds >= REQUIRED_KINDS
    phases = {event.payload["phase"] for event in events if event.kind is EventKind.PHASE_ENTER}
    assert phases == {phase.value for phase in Phase}

    task = await store.get_task(result.task_id)
    assert task is not None
    assert task.status is TaskStatus.SUCCEEDED


async def test_事件能重放出终态(store: Store) -> None:
    spec = TaskSpec.from_yaml(TASK_FILE)
    result = await Runtime(store, MockProvider(), spec, model="mock-model").run()
    events = await store.list_events(result.task_id)

    state = StepState(budget_tokens=spec.budget_tokens)
    for event in events:
        state = apply(state, StepEvent(event.kind, event.payload))

    assert state.status is TaskStatus.SUCCEEDED
    assert state.step_no == result.step_no
    assert state.tool_calls == result.tool_calls
    assert state.tokens_used == result.tokens_used


async def test_artifact能按事件里的引用取回并校验幂等键(store: Store) -> None:
    spec = TaskSpec.from_yaml(TASK_FILE)
    result = await Runtime(store, MockProvider(), spec, model="mock-model").run()
    events = await store.list_events(result.task_id)

    llm_requests = [e for e in events if e.kind is EventKind.LLM_REQUEST]
    assert llm_requests
    for event in llm_requests:
        payload = await store.get_artifact(event.payload["messages_ref"])
        assert payload is not None
        assert (
            llm_idem_key(payload["model"], payload["params"], payload["messages"]) == event.idem_key
        )

    tool_calls = [e for e in events if e.kind is EventKind.TOOL_CALL]
    for event in tool_calls:
        result_event = next(
            e
            for e in events
            if e.kind is EventKind.TOOL_RESULT
            and e.seq > event.seq
            and e.idem_key == event.idem_key
        )
        payload = await store.get_artifact(result_event.payload["result_ref"])
        assert payload is not None
        assert payload == {"result": result_event.payload["result"]}
        identity = CallIdentity.from_payload(event.payload)
        identity.verify(
            event.task_id,
            event.payload["response_seq"],
            event.payload["tool"],
            event.payload["args"],
        )
        assert identity.effect_key == event.idem_key
        assert identity == CallIdentity.from_payload(result_event.payload)


async def test_OBSERVE出口有快照(store: Store) -> None:
    spec = TaskSpec.from_yaml(TASK_FILE)
    result = await Runtime(store, MockProvider(), spec, model="mock-model").run()
    snapshot = await store.latest_snapshot(result.task_id)
    assert snapshot is not None
    # 最后一步是"给出最终答复"，它停在 PLAN/VERIFY，因此最新快照仍是 PLAN 出口
    assert snapshot[1]["anchor"] == "plan_exit"


def test_cli_run与inspect(test_dsn: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", test_dsn)

    run = runner.invoke(app, ["run", str(TASK_FILE), "--provider", "mock"])
    assert run.exit_code == 0, run.output
    task_id = ""
    for line in run.stdout.splitlines():
        if line.startswith("task_id:"):
            task_id = line.split(":", 1)[1].strip()
    assert task_id

    inspect = runner.invoke(app, ["inspect", task_id])
    assert inspect.exit_code == 0, inspect.output
    for token in ("phase_enter", "tool_call", "succeeded"):
        assert token in inspect.stdout

    as_json = runner.invoke(app, ["inspect", task_id, "--json"])
    assert as_json.exit_code == 0
    data = json.loads(as_json.stdout)
    assert data["task"]["status"] == "succeeded"
    seqs = [event["seq"] for event in data["events"]]
    assert seqs == list(range(1, len(seqs) + 1))


def test_inspect_未知任务给出非零退出码(test_dsn: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", test_dsn)
    result = runner.invoke(app, ["inspect", "00000000-0000-0000-0000-000000000000"])
    assert result.exit_code == 1
    assert "没有这个任务" in result.output


def test_init_幂等(test_dsn: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", test_dsn)
    first = runner.invoke(app, ["init"])
    assert first.exit_code == 0
    second = runner.invoke(app, ["init"])
    assert second.exit_code == 0
    assert "already up to date" in second.stdout
