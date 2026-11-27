"""test_approvals.py — M3 审批闸门的端到端测试。

这些测试必须打真实 PostgreSQL：审批的核心承诺是"进程可以退出、状态还在库里"，
用内存假 Store 测不出 waiting_approval 跨进程存活，也测不出 approvals 行与事件 seq
的绑定。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from harness.fsm import EventKind, TaskStatus
from harness.llm.mock import FINAL_APPROVAL_TEXT, SCRIPT_APPROVAL, MockProvider
from harness.replay import replay
from harness.runtime import Runtime, TaskSpec
from harness.store import ApprovalNotPending, Store
from harness.tools.registry import Tool

pytestmark = pytest.mark.db

GOAL = "审批闸门端到端：写文件前必须有人点头"
TOOLS = ("write_file", "echo", "add")


def _runtime(store: Store, *, tools: tuple[str, ...] = TOOLS) -> Runtime:
    provider = MockProvider(script=SCRIPT_APPROVAL, final_text=FINAL_APPROVAL_TEXT)
    spec = TaskSpec(
        id="task-003-approval",
        goal=GOAL,
        budget_tokens=20000,
        max_steps=10,
        tools=tools,
    )
    return Runtime(store, provider, spec, model="mock-model")


async def test_中风险工具挂起且不产生tool_call(
    store: Store, write_file_tool: tuple[Tool, list[dict[str, Any]]]
) -> None:
    _tool, calls = write_file_tool
    result = await _runtime(store).run()

    assert result.status is TaskStatus.WAITING_APPROVAL
    task = await store.get_task(result.task_id)
    assert task is not None and task.status is TaskStatus.WAITING_APPROVAL

    approvals = await store.list_approvals(result.task_id)
    assert len(approvals) == 1
    approval = approvals[0]
    assert approval.status == "pending"
    assert approval.tool == "write_file"
    assert approval.risk == "medium"
    assert approval.decided_by is None and approval.decided_at is None

    events = await store.list_events(result.task_id)
    assert events[-1].kind is EventKind.APPROVAL_REQUEST
    assert events[-1].seq == approval.seq
    assert events[-1].payload["approval_id"] == approval.id
    # 审批前绝不能有 tool_call：否则"先执行再补票"就白审了。
    assert not [event for event in events if event.kind is EventKind.TOOL_CALL]
    assert calls == []

    # expires_at 默认 24h，给一点时钟误差余量，但必须明显不是"永不过期"。
    assert approval.expires_at is not None
    remaining = approval.expires_at - datetime.now(UTC)
    assert timedelta(hours=23, minutes=59) < remaining <= timedelta(hours=24)
    assert result.events == len(events)


async def test_待决定时再resume仍停在waiting(
    store: Store, write_file_tool: tuple[Tool, list[dict[str, Any]]]
) -> None:
    _tool, calls = write_file_tool
    first = await _runtime(store).run()

    again = await _runtime(store).resume(first.task_id)

    assert again.status is TaskStatus.WAITING_APPROVAL
    assert len(await store.list_approvals(first.task_id)) == 1
    assert not [
        event
        for event in await store.list_events(first.task_id)
        if event.kind is EventKind.TOOL_CALL
    ]
    assert calls == []


async def test_批准后恢复执行且副作用只落一次(
    store: Store, write_file_tool: tuple[Tool, list[dict[str, Any]]]
) -> None:
    _tool, calls = write_file_tool
    first = await _runtime(store).run()
    pending = await store.pending_approval(first.task_id)
    assert pending is not None

    decided = await store.decide_approval(pending.id, True, "tester")
    assert decided.status == "approved"
    assert decided.decided_by == "tester"

    resumed = await _runtime(store).resume(first.task_id)

    assert resumed.status is TaskStatus.SUCCEEDED
    assert len(calls) == 1
    effects = await store.list_effects(first.task_id)
    # 每个工具调用都会有一行 effect；这里只关心写文件那一行，且必须恰好一行 applied。
    write_effects = [
        effect
        for effect in effects
        if effect.result == {"path": "approval-demo.txt", "bytes": len(b"approved by human")}
    ]
    assert len(write_effects) == 1
    assert write_effects[0].applied_at is not None
    events = await store.list_events(first.task_id)
    assert [event.kind for event in events].count(EventKind.TOOL_CALL) == 3
    assert events[-1].kind is EventKind.NOTE
    assert events[-1].payload["decision"] == "done"

    # 事件是唯一真相：重放审批事件后必须还是 succeeded。
    report = await replay(store, first.task_id, goal=GOAL, budget_tokens=20000)
    assert report.state.status is TaskStatus.SUCCEEDED
    assert report.tool_calls == 3


async def test_拒绝后恢复为failed且不执行工具(
    store: Store, write_file_tool: tuple[Tool, list[dict[str, Any]]]
) -> None:
    _tool, calls = write_file_tool
    first = await _runtime(store).run()
    pending = await store.pending_approval(first.task_id)
    assert pending is not None

    await store.decide_approval(pending.id, False, "tester")
    resumed = await _runtime(store).resume(first.task_id)

    assert resumed.status is TaskStatus.FAILED
    task = await store.get_task(first.task_id)
    assert task is not None and task.status is TaskStatus.FAILED
    events = await store.list_events(first.task_id)
    assert not [event for event in events if event.kind is EventKind.TOOL_CALL]
    assert events[-2].kind is EventKind.APPROVAL_DECISION
    assert events[-2].payload["approved"] is False
    assert events[-2].payload["decided_by"] == "tester"
    assert events[-1].kind is EventKind.ERROR
    assert events[-1].payload["type"] == "ApprovalRejected"
    assert calls == []
    assert await store.list_effects(first.task_id) == []


async def test_重复决定报错(
    store: Store, write_file_tool: tuple[Tool, list[dict[str, Any]]]
) -> None:
    del write_file_tool
    first = await _runtime(store).run()
    pending = await store.pending_approval(first.task_id)
    assert pending is not None

    await store.decide_approval(pending.id, True, "first")
    with pytest.raises(ApprovalNotPending):
        await store.decide_approval(pending.id, False, "second")

    decided = await store.get_approval(pending.id)
    assert decided is not None
    assert decided.status == "approved"
    assert decided.decided_by == "first"
