from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any

import pytest
from typer.testing import CliRunner

from harness.cli import app
from harness.fsm import EventKind, TaskStatus
from harness.llm.provider import LlmRequest, LlmResponse
from harness.reconciliation import Reconciler, ReconciliationError
from harness.runtime import ResumeError, Runtime, TaskSpec
from harness.store import ReconciliationWrite, Store, TaskConflict
from harness.tools.registry import Tool

pytestmark = pytest.mark.db

SPEC = TaskSpec("reconcile", "处理一笔业务写入", tools=("write_order",))
OPERATION = "order-23:pay:1"
RECEIPT = {"operation_id": OPERATION, "receipt_id": "receipt-1", "result": {"accepted": True}}


class Provider:
    name = "mock"

    async def complete(self, request: LlmRequest) -> LlmResponse:
        if any(message["role"] == "tool" for message in request.messages):
            return LlmResponse("final", text="已收到处理结果")
        return LlmResponse("tool_call", tool_name="write_order", tool_args={"order": "23"})


def _driver(
    store: Store, calls: list[str], *, failures: int = 1, registered: bool = True
) -> Runtime:
    def operation(args: Mapping[str, Any], operation_id: str) -> dict[str, Any]:
        calls.append(operation_id)
        if len(calls) <= failures:
            raise OSError("请求断开")
        return RECEIPT["result"]

    tool = Tool(
        "write_order",
        "登记订单",
        {"type": "object"},
        "low",
        dict,
        operation_key=lambda args: OPERATION,
        operation_handler=operation,
    )
    registry = {tool.name: tool} if registered else {}
    return Runtime(store, Provider(), SPEC, model="mock", registry=registry)


async def test_外部回执恢复且允许重复提交同一判断(store: Store) -> None:
    calls: list[str] = []
    started = await _driver(store, calls).run()
    task_id = started.task_id
    assert started.status is TaskStatus.WAITING_RECONCILIATION
    service = Reconciler(store)
    before = await store.list_events(task_id)
    with pytest.raises(ReconciliationError, match="操作键"):
        await service.preview(task_id, "different-operation")
    view = await service.preview(task_id, OPERATION)
    assert view.seq == before[-1].seq
    repeated = await _driver(store, calls, registered=False).resume(task_id)
    assert repeated.status is TaskStatus.WAITING_RECONCILIATION
    assert await store.list_events(task_id) == before
    assert calls == [OPERATION]

    decision = {
        "decision": "applied",
        "actor": "核对员",
        "evidence": "receipt://ledger/receipt-1",
        "receipt": RECEIPT,
        "expected_seq": view.seq,
    }
    saved = await service.decide(task_id, OPERATION, **decision)
    assert saved == await service.decide(task_id, OPERATION, **decision)
    with pytest.raises(ReconciliationError, match="预览已过期"):
        await service.decide(task_id, OPERATION, **{**decision, "actor": "另一位核对员"})
    events = await store.list_events(task_id)
    assert len(events) == len(before) + 1
    assert events[-1].payload["reconciliation"]["previous_effect_version"] == view.effect_version
    assert events[-1].payload["reconciliation"]["actor"] == "核对员"
    assert events[-1].created_at == saved.decided_at

    done = await _driver(store, calls).resume(task_id)
    assert done.status is TaskStatus.SUCCEEDED
    assert calls == [OPERATION]
    results = [
        event for event in await store.list_events(task_id) if event.kind is EventKind.TOOL_RESULT
    ]
    assert len(results) == 1
    assert results[0].payload["result"] == RECEIPT["result"]
    assert results[0].payload["reconciliation"]["source"] == "external_receipt"
    assert results[0].payload["reconciliation"]["seq"] == saved.seq
    assert saved == await service.decide(task_id, OPERATION, **decision)


