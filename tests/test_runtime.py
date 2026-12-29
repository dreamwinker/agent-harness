"""test_runtime.py — 五段循环与事件流的离线测试。

用一个内存假 Store 跑 runtime：不依赖 PostgreSQL，因此 CI 上永远会跑。
它断言的不是"代码没崩"，而是三条硬性质：
  1. 事件 seq 严格连续，且能从初始状态重放（事件是唯一真相）
  2. 同样的输入跑两次，事件序列（含 idem_key）逐条相同（可复现）
  3. 失败路径都落成 error 事件，任务落到 failed，而不是裸异常
"""

from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest

from harness.artifacts import content_hash
from harness.fsm import (
    TERMINAL_STATUSES,
    EventKind,
    IllegalTransition,
    Phase,
    StepEvent,
    StepState,
    TaskStatus,
    apply,
)
from harness.llm.mock import MockProvider
from harness.llm.provider import LlmResponse
from harness.runtime import Runtime, TaskSpec
from harness.store import (
    ApprovalNotFound,
    ApprovalNotPending,
    ApprovalRow,
    EffectRow,
    EventRow,
    TaskRow,
)
from harness.tools.registry import REGISTRY, Tool, register

GOAL = "把 mock 任务跑通"


class FakeStore:
    """内存版 Store：只实现 runtime 用到的方法，行为与真实实现同构（seq 从 1 连续）。"""

    def __init__(self) -> None:
        self.tasks: dict[str, TaskRow] = {}
        self.events: list[EventRow] = []
        self.snapshots: list[tuple[str, int, dict[str, Any]]] = []
        self.artifacts: dict[str, tuple[str, Any]] = {}
        self.effects: dict[tuple[str, str], dict[str, Any]] = {}
        self.approvals: dict[str, ApprovalRow] = {}

    async def create_task(
        self,
        goal: str,
        budget_tokens: int | None = None,
        spec: dict[str, Any] | None = None,
    ) -> TaskRow:
        now = datetime.now(UTC)
        task_id = f"task-{len(self.tasks) + 1}"
        row = TaskRow(
            id=task_id,
            goal=goal,
            status=TaskStatus.CREATED,
            budget_tokens=budget_tokens,
            created_at=now,
            updated_at=now,
            spec=spec or {},
        )
        self.tasks[task_id] = row
        return row

    async def set_status(self, task_id: str, status: TaskStatus) -> None:
        self.tasks[task_id] = replace(self.tasks[task_id], status=status)

    def task_guard(self, task_id: str) -> Any:
        from contextlib import nullcontext

        return nullcontext()

    async def append_event(
        self,
        task_id: str,
        kind: EventKind,
        payload: dict[str, Any],
        idem_key: str | None = None,
        *,
        task_status: TaskStatus | None = None,
        approval: Any | None = None,
        expected_seq: int | None = None,
    ) -> int:
        seq = 1 + sum(event.task_id == task_id for event in self.events)
        assert expected_seq is None or expected_seq == seq - 1
        self.events.append(
            EventRow(
                task_id=task_id,
                seq=seq,
                kind=kind,
                payload=payload,
                idem_key=idem_key,
                created_at=datetime.now(UTC),
            )
        )
        if task_status is not None:
            await self.set_status(task_id, task_status)
        if approval is not None:
            await self.request_approval(
                task_id,
                seq,
                approval.tool,
                approval.args,
                approval.risk,
                approval.expires_at,
                approval_id=approval.approval_id,
            )
        return seq

    async def list_events(self, task_id: str, since_seq: int = 0) -> list[EventRow]:
        return [e for e in self.events if e.task_id == task_id and e.seq > since_seq]

    async def last_seq(self, task_id: str) -> int:
        return max((e.seq for e in self.events if e.task_id == task_id), default=0)

    async def save_snapshot(self, task_id: str, seq: int, state: dict[str, Any]) -> None:
        self.snapshots.append((task_id, seq, state))

    async def latest_snapshot(self, task_id: str) -> tuple[int, dict[str, Any]] | None:
        rows = [s for s in self.snapshots if s[0] == task_id]
        return None if not rows else (rows[-1][1], rows[-1][2])

    async def put_artifact(self, kind: str, payload: Any) -> str:
        digest = content_hash(payload)
        self.artifacts.setdefault(digest, (kind, payload))
        return digest

    async def get_artifact(self, digest: str) -> Any | None:
        return self.artifacts[digest][1] if digest in self.artifacts else None

    async def get_task(self, task_id: str) -> TaskRow | None:
        return self.tasks.get(task_id)

    async def begin_effect(self, task_id: str, idem_key: str) -> bool:
        if (task_id, idem_key) in self.effects:
            return False
        self.effects[(task_id, idem_key)] = {
            "intent_at": datetime.now(UTC),
            "applied_at": None,
            "result": None,
        }
        return True

    async def finish_effect(
        self, task_id: str, idem_key: str, result: Any, *, expected_version: int | None = None
    ) -> None:
        row = self.effects[(task_id, idem_key)]
        assert expected_version is None or expected_version == row.get("version", 1)
        if row["applied_at"] is None:
            row["applied_at"] = datetime.now(UTC)
            row["result"] = result

    async def claim_effect_retry(
        self, task_id: str, idem_key: str, *, expected_version: int, requires_authorization: bool
    ) -> int:
        row = self.effects[(task_id, idem_key)]
        assert expected_version == row.get("version", 1)
        assert not requires_authorization or row.get("retry_authorized")
        row["retry_authorized"] = False
        row["version"] = expected_version + 1
        return expected_version + 1

    async def get_effect(self, task_id: str, idem_key: str) -> Any | None:
        row = self.effects.get((task_id, idem_key))
        if row is None:
            return None
        return EffectRow(
            task_id=task_id,
            idem_key=idem_key,
            intent_at=row["intent_at"],
            applied_at=row["applied_at"],
            result=row["result"],
            version=row.get("version", 1),
        )

    async def list_effects(self, task_id: str) -> list[Any]:
        return [await self.get_effect(task_id, key[1]) for key in self.effects if key[0] == task_id]

    async def pending_effects(self, task_id: str) -> list[Any]:
        return [
            row
            for row in await self.list_effects(task_id)
            if row is not None and row.applied_at is None
        ]

    async def request_approval(
        self,
        task_id: str,
        seq: int,
        tool: str,
        args: dict[str, Any],
        risk: str,
        expires_at: datetime,
        *,
        approval_id: str | None = None,
    ) -> ApprovalRow:
        row = ApprovalRow(
            id=approval_id or f"approval-{len(self.approvals) + 1}",
            task_id=task_id,
            seq=seq,
            tool=tool,
            args=dict(args),
            risk=risk,
            status="pending",
            decided_by=None,
            decided_at=None,
            expires_at=expires_at,
        )
        self.approvals[row.id] = row
        return row

    async def get_approval(self, approval_id: str) -> ApprovalRow | None:
        return self.approvals.get(approval_id)

    async def pending_approval(self, task_id: str) -> ApprovalRow | None:
        rows = [
            row
            for row in self.approvals.values()
            if row.task_id == task_id and row.status == "pending"
        ]
        return max(rows, key=lambda row: row.seq) if rows else None

    async def decide_approval(
        self, approval_id: str, approved: bool, decided_by: str
    ) -> ApprovalRow:
        row = self.approvals.get(approval_id)
        if row is None:
            raise ApprovalNotFound(f"没有审批行 {approval_id}")
        if row.status != "pending":
            raise ApprovalNotPending(f"审批 {approval_id} 已是 {row.status}，不能重复决定")
        updated = replace(
            row,
            status="approved" if approved else "rejected",
            decided_by=decided_by,
            decided_at=datetime.now(UTC),
        )
        self.approvals[approval_id] = updated
        return updated

    async def list_approvals(self, task_id: str) -> list[ApprovalRow]:
        return sorted(
            (row for row in self.approvals.values() if row.task_id == task_id),
            key=lambda row: row.seq,
        )

    async def list_pending_approvals(self) -> list[ApprovalRow]:
        return [row for row in self.approvals.values() if row.status == "pending"]


