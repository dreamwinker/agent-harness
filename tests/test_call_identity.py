from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from harness.artifacts import ReplayDivergence, tool_call_id, tool_idem_key
from harness.fsm import EventKind, Phase, TaskStatus
from harness.llm.mock import MockProvider
from harness.llm.provider import LlmRequest, LlmResponse
from harness.replay import replay
from harness.runtime import ResumeError, Runtime
from harness.tools.registry import Tool
from test_runtime import FakeStore, ScriptedProvider, spec


class CountingProvider(MockProvider):
    calls = 0

    async def complete(self, request: LlmRequest) -> LlmResponse:
        self.calls += 1
        return await super().complete(request)


async def test_read_change_read_keeps_both_observations_on_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HARNESS_WORKSPACE", str(tmp_path))
    target = tmp_path / "version.txt"
    target.write_text("A", encoding="utf-8")
    args = {"path": "version.txt"}
    provider = CountingProvider(
        script=(
            ("read_file", args),
            ("write_file", {**args, "content": "B"}),
            ("read_file", args),
        )
    )
    store = FakeStore()
    task = spec(tools=("read_file", "write_file"))

    first = await Runtime(store, provider, task, model="mock").run()
    assert first.status is TaskStatus.WAITING_APPROVAL
    assert target.read_text(encoding="utf-8") == "A"
    approval = await store.pending_approval(first.task_id)
    assert approval is not None
    await store.decide_approval(approval.id, True, "tester")
    result = await Runtime(store, provider, task, model="mock").resume(first.task_id)
    assert result.status is TaskStatus.SUCCEEDED
    assert target.read_text(encoding="utf-8") == "B"
    assert provider.calls == 4

    reads = [
        e
        for e in store.events
        if e.kind is EventKind.TOOL_CALL and e.payload["tool"] == "read_file"
    ]
    assert len(reads) == 2
    assert reads[0].payload["fingerprint"] == reads[1].payload["fingerprint"]
    assert reads[0].payload["call_id"] != reads[1].payload["call_id"]
    assert [event.idem_key for event in reads] == [event.payload["call_id"] for event in reads]
    assert all(event.payload["operation_id"] is None for event in reads)

    target.unlink()
    before = len(store.events), len(store.artifacts), len(store.effects)
    report = await replay(store, first.task_id, goal=task.goal, budget_tokens=task.budget_tokens)
    assert report.protocol_version == 2
    history = {
        message["tool_call_id"]: json.loads(message["content"])
        for message in report.history
        if message["role"] == "tool"
    }
    assert [history[event.payload["call_id"]]["content"] for event in reads] == ["A", "B"]
    assert provider.calls == 4
    assert (len(store.events), len(store.artifacts), len(store.effects)) == before
    assert not target.exists()


def business_tool(calls: list[tuple[str, str]], *, risk: Any = "low") -> Tool:
    def apply_write(args: Mapping[str, Any], operation_id: str) -> dict[str, Any]:
        calls.append((operation_id, str(args["content"])))
        return {"receipt": operation_id, "content": args["content"]}

    def legacy_handler(_: Mapping[str, Any]) -> Any:
        raise AssertionError("v2 必须调用接收业务键的 handler")

    return Tool(
        name="update_order",
        description="保存订单内容",
        params_schema={
            "type": "object",
            "properties": {"order_key": {"type": "string"}, "content": {"type": "string"}},
            "required": ["order_key", "content"],
            "additionalProperties": False,
        },
        risk=risk,
        handler=legacy_handler,
        side_effect="write",
        implementation_version="1",
        resource_scope="test-order-ledger",
        operation_key=lambda args: args["order_key"],
        operation_handler=apply_write,
    )


@pytest.mark.parametrize("changed", [False, True])
async def test_business_key_reuses_same_write_and_rejects_conflicting_content(
    changed: bool,
) -> None:
    calls: list[tuple[str, str]] = []
    tool = business_tool(calls)
    first = {"order_key": "order-7:update-1", "content": "A"}
    second = {**first, "content": "B" if changed else "A"}
    provider = CountingProvider(script=((tool.name, first), (tool.name, second)))
    task = spec(tools=(tool.name,))
    store = FakeStore()
    result = await Runtime(store, provider, task, model="mock", registry={tool.name: tool}).run()
    assert calls == [(first["order_key"], "A")]
    assert len(store.effects) == 1
    if changed:
        assert result.status is TaskStatus.FAILED
        assert provider.calls == 2
        error = next(event for event in store.events if event.kind is EventKind.ERROR)
        assert "同一业务键" in error.payload["message"]
        assert len([event for event in store.events if event.kind is EventKind.TOOL_CALL]) == 1
    else:
        assert result.status is TaskStatus.SUCCEEDED
        assert provider.calls == 3
        results = [event for event in store.events if event.kind is EventKind.TOOL_RESULT]
        assert len(results) == 2
        a, b = results
        assert a.payload["call_id"] != b.payload["call_id"]
        assert a.payload["operation_id"] == b.payload["operation_id"] == first["order_key"]
        assert a.payload["result_ref"] == b.payload["result_ref"]
        assert b.payload["reused"] is True
        assert a.idem_key == b.idem_key
    await replay(store, result.task_id, goal=task.goal, budget_tokens=task.budget_tokens)