async def test_每次写入重试授权只消费一次且沿用业务键(store: Store) -> None:
    calls: list[str] = []
    started = await _driver(store, calls, failures=2).run()
    service = Reconciler(store)
    preview = await service.preview(started.task_id)
    with pytest.raises(ReconciliationError, match="旧请求已失效"):
        await service.decide(
            started.task_id,
            OPERATION,
            expected_seq=preview.seq,
            decision="retry",
            actor="核对员",
            evidence="receipt://ledger/no-write",
        )

    async def authorize_retry(seq: int) -> None:
        await service.decide(
            started.task_id,
            OPERATION,
            expected_seq=seq,
            prior_request_inactive=True,
            decision="retry",
            actor="核对员",
            evidence="receipt://ledger/old-request-expired",
        )

    await authorize_retry(preview.seq)
    again = await _driver(store, calls, failures=2).resume(started.task_id)
    assert again.status is TaskStatus.WAITING_RECONCILIATION
    assert calls == [OPERATION, OPERATION]
    still_waiting = await _driver(store, calls, failures=2).resume(started.task_id)
    assert still_waiting.status is TaskStatus.WAITING_RECONCILIATION
    assert calls == [OPERATION, OPERATION]
    second_preview = await service.preview(started.task_id)
    await authorize_retry(second_preview.seq)

    done = await _driver(store, calls, failures=2).resume(started.task_id)
    assert done.status is TaskStatus.SUCCEEDED
    assert calls == [OPERATION, OPERATION, OPERATION]
    events = await store.list_events(started.task_id)
    assert sum(event.kind is EventKind.TOOL_CALL for event in events) == 1
    assert sum(bool(event.payload.get("effect_retry_started")) for event in events) == 2


async def test_人工作为结果来源且台账条件更新失败时回滚(store: Store) -> None:
    calls: list[str] = []
    started = await _driver(store, calls).run()
    service = Reconciler(store)
    view = await service.preview(started.task_id)
    (pending,) = await store.pending_effects(started.task_id)
    with pytest.raises(TaskConflict, match="effect reconciliation version changed"):
        await store.append_event(
            started.task_id,
            EventKind.NOTE,
            {"reconciliation": {"decision": "applied"}},
            task_status=TaskStatus.RUNNING,
            expected_seq=view.seq,
            reconciliation=ReconciliationWrite(
                idem_key=pending.idem_key,
                expected_version=pending.version + 1,
                applied=True,
                retry_authorized=False,
            ),
        )
    assert await service.preview(started.task_id) == view
    await service.decide(
        started.task_id,
        OPERATION,
        expected_seq=view.seq,
        decision="applied",
        actor="核对员",
        evidence="工单 129：已在外部后台确认",
    )
    done = await _driver(store, calls).resume(started.task_id)
    assert done.status is TaskStatus.SUCCEEDED
    (result,) = [
        row.payload
        for row in await store.list_events(started.task_id)
        if row.kind is EventKind.TOOL_RESULT
    ]
    assert result["result"] == {
        "reconciled": True,
        "source": "human",
        "evidence": "工单 129：已在外部后台确认",
    }
    assert result["reconciliation"]["source"] == "human"
    assert calls == [OPERATION]


async def test_CLI只读预览且能够记录未确认和终止(
    store: Store, test_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DATABASE_URL", test_dsn)
    calls: list[str] = []
    started = await _driver(store, calls).run()
    task_id = started.task_id
    before = await store.list_events(task_id)
    runner = CliRunner()

    async def cli(*opts: str) -> Any:
        return await asyncio.to_thread(runner.invoke, app, ["reconcile", task_id, *opts])

    preview = await cli()
    assert preview.exit_code == 0, preview.output
    assert f"operation: {OPERATION}" in preview.output
    assert f"seq: {before[-1].seq}" in preview.output
    assert await store.list_events(task_id) == before
    refused = await cli("--operation", OPERATION, "--evidence", "receipt://ledger")
    assert refused.exit_code == 2
    assert await store.list_events(task_id) == before

    options = ("--operation", OPERATION, "--actor", "QA", "--evidence", "receipt://ledger")
    waiting = await cli(
        *options, "--decision", "unconfirmed", "--expected-seq", str(before[-1].seq)
    )
    assert waiting.exit_code == 0, waiting.output
    assert "waiting_reconciliation" in waiting.output
    abort = await cli(*options, "--decision", "abort", "--expected-seq", str(before[-1].seq + 1))
    assert abort.exit_code == 0, abort.output
    assert "aborted" in abort.output
    with pytest.raises(ResumeError, match="终态"):
        await _driver(store, calls).resume(task_id)
    (effect,) = await store.pending_effects(task_id)
    assert effect.result is None
    assert calls == [OPERATION]