class ScriptedProvider:
    """按顺序返回预设响应，用来构造失败路径。"""

    name = "scripted"

    def __init__(self, responses: list[LlmResponse]) -> None:
        self._responses = responses
        self.calls = 0

    async def complete(self, request: Any) -> LlmResponse:
        index = min(self.calls, len(self._responses) - 1)
        self.calls += 1
        return self._responses[index]


def spec(**kwargs: Any) -> TaskSpec:
    base: dict[str, Any] = {"id": "task-001", "goal": GOAL, "budget_tokens": 20000, "max_steps": 20}
    base.update(kwargs)
    return TaskSpec(**base)


async def run_mock(task_spec: TaskSpec | None = None) -> tuple[FakeStore, Any]:
    store = FakeStore()
    runtime = Runtime(store, MockProvider(), task_spec or spec(), model="mock-model")
    return store, await runtime.run()


def replay(events: list[EventRow], budget: int | None) -> StepState:
    state = StepState(budget_tokens=budget)
    for event in events:
        state = apply(state, StepEvent(event.kind, event.payload))
    return state


# --------------------------------------------------------------------- 成功路径
async def test_成功路径终态succeeded() -> None:
    _store, result = await run_mock()
    assert result.status is TaskStatus.SUCCEEDED
    assert result.step_no == 4  # 3 个工具步 + 1 个收尾步
    assert result.tool_calls == 3
    assert result.tokens_used > 0
    assert result.answer


