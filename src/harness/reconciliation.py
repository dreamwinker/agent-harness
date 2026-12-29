"""用审计事件处理外部写入的未知结果。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .artifacts import canonical_json
from .fsm import EventKind, Phase, ReconciliationDecision, StepEvent, StepState, TaskStatus, apply
from .store import EffectRow, EventRow, ReconciliationWrite, Store


class ReconciliationError(RuntimeError):
    """任务、核对判断或预览版本不允许此次核对。"""


@dataclass(frozen=True, slots=True)
class ReconciliationView:
    task_id: str
    seq: int
    operation_id: str
    status: TaskStatus
    effect_version: int
    decision: ReconciliationDecision | None = None
    actor: str | None = None
    evidence: str | None = None
    decided_at: datetime | None = None


def _view_from_decision(event: EventRow) -> ReconciliationView:
    decision = event.payload["reconciliation"]
    return ReconciliationView(
        task_id=event.task_id,
        seq=event.seq,
        operation_id=decision["operation_id"],
        status=TaskStatus(decision["status"]),
        effect_version=decision["previous_effect_version"] + 1,
        decision=ReconciliationDecision(decision["decision"]),
        actor=decision["actor"],
        evidence=decision["evidence"],
        decided_at=event.created_at,
    )


class Reconciler:
    def __init__(self, store: Store) -> None:
        self._store = store

    async def preview(self, task_id: str, operation_id: str | None = None) -> ReconciliationView:
        """读取待核对写入与预览序号，供显式决定时复核。"""
        events = await self._store.list_events(task_id)
        view, _ = await self._pending(task_id, operation_id, events)
        return view

    async def decide(
        self,
        task_id: str,
        operation_id: str,
        *,
        expected_seq: int,
        decision: ReconciliationDecision | str,
        actor: str,
        evidence: str,
        prior_request_inactive: bool = False,
        receipt: dict[str, Any] | None = None,
    ) -> ReconciliationView:
        """按预览版本原子提交核对事件、任务状态和写入台账。"""
        try:
            decision = ReconciliationDecision(decision)
        except ValueError as exc:
            raise ReconciliationError("未知核对判断") from exc
        actor, evidence = actor.strip(), evidence.strip()
        if not operation_id.strip() or not actor or not evidence or expected_seq < 1:
            raise ReconciliationError("提交核对需提供操作键、操作者、证据和预览序号")
        if decision is ReconciliationDecision.RETRY and prior_request_inactive is not True:
            raise ReconciliationError("授权重试前需确认外部未生效，且旧请求已失效、不会迟到写入")
        if prior_request_inactive and decision is not ReconciliationDecision.RETRY:
            raise ReconciliationError("旧请求已失效的确认仅用于授权重试")
        if receipt is not None and (
            decision is not ReconciliationDecision.APPLIED
            or receipt.get("operation_id") != operation_id
            or not isinstance(receipt.get("receipt_id"), str)
            or not receipt["receipt_id"].strip()
            or "result" not in receipt
        ):
            raise ReconciliationError("外部回执需匹配已生效决定及操作键，并包含回执 ID 和结果")

        request = {
            "operation_id": operation_id,
            "decision": decision.value,
            "actor": actor,
            "evidence": evidence,
            "prior_request_inactive": prior_request_inactive,
            "receipt": receipt,
            "previous_seq": expected_seq,
        }
        try:
            request_json = canonical_json(request)
        except (TypeError, ValueError) as exc:
            raise ReconciliationError("核对记录需使用有效 JSON") from exc
        async with self._store.task_guard(task_id):
            events = await self._store.list_events(task_id)
            if expected_seq < len(events):
                previous = events[expected_seq]
                saved = previous.payload.get("reconciliation")
                if (
                    isinstance(saved, dict)
                    and canonical_json({key: saved.get(key) for key in request}) == request_json
                ):
                    return _view_from_decision(previous)
                raise ReconciliationError("预览已过期，请重新核对当前证据和任务状态")
            view, effect = await self._pending(task_id, operation_id, events)
            if view.seq != expected_seq:
                raise ReconciliationError("预览序号不匹配，请重新预览")

            source = "external_receipt" if receipt is not None else "human"
            payload = {
                **request,
                "source": source,
                "previous_effect_version": effect.version,
            }
            event_payload = {"reconciliation": payload}
            state = apply(
                StepState(phase=Phase.ACT, status=view.status),
                StepEvent(EventKind.NOTE, event_payload),
            )
            payload["status"] = state.status.value
            applied = decision is ReconciliationDecision.APPLIED
            result = (
                receipt["result"]
                if receipt is not None
                else {"reconciled": True, "source": "human", "evidence": evidence}
            )
            await self._store.append_event(
                task_id,
                EventKind.NOTE,
                event_payload,
                idem_key=effect.idem_key,
                expected_seq=expected_seq,
                task_status=state.status,
                reconciliation=ReconciliationWrite(
                    idem_key=effect.idem_key,
                    expected_version=effect.version,
                    applied=applied,
                    retry_authorized=decision is ReconciliationDecision.RETRY,
                    result=result if applied else None,
                    reconciliation={
                        "source": source,
                        "seq": expected_seq + 1,
                        "evidence": evidence,
                    }
                    if applied
                    else None,
                ),
            )
            (event,) = await self._store.list_events(task_id, since_seq=expected_seq)
            return _view_from_decision(event)

    async def _pending(
        self, task_id: str, operation_id: str | None, events: list[EventRow]
    ) -> tuple[ReconciliationView, EffectRow]:
        task = await self._store.get_task(task_id)
        if task is None:
            raise ReconciliationError(f"没有这个任务：{task_id}")
        if task.status is not TaskStatus.WAITING_RECONCILIATION:
            raise ReconciliationError(f"任务当前状态为 {task.status.value}，没有待核对操作")
        for event in reversed(events):
            required = event.payload.get("reconciliation_required")
            if required and event.kind is EventKind.NOTE:
                break
        else:
            raise ReconciliationError("待核对状态缺少对应的事件")
        pending_operation = required["operation_id"]
        if operation_id is not None and operation_id != pending_operation:
            raise ReconciliationError("操作键与待核对写入不匹配")
        if event.idem_key is None:
            raise ReconciliationError("待核对事件缺少台账键")
        effect = await self._store.get_effect(task_id, event.idem_key)
        if effect is None or effect.applied_at is not None or effect.retry_authorized:
            raise ReconciliationError("写入台账与预览不一致，请重新读取任务")
        seq = events[-1].seq
        latest = events[-1]
        if "reconciliation" in latest.payload:
            known = _view_from_decision(latest)
            if known.effect_version != effect.version:
                raise ReconciliationError("预览期间台账版本发生变化，请重新读取")
            return known, effect
        if effect.version != required["effect_version"]:
            raise ReconciliationError("预览期间台账版本发生变化，请重新读取")
        return ReconciliationView(
            task.id, seq, pending_operation, task.status, effect.version
        ), effect
