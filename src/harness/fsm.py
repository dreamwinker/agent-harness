"""fsm.py — 任务/阶段状态机。

负责：合法转移的判定与结果计算（纯函数，零 IO、零时钟、零随机）。
不负责：事件持久化、调度、重试退避、工具执行。

约束：本模块**不 import 任何项目内模块**。它是语义的根，任何 IO 依赖都会让
"恢复语义可证明"变成"跑起来再说"。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Any, Final


class IllegalTransition(Exception):
    """调用方违反状态机契约。不做静默纠正——静默纠正会让事件流说谎。"""


class Phase(StrEnum):
    PLAN = "plan"
    APPROVE = "approve"
    ACT = "act"
    OBSERVE = "observe"
    VERIFY = "verify"


class TaskStatus(StrEnum):
    CREATED = "created"
    RUNNING = "running"
    WAITING_APPROVAL = "waiting_approval"
    WAITING_RECONCILIATION = "waiting_reconciliation"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    ABORTED = "aborted"


class EventKind(StrEnum):
    PHASE_ENTER = "phase_enter"
    LLM_REQUEST = "llm_request"
    LLM_RESPONSE = "llm_response"
    TOOL_CALL = "tool_call"
    TOOL_RESULT = "tool_result"
    APPROVAL_REQUEST = "approval_request"
    APPROVAL_DECISION = "approval_decision"
    ERROR = "error"
    NOTE = "note"


TERMINAL_STATUSES: Final[frozenset[TaskStatus]] = frozenset(
    {TaskStatus.SUCCEEDED, TaskStatus.FAILED, TaskStatus.ABORTED}
)

# §3.2 的转移表：阶段只能按这张图前进。phase_enter 是唯一改变 phase 的事件，
# 因此"当前阶段"永远等于最后一条 phase_enter 的 payload——事件即状态。
LEGAL_PHASE_EDGES: Final[frozenset[tuple[Phase, Phase]]] = frozenset(
    {
        (Phase.PLAN, Phase.APPROVE),
        (Phase.PLAN, Phase.VERIFY),
        (Phase.APPROVE, Phase.ACT),
        (Phase.APPROVE, Phase.PLAN),
        (Phase.ACT, Phase.OBSERVE),
        (Phase.OBSERVE, Phase.VERIFY),
        (Phase.VERIFY, Phase.PLAN),
    }
)

LEGAL_STATUS_EDGES: Final[frozenset[tuple[TaskStatus, TaskStatus]]] = frozenset(
    {
        (TaskStatus.CREATED, TaskStatus.RUNNING),
        (TaskStatus.CREATED, TaskStatus.ABORTED),
        (TaskStatus.RUNNING, TaskStatus.WAITING_APPROVAL),
        (TaskStatus.RUNNING, TaskStatus.WAITING_RECONCILIATION),
        (TaskStatus.RUNNING, TaskStatus.SUCCEEDED),
        (TaskStatus.RUNNING, TaskStatus.FAILED),
        (TaskStatus.RUNNING, TaskStatus.ABORTED),
        (TaskStatus.WAITING_APPROVAL, TaskStatus.RUNNING),
        (TaskStatus.WAITING_APPROVAL, TaskStatus.FAILED),
        (TaskStatus.WAITING_APPROVAL, TaskStatus.ABORTED),
        (TaskStatus.WAITING_RECONCILIATION, TaskStatus.RUNNING),
        (TaskStatus.WAITING_RECONCILIATION, TaskStatus.ABORTED),
    }
)

# VERIFY 的判定用 note 事件承载（payload 里带 decision），这样不必给 events.kind
# 增加第十种取值——§6 的契约是九种，改动契约要单独讨论，不能顺手加。
VERIFY_DONE: Final[str] = "done"
VERIFY_RETRY: Final[str] = "retry"
VERIFY_GIVE_UP: Final[str] = "give_up"
VERIFY_DECISIONS: Final[frozenset[str]] = frozenset({VERIFY_DONE, VERIFY_RETRY, VERIFY_GIVE_UP})


class ReconciliationDecision(StrEnum):
    APPLIED = "applied"
    RETRY = "retry"
    UNCONFIRMED = "unconfirmed"
    ABORT = "abort"


@dataclass(frozen=True, slots=True)
class StepState:
    """一次任务运行的 FSM 状态。不可变：apply() 返回新实例，调用方无从就地篡改。"""

    status: TaskStatus = TaskStatus.CREATED
    phase: Phase | None = None
    step_no: int = 0
    tool_calls: int = 0
    retries: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    budget_tokens: int | None = None

    @property
    def tokens_used(self) -> int:
        return self.tokens_in + self.tokens_out

    @property
    def is_terminal(self) -> bool:
        return self.status in TERMINAL_STATUSES

    def as_dict(self) -> dict[str, Any]:
        """可落库的扁平表示（snapshots.state）。不携带 messages：凭据与体积都不该进快照。"""
        return {
            "status": self.status.value,
            "phase": self.phase.value if self.phase is not None else None,
            "step_no": self.step_no,
            "tool_calls": self.tool_calls,
            "retries": self.retries,
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
            "budget_tokens": self.budget_tokens,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> StepState:
        """从 snapshots.state 还原。用于 M2 的恢复，因此字段缺失必须立刻炸而不是给默认值。"""
        phase = raw["phase"]
        return cls(
            status=TaskStatus(raw["status"]),
            phase=Phase(phase) if phase is not None else None,
            step_no=int(raw["step_no"]),
            tool_calls=int(raw["tool_calls"]),
            retries=int(raw["retries"]),
            tokens_in=int(raw["tokens_in"]),
            tokens_out=int(raw["tokens_out"]),
            budget_tokens=raw["budget_tokens"],
        )


@dataclass(frozen=True, slots=True)
class StepEvent:
    """喂给 apply() 的最小事件视图。payload 用的都是已落库的原始 dict。"""

    kind: EventKind
    payload: Mapping[str, Any] = field(default_factory=dict)


def is_terminal(status: TaskStatus) -> bool:
    return status in TERMINAL_STATUSES


def next_status(status: TaskStatus, target: TaskStatus) -> TaskStatus:
    """按 §3.1 校验并返回新状态。非法边抛 IllegalTransition。"""
    if (status, target) not in LEGAL_STATUS_EDGES:
        raise IllegalTransition(f"task status {status.value} -> {target.value} is not allowed")
    return target


def next_phase(current: Phase | None, target: Phase) -> Phase:
    """按 §3.2 校验并返回新阶段。None 表示任务尚未进入任何阶段，只允许进 PLAN。"""
    if current is None:
        if target is not Phase.PLAN:
            raise IllegalTransition(f"first phase must be plan, got {target.value}")
        return target
    if (current, target) not in LEGAL_PHASE_EDGES:
        raise IllegalTransition(f"phase {current.value} -> {target.value} is not allowed")
    return target


def _payload_phase(payload: Mapping[str, Any]) -> Phase:
    raw = payload.get("phase")
    try:
        return Phase(str(raw))
    except ValueError as exc:
        raise IllegalTransition(f"unknown phase in payload: {raw!r}") from exc


def _payload_decision(payload: Mapping[str, Any]) -> str | None:
    decision = payload.get("decision")
    if decision is None:
        return None
    if decision not in VERIFY_DECISIONS:
        raise IllegalTransition(f"unknown verify decision: {decision!r}")
    return str(decision)


def _require_phase(state: StepState, expected: Phase, event: EventKind) -> None:
    if state.phase is not expected:
        got = state.phase.value if state.phase else None
        raise IllegalTransition(f"{event.value} requires phase {expected.value}, got {got}")


def _require_status(state: StepState, expected: TaskStatus, event: EventKind) -> None:
    if state.status is not expected:
        raise IllegalTransition(
            f"{event.value} requires status {expected.value}, got {state.status.value}"
        )


def apply(state: StepState, event: StepEvent) -> StepState:
    """把一条事件作用到状态上，返回新状态。

    这是整个项目唯一允许改变运行时状态的地方。分支与 §3.3 的表一一对应，
    tests/test_fsm.py 会遍历所有 kind × 所有前置状态。
    """
    if state.is_terminal:
        raise IllegalTransition(
            f"task already terminal: {state.status.value}; event {event.kind.value}"
        )
    if state.status is TaskStatus.WAITING_RECONCILIATION and event.kind is not EventKind.NOTE:
        raise IllegalTransition("cannot advance while waiting_reconciliation")

    match event.kind:
        case EventKind.PHASE_ENTER:
            if state.status is TaskStatus.WAITING_APPROVAL:
                raise IllegalTransition("cannot enter phase while waiting_approval")
            target = next_phase(state.phase, _payload_phase(event.payload))
            status = (
                next_status(state.status, TaskStatus.RUNNING)
                if state.status is TaskStatus.CREATED
                else state.status
            )
            step_no = state.step_no + 1 if target is Phase.PLAN else state.step_no
            return _replace(state, status=status, phase=target, step_no=step_no)

        case EventKind.LLM_REQUEST:
            _require_phase(state, Phase.PLAN, event.kind)
            _require_status(state, TaskStatus.RUNNING, event.kind)
            return state

        case EventKind.LLM_RESPONSE:
            _require_phase(state, Phase.PLAN, event.kind)
            _require_status(state, TaskStatus.RUNNING, event.kind)
            new_state = _replace(
                state,
                tokens_in=state.tokens_in + int(event.payload.get("tokens_in") or 0),
                tokens_out=state.tokens_out + int(event.payload.get("tokens_out") or 0),
            )
            budget = new_state.budget_tokens
            if budget is not None and new_state.tokens_used > budget:
                # 超预算不是"错误"，是 VERIFY 都救不回来的失败：直接终态，避免无限续命。
                return _replace(new_state, status=next_status(new_state.status, TaskStatus.FAILED))
            return new_state

        case EventKind.TOOL_CALL:
            _require_phase(state, Phase.ACT, event.kind)
            _require_status(state, TaskStatus.RUNNING, event.kind)
            return _replace(state, tool_calls=state.tool_calls + 1)

        case EventKind.TOOL_RESULT:
            _require_phase(state, Phase.ACT, event.kind)
            _require_status(state, TaskStatus.RUNNING, event.kind)
            return state

        case EventKind.APPROVAL_REQUEST:
            _require_phase(state, Phase.APPROVE, event.kind)
            _require_status(state, TaskStatus.RUNNING, event.kind)
            return _replace(state, status=next_status(state.status, TaskStatus.WAITING_APPROVAL))

        case EventKind.APPROVAL_DECISION:
            _require_phase(state, Phase.APPROVE, event.kind)
            _require_status(state, TaskStatus.WAITING_APPROVAL, event.kind)
            approved = bool(event.payload.get("approved"))
            running = _replace(state, status=next_status(state.status, TaskStatus.RUNNING))
            # 放行后进 ACT；拒绝则退回 PLAN 重规划，且计数一次重试（重试有预算）。
            if approved:
                return running
            return _replace(running, retries=running.retries + 1)

        case EventKind.ERROR:
            return _replace(state, status=next_status(state.status, TaskStatus.FAILED))

        case EventKind.NOTE:
            return _apply_note(state, event.payload)

    raise IllegalTransition(f"unhandled event kind: {event.kind}")  # pragma: no cover


def _apply_note(state: StepState, payload: Mapping[str, Any]) -> StepState:
    """重放自由注释、VERIFY 判定与写入核对。"""
    if payload.get("reconciliation_required"):
        _require_phase(state, Phase.ACT, EventKind.NOTE)
        _require_status(state, TaskStatus.RUNNING, EventKind.NOTE)
        return _replace(state, status=next_status(state.status, TaskStatus.WAITING_RECONCILIATION))
    if payload.get("reconciliation"):
        _require_phase(state, Phase.ACT, EventKind.NOTE)
        _require_status(state, TaskStatus.WAITING_RECONCILIATION, EventKind.NOTE)
        raw = payload["reconciliation"]
        try:
            reconciliation = ReconciliationDecision(raw["decision"])
        except (TypeError, ValueError, KeyError) as exc:
            raise IllegalTransition("invalid reconciliation decision") from exc
        if reconciliation is ReconciliationDecision.UNCONFIRMED:
            return state
        target = (
            TaskStatus.ABORTED
            if reconciliation is ReconciliationDecision.ABORT
            else TaskStatus.RUNNING
        )
        return _replace(state, status=next_status(state.status, target))
    decision = _payload_decision(payload)
    if decision is None:
        return state
    _require_phase(state, Phase.VERIFY, EventKind.NOTE)
    _require_status(state, TaskStatus.RUNNING, EventKind.NOTE)
    if decision == VERIFY_DONE:
        return _replace(state, status=next_status(state.status, TaskStatus.SUCCEEDED))
    if decision == VERIFY_GIVE_UP:
        return _replace(state, status=next_status(state.status, TaskStatus.FAILED))
    # VERIFY_RETRY：阶段仍停在 VERIFY，由运行时随后发 phase_enter(plan) 完成转移，
    # 保证"阶段只由 phase_enter 改变"这条不变量不被打破。
    return state


def _replace(state: StepState, **changes: Any) -> StepState:
    return replace(state, **changes)