async def test_事件seq从1严格连续() -> None:
    store, result = await run_mock()
    assert [e.seq for e in store.events] == list(range(1, result.events + 1))


async def test_事件能重放出终态() -> None:
    """事件是唯一真相：把事件逐条喂给 fsm，必须得到与运行时一致的终态与计数。"""
    store, result = await run_mock()
    state = replay(store.events, result_state_budget(store, result.tokens_used))
    assert state.status is TaskStatus.SUCCEEDED
    assert state.step_no == result.step_no
    assert state.tool_calls == result.tool_calls
    assert state.tokens_used == result.tokens_used


def result_state_budget(store: FakeStore, tokens_used: int) -> int:
    return tokens_used + 1000  # 重放时预算只需不触发超限


async def test_五段齐全且顺序正确() -> None:
    store, _ = await run_mock()
    phases = [e.payload["phase"] for e in store.events if e.kind is EventKind.PHASE_ENTER]
    assert set(phases) == {p.value for p in Phase}
    # 第一步的相位顺序必须是 plan→approve→act→observe→verify
    assert phases[:5] == ["plan", "approve", "act", "observe", "verify"]


async def test_每个工具调用都有结果() -> None:
    store, _ = await run_mock()
    calls = [e for e in store.events if e.kind is EventKind.TOOL_CALL]
    results = [e for e in store.events if e.kind is EventKind.TOOL_RESULT]
    assert len(calls) == len(results) == 3
    for call, result in zip(calls, results, strict=True):
        assert call.payload["tool"] == result.payload["tool"]
        assert call.idem_key == result.idem_key


async def test_llm事件不内联消息() -> None:
    store, _ = await run_mock()
    requests = [e for e in store.events if e.kind is EventKind.LLM_REQUEST]
    responses = [e for e in store.events if e.kind is EventKind.LLM_RESPONSE]
    assert len(requests) == len(responses) == 4
    for event in requests:
        assert "messages" not in event.payload
        assert event.payload["messages_ref"] in store.artifacts
    for event in responses:
        assert "messages" not in event.payload
        assert event.payload["response_ref"] in store.artifacts


async def test_同一对llm请求响应共享idem_key() -> None:
    store, _ = await run_mock()
    requests = [e for e in store.events if e.kind is EventKind.LLM_REQUEST]
    responses = [e for e in store.events if e.kind is EventKind.LLM_RESPONSE]
    for request, response in zip(requests, responses, strict=True):
        assert request.idem_key is not None
        assert request.idem_key == response.idem_key