@pytest.mark.parametrize(
    "field, value",
    [
        ("implementation_version", "2"),
        ("params_schema", {"type": "object", "maxProperties": 0}),
        ("resource_scope", "other-ledger"),
        ("risk", "low"),
        ("description", "新工具描述"),
    ],
)
async def test_approval_detects_tool_contract_drift(field: str, value: Any) -> None:
    calls: list[tuple[str, str]] = []
    tool = business_tool(calls, risk="medium")
    args = {"order_key": "order-7:update-1", "content": "A"}
    provider = CountingProvider(script=((tool.name, args),))
    store = FakeStore()
    task = spec(tools=(tool.name,))
    first = await Runtime(store, provider, task, model="mock", registry={tool.name: tool}).run()
    assert first.status is TaskStatus.WAITING_APPROVAL
    row = await store.pending_approval(first.task_id)
    assert row is not None
    await store.decide_approval(row.id, True, "tester")
    changed = replace(tool, **{field: value})

    with pytest.raises(ResumeError, match="请重新审核"):
        await Runtime(store, provider, task, model="mock", registry={tool.name: changed}).resume(
            first.task_id
        )
    assert provider.calls == 1
    assert calls == []
    assert store.tasks[first.task_id].status is TaskStatus.WAITING_APPROVAL
    assert store.approvals[row.id].status == "approved"
    assert not any(
        event.kind in (EventKind.APPROVAL_DECISION, EventKind.TOOL_CALL) for event in store.events
    )


@pytest.mark.parametrize(
    "cut", [EventKind.APPROVAL_DECISION, EventKind.PHASE_ENTER, EventKind.TOOL_RESULT]
)
async def test_persisted_approval_survives_interruption_before_or_after_call(
    cut: EventKind,
) -> None:
    calls: list[tuple[str, str]] = []
    tool = business_tool(calls, risk="medium")
    args = {"order_key": "order-7:update-1", "content": "A"}
    provider = CountingProvider(script=((tool.name, args),))
    store = FakeStore()
    task = spec(tools=(tool.name,))

    class InterruptedRuntime(Runtime):
        async def _emit(self, kind: EventKind, payload: dict[str, Any], **kwargs: Any) -> int:
            seq = await super()._emit(kind, payload, **kwargs)
            if kind is cut and (
                kind is not EventKind.PHASE_ENTER or payload.get("phase") == Phase.ACT
            ):
                raise asyncio.CancelledError
            return seq

    first = await Runtime(store, provider, task, model="mock", registry={tool.name: tool}).run()
    approval = await store.pending_approval(first.task_id)
    assert approval is not None
    await store.decide_approval(approval.id, True, "tester")
    with pytest.raises(asyncio.CancelledError):
        await InterruptedRuntime(
            store, provider, task, model="mock", registry={tool.name: tool}
        ).resume(first.task_id)
    result = await Runtime(store, provider, task, model="mock", registry={tool.name: tool}).resume(
        first.task_id
    )
    assert result.status is TaskStatus.SUCCEEDED
    assert calls == [(args["order_key"], "A")]
    assert provider.calls == 2
    for kind in (
        EventKind.APPROVAL_REQUEST,
        EventKind.APPROVAL_DECISION,
        EventKind.TOOL_CALL,
        EventKind.TOOL_RESULT,
    ):
        matches = [event for event in store.events if event.kind is kind]
        assert len(matches) == 1
        assert matches[0].payload["call_id"] == store.events[approval.seq - 1].payload["call_id"]
    await replay(store, result.task_id, goal=task.goal, budget_tokens=task.budget_tokens)


async def test_v2_invalid_args_stop_before_approval_or_intent() -> None:
    tool = business_tool([], risk="medium")
    provider = ScriptedProvider(
        [LlmResponse(stop_reason="tool_call", tool_name=tool.name, tool_args={"content": "A"})]
    )
    store = FakeStore()
    result = await Runtime(
        store, provider, spec(tools=(tool.name,)), model="mock", registry={tool.name: tool}
    ).run()
    assert result.status is TaskStatus.FAILED
    assert store.events[-1].kind is EventKind.ERROR
    assert "required" in store.events[-1].payload["message"]
    assert store.approvals == store.effects == {}
    assert not any(event.kind is EventKind.TOOL_CALL for event in store.events)


async def test_v1_without_version_keeps_old_effect_and_history_keys() -> None:
    provider = CountingProvider(script=(("echo", {"text": "a"}), ("echo", {"text": "a"})))
    store = FakeStore()
    task = spec(tools=("echo",))
    runtime = Runtime(store, provider, task, model="mock")
    runtime._protocol_version = 1
    result = await runtime.run()
    row = store.tasks[result.task_id]
    legacy_spec = {
        key: value for key, value in (row.spec or {}).items() if key != "protocol_version"
    }
    store.tasks[result.task_id] = replace(row, spec=legacy_spec)

    report = await replay(store, result.task_id, goal=task.goal, budget_tokens=task.budget_tokens)
    assert report.protocol_version == 1
    key = tool_idem_key("echo", {"text": "a"})
    calls = [event for event in report.events if event.kind is EventKind.TOOL_CALL]
    assert [event.idem_key for event in calls] == [key, key]
    assert [m["tool_call_id"] for m in report.history if m["role"] == "tool"] == [
        tool_call_id(key)
    ] * 2
    assert len(store.effects) == 1


async def test_v2_replay_rejects_a_result_paired_with_wrong_call() -> None:
    provider = CountingProvider(script=(("echo", {"text": "a"}),))
    store = FakeStore()
    task = spec(tools=("echo",))
    result = await Runtime(store, provider, task, model="mock").run()
    index = next(i for i, event in enumerate(store.events) if event.kind is EventKind.TOOL_RESULT)
    event = store.events[index]
    store.events[index] = replace(event, payload={**event.payload, "call_id": "other"})
    with pytest.raises(ReplayDivergence, match="工具结果与原调用不一致"):
        await replay(store, result.task_id, goal=task.goal, budget_tokens=task.budget_tokens)