async def test_两次运行产生相同的步骤但不同的调用身份() -> None:
    """同一脚本有一致的事件结构，独立任务的调用身份各自稳定。"""
    store_a, _ = await run_mock()
    store_b = FakeStore()
    await store_b.create_task("预留另一个任务 ID")
    await Runtime(store_b, MockProvider(), spec(), model="mock-model").run()
    keys_a = [(e.kind, e.payload.get("phase"), e.payload.get("tool")) for e in store_a.events]
    keys_b = [(e.kind, e.payload.get("phase"), e.payload.get("tool")) for e in store_b.events]
    assert keys_a == keys_b
    calls_a = {e.payload["call_id"] for e in store_a.events if e.kind is EventKind.TOOL_CALL}
    calls_b = {e.payload["call_id"] for e in store_b.events if e.kind is EventKind.TOOL_CALL}
    assert len(calls_a) == len(calls_b) == 3
    assert calls_a.isdisjoint(calls_b)


async def test_快照锚点() -> None:
    """PLAN 出口每步一张（4 次 LLM 调用），OBSERVE 出口每个工具一张（3 次）。"""
    store, _ = await run_mock()
    anchors: list[str] = [snapshot[2]["anchor"] for snapshot in store.snapshots]
    assert Counter(anchors) == Counter({"plan_exit": 4, "observe_exit": 3})
    assert anchors[0] == "plan_exit"
    assert anchors[-1] == "plan_exit"


async def test_快照存的是可还原的状态() -> None:
    store, _ = await run_mock()
    observe = next(s for s in store.snapshots if s[2]["anchor"] == "observe_exit")
    restored = StepState.from_dict(observe[2]["state"])
    assert restored.phase is Phase.OBSERVE
    assert restored.tool_calls == 1
    assert restored.status is TaskStatus.RUNNING


async def test_inspect用的payload足够人读() -> None:
    store, _ = await run_mock()
    tool_results = [e for e in store.events if e.kind is EventKind.TOOL_RESULT]
    assert tool_results[1].payload["result"] == {"sum": 5}
    final_note = store.events[-1]
    assert final_note.kind is EventKind.NOTE
    assert final_note.payload["decision"] == "done"


# --------------------------------------------------------------------- 失败路径
async def test_预算超限直接failed且不再发事件() -> None:
    store, result = await run_mock(spec(budget_tokens=1))
    assert result.status is TaskStatus.FAILED
    assert [e.kind for e in store.events] == [
        EventKind.PHASE_ENTER,
        EventKind.LLM_REQUEST,
        EventKind.LLM_RESPONSE,
    ]


async def test_步数用尽给give_up() -> None:
    store, result = await run_mock(spec(max_steps=1))
    assert result.status is TaskStatus.FAILED
    decisions = [e.payload["decision"] for e in store.events if e.kind is EventKind.NOTE]
    assert decisions == ["give_up"]
    assert "max_steps" in store.events[-1].payload["reason"]


async def test_未授权工具落error事件() -> None:
    store, result = await run_mock(spec(tools=("echo",)))
    assert result.status is TaskStatus.FAILED
    errors = [e for e in store.events if e.kind is EventKind.ERROR]
    assert len(errors) == 1
    assert errors[0].payload["type"] == "UnknownTool"
    assert "add" in errors[0].payload["message"]


async def test_中风险工具停在waiting_approval且不执行() -> None:
    """审批闸门只负责挂起：写审批行、发请求事件，然后立刻把控制权交还调用方。"""
    register(
        Tool(
            name="danger",
            description="测试用中风险工具",
            params_schema={"type": "object", "properties": {}},
            risk="medium",
            handler=lambda args: {"done": True},
        )
    )
    try:
        provider = ScriptedProvider(
            [LlmResponse(stop_reason="tool_call", tool_name="danger", tool_args={})]
        )
        store = FakeStore()
        runtime = Runtime(store, provider, spec(tools=("danger",)), model="m")
        result = await runtime.run()
    finally:
        REGISTRY.pop("danger")
    assert result.status is TaskStatus.WAITING_APPROVAL
    assert store.tasks[result.task_id].status is TaskStatus.WAITING_APPROVAL
    # 关键：挂起发生在进入 ACT 之前，不能出现“先执行再报错”
    assert not [e for e in store.events if e.kind is EventKind.TOOL_CALL]
    request = store.events[-1]
    assert request.kind is EventKind.APPROVAL_REQUEST
    assert request.payload["tool"] == "danger"
    assert request.payload["risk"] == "medium"
    assert [row.status for row in store.approvals.values()] == ["pending"]
    approval = next(iter(store.approvals.values()))
    assert approval.seq == request.seq
    assert approval.id == request.payload["approval_id"]


async def test_未知stop_reason落error() -> None:
    provider = ScriptedProvider([LlmResponse(stop_reason="thinking")])
    store = FakeStore()
    result = await Runtime(store, provider, spec(), model="m").run()
    assert result.status is TaskStatus.FAILED
    assert (
        next(e for e in store.events if e.kind is EventKind.ERROR).payload["type"]
        == "ProviderError"
    )


async def test_v1_工具抛异常落error() -> None:
    provider = ScriptedProvider(
        [LlmResponse(stop_reason="tool_call", tool_name="add", tool_args={"a": "x", "b": 1})]
    )
    store = FakeStore()
    runtime = Runtime(store, provider, spec(), model="m")
    runtime._protocol_version = 1
    result = await runtime.run()
    assert result.status is TaskStatus.FAILED
    error = next(e for e in store.events if e.kind is EventKind.ERROR)
    # 统一的 ToolFailed：调用方只需要认一种"工具坏了"，具体原因写在 message 里
    assert error.payload["type"] == "ToolFailed"
    assert "ValueError" in error.payload["message"]
    assert "add" in error.payload["message"]
    # 失败发生在 ACT 里：tool_call 已记录，但没有 tool_result
    assert [e.kind for e in store.events][-3:] == [
        EventKind.PHASE_ENTER,
        EventKind.TOOL_CALL,
        EventKind.ERROR,
    ]


async def test_失败时任务行也变成failed() -> None:
    store, result = await run_mock(spec(budget_tokens=1))
    assert store.tasks[result.task_id].status is TaskStatus.FAILED
    assert store.tasks[result.task_id].status in TERMINAL_STATUSES


def test_缺少必填字段的yaml被拒(tmp_path: Any) -> None:
    path = tmp_path / "bad.yaml"
    path.write_text("goal: 只有目标\n", encoding="utf-8")
    with pytest.raises(ValueError, match="id"):
        TaskSpec.from_yaml(path)


async def test_tool_call缺tool_name算provider违约() -> None:
    """stop_reason=tool_call 却没有工具名：这是 provider 违约，必须当场失败。"""
    provider = ScriptedProvider([LlmResponse(stop_reason="tool_call", tool_name=None)])
    store = FakeStore()
    result = await Runtime(store, provider, spec(), model="m").run()
    assert result.status is TaskStatus.FAILED
    error = next(e for e in store.events if e.kind is EventKind.ERROR)
    assert error.payload["type"] == "ProviderError"
    assert "tool_name" in error.payload["message"]


async def test_非法事件在持久化前被状态机拒绝() -> None:
    store = FakeStore()
    task = await store.create_task(GOAL)
    runtime = Runtime(store, ScriptedProvider([]), spec(), model="m")
    runtime._task_id = task.id

    with pytest.raises(IllegalTransition):
        await runtime._emit(EventKind.TOOL_RESULT, {"result": "should not persist"})

    assert store.events == []
    assert store.tasks[task.id].status is TaskStatus.CREATED


class SimulatedProcessExit(BaseException):
    """测试中模拟在两条事件之间被强制终止的进程。"""


@pytest.mark.parametrize(
    ("response", "expected_provider_calls", "expected_tool_calls"),
    [
        (
            LlmResponse(stop_reason="tool_call", tool_name="echo", tool_args={"text": "pending"}),
            2,
            1,
        ),
        (LlmResponse(stop_reason="final", text="done before verify"), 1, 0),
    ],
)
async def test_恢复时复用已落库的llm决策(
    monkeypatch: pytest.MonkeyPatch,
    response: LlmResponse,
    expected_provider_calls: int,
    expected_tool_calls: int,
) -> None:
    """在 llm_response 落库后模拟断电；恢复不能重新询问模型或丢掉该决策。"""
    responses = [response]
    if response.stop_reason == "tool_call":
        responses.append(LlmResponse(stop_reason="final", text="finished"))
    provider = ScriptedProvider(responses)
    store = FakeStore()
    runtime = Runtime(store, provider, spec(), model="m")
    original_emit = runtime._emit

    async def leave_event_log_unchanged(*_args: Any, **_kwargs: Any) -> None:
        # 真正的 SIGKILL 不会追加 error 事件；测试也保留同样的持久化边界。
        return None

    async def crash_before_verify(
        kind: EventKind,
        payload: dict[str, Any],
        *,
        idem_key: str | None = None,
        approval: Any | None = None,
        expected_seq: int | None = None,
    ) -> int:
        if kind is EventKind.PHASE_ENTER and payload.get("phase") == Phase.VERIFY.value:
            raise SimulatedProcessExit()
        return await original_emit(kind, payload, idem_key=idem_key, approval=approval)

    async def crash_before_execute(_response: LlmResponse) -> None:
        raise SimulatedProcessExit()

    monkeypatch.setattr(runtime, "_record_error", leave_event_log_unchanged)
    if response.stop_reason == "tool_call":
        monkeypatch.setattr(runtime, "_execute", crash_before_execute)
    else:
        monkeypatch.setattr(runtime, "_emit", crash_before_verify)

    with pytest.raises(SimulatedProcessExit):
        await runtime.run()

    task_id = next(iter(store.tasks))
    assert store.events[-1].kind is EventKind.LLM_RESPONSE
    resumed = Runtime(store, provider, spec(), model="m")
    result = await resumed.resume(task_id)

    assert result.status is TaskStatus.SUCCEEDED
    assert provider.calls == expected_provider_calls
    assert sum(event.kind is EventKind.TOOL_CALL for event in store.events) == expected_tool_calls
    assert not [event for event in store.events if event.kind is EventKind.ERROR]


class ExplodingProvider:
    """抛 BaseException（模拟 Ctrl+C / 事件循环取消），用来验证"崩溃也留痕"。"""

    name = "exploding"

    async def complete(self, request: Any) -> LlmResponse:
        raise asyncio.CancelledError("模拟 Ctrl+C")


async def test_崩溃先落error事件再抛出() -> None:
    store = FakeStore()
    runtime = Runtime(store, ExplodingProvider(), spec(), model="m")
    with pytest.raises(asyncio.CancelledError):
        await runtime.run()
    # 不吞异常（调用方要知道任务被打断），但事件流里必须留下痕迹
    assert store.events[-1].kind is EventKind.ERROR
    assert store.events[-1].payload["type"] == "CancelledError"
    task_id = store.events[0].task_id
    assert store.tasks[task_id].status is TaskStatus.FAILED


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("- 这是一个列表\n", "顶层必须是映射"),
        ("id: t\ngoal: '   '\n", "goal"),
        ("id: t\ngoal: g\ntools: echo\n", "tools 必须是字符串数组"),
        ("id: t\ngoal: g\ntools: [1, 2]\n", "tools 必须是字符串数组"),
    ],
)
def test_yaml字段校验(tmp_path: Any, body: str, expected: str) -> None:
    path = tmp_path / "task.yaml"
    path.write_text(body, encoding="utf-8")
    with pytest.raises(ValueError, match=expected):
        TaskSpec.from_yaml(path)
