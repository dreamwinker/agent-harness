"""test_fsm.py — 状态机的全部合法/非法转移。

这个文件的价值在于"遍历"而不是"举例"：合法边逐条走、非法边逐条撞、九种事件逐种
在错误前置条件下撞墙。改 fsm.py 时如果忘了更新转移表，这里会立刻红。
"""

from __future__ import annotations

import itertools

import pytest

from harness.fsm import (
    LEGAL_PHASE_EDGES,
    LEGAL_STATUS_EDGES,
    TERMINAL_STATUSES,
    VERIFY_DONE,
    VERIFY_GIVE_UP,
    VERIFY_RETRY,
    EventKind,
    IllegalTransition,
    Phase,
    StepEvent,
    StepState,
    TaskStatus,
    apply,
    is_terminal,
    next_phase,
    next_status,
)

ALL_PHASES = list(Phase)
ALL_STATUSES = list(TaskStatus)
ALL_KINDS = list(EventKind)
PHASE_EVENT = StepEvent(EventKind.PHASE_ENTER, {"phase": "approve"})


def running(phase: Phase = Phase.PLAN, **kwargs: object) -> StepState:
    base: dict[str, object] = {"status": TaskStatus.RUNNING, "phase": phase, "step_no": 1}
    base.update(kwargs)
    return StepState(**base)  # type: ignore[arg-type]


# --------------------------------------------------------------- 状态：合法/非法
@pytest.mark.parametrize(("src", "dst"), sorted(LEGAL_STATUS_EDGES))
def test_合法状态边(src: TaskStatus, dst: TaskStatus) -> None:
    assert next_status(src, dst) is dst


def test_非法状态边覆盖全集() -> None:
    illegal = [
        (src, dst)
        for src, dst in itertools.product(ALL_STATUSES, ALL_STATUSES)
        if (src, dst) not in LEGAL_STATUS_EDGES
    ]
    assert len(illegal) == len(ALL_STATUSES) ** 2 - len(LEGAL_STATUS_EDGES)
    for src, dst in illegal:
        with pytest.raises(IllegalTransition):
            next_status(src, dst)


def test_同状态自转移非法() -> None:
    for status in ALL_STATUSES:
        with pytest.raises(IllegalTransition):
            next_status(status, status)


# --------------------------------------------------------------- 阶段：合法/非法
@pytest.mark.parametrize(("src", "dst"), sorted(LEGAL_PHASE_EDGES))
def test_合法阶段边(src: Phase, dst: Phase) -> None:
    assert next_phase(src, dst) is dst


def test_非法阶段边覆盖全集() -> None:
    for src, dst in itertools.product(ALL_PHASES, ALL_PHASES):
        if (src, dst) in LEGAL_PHASE_EDGES:
            continue
        with pytest.raises(IllegalTransition):
            next_phase(src, dst)


def test_空阶段只允许进plan() -> None:
    assert next_phase(None, Phase.PLAN) is Phase.PLAN
    for phase in ALL_PHASES:
        if phase is Phase.PLAN:
            continue
        with pytest.raises(IllegalTransition):
            next_phase(None, phase)


def test_phase_enter_是唯一能改phase的事件() -> None:
    """除 phase_enter 外，任何事件都不能改变 phase。"""
    sentinel = StepState(status=TaskStatus.RUNNING, phase=Phase.ACT, step_no=1, tool_calls=1)
    for kind in ALL_KINDS:
        if kind is EventKind.PHASE_ENTER:
            continue
        try:
            new_state = apply(sentinel, StepEvent(kind, {}))
        except IllegalTransition:
            continue
        assert new_state.phase is sentinel.phase, f"{kind} 改变了 phase"


# ----------------------------------------------------- 事件：每个 kind 的前置条件
def test_llm_request_只能在plan且running() -> None:
    assert apply(running(Phase.PLAN), StepEvent(EventKind.LLM_REQUEST, {})) == running(Phase.PLAN)
    for phase in ALL_PHASES:
        if phase is Phase.PLAN:
            continue
        with pytest.raises(IllegalTransition):
            apply(running(phase), StepEvent(EventKind.LLM_REQUEST, {}))
    with pytest.raises(IllegalTransition):
        apply(
            StepState(status=TaskStatus.CREATED, phase=Phase.PLAN, step_no=1),
            StepEvent(EventKind.LLM_REQUEST, {}),
        )


def test_llm_response_累计token() -> None:
    new_state = apply(
        running(Phase.PLAN, budget_tokens=1000),
        StepEvent(EventKind.LLM_RESPONSE, {"tokens_in": 30, "tokens_out": 20}),
    )
    assert (new_state.tokens_in, new_state.tokens_out, new_state.tokens_used) == (30, 20, 50)


def test_超预算直接failed而不是重试() -> None:
    new_state = apply(
        running(Phase.PLAN, budget_tokens=100),
        StepEvent(EventKind.LLM_RESPONSE, {"tokens_in": 80, "tokens_out": 30}),
    )
    assert new_state.status is TaskStatus.FAILED
    assert is_terminal(new_state.status)


def test_tool_call_只能在act并计数() -> None:
    new_state = apply(running(Phase.ACT), StepEvent(EventKind.TOOL_CALL, {"tool": "echo"}))
    assert new_state.tool_calls == 1
    for phase in ALL_PHASES:
        if phase is Phase.ACT:
            continue
        with pytest.raises(IllegalTransition):
            apply(running(phase), StepEvent(EventKind.TOOL_CALL, {}))


def test_tool_result_只能在act() -> None:
    assert apply(running(Phase.ACT), StepEvent(EventKind.TOOL_RESULT, {})) == running(Phase.ACT)
    for phase in ALL_PHASES:
        if phase is Phase.ACT:
            continue
        with pytest.raises(IllegalTransition):
            apply(running(phase), StepEvent(EventKind.TOOL_RESULT, {}))


def test_审批链路_放行与拒绝() -> None:
    requested = apply(
        running(Phase.APPROVE), StepEvent(EventKind.APPROVAL_REQUEST, {"tool": "write_file"})
    )
    assert requested.status is TaskStatus.WAITING_APPROVAL

    approved = apply(requested, StepEvent(EventKind.APPROVAL_DECISION, {"approved": True}))
    assert approved.status is TaskStatus.RUNNING
    assert approved.phase is Phase.APPROVE
    assert approved.retries == 0

    rejected = apply(requested, StepEvent(EventKind.APPROVAL_DECISION, {"approved": False}))
    assert rejected.status is TaskStatus.RUNNING
    assert rejected.retries == 1


def test_waiting_approval_时禁止进入新阶段() -> None:
    waiting = StepState(status=TaskStatus.WAITING_APPROVAL, phase=Phase.APPROVE, step_no=1)
    with pytest.raises(IllegalTransition):
        apply(waiting, PHASE_EVENT)


def test_error_落到failed() -> None:
    new_state = apply(running(), StepEvent(EventKind.ERROR, {"type": "ProviderError"}))
    assert new_state.status is TaskStatus.FAILED


# ------------------------------------------------------------------- VERIFY 判定
def test_verify_done_成功() -> None:
    new_state = apply(running(Phase.VERIFY), StepEvent(EventKind.NOTE, {"decision": VERIFY_DONE}))
    assert new_state.status is TaskStatus.SUCCEEDED


def test_verify_give_up_失败() -> None:
    new_state = apply(
        running(Phase.VERIFY), StepEvent(EventKind.NOTE, {"decision": VERIFY_GIVE_UP})
    )
    assert new_state.status is TaskStatus.FAILED


def test_verify_retry_留在verify等下一次plan() -> None:
    new_state = apply(running(Phase.VERIFY), StepEvent(EventKind.NOTE, {"decision": VERIFY_RETRY}))
    assert new_state.status is TaskStatus.RUNNING
    assert new_state.phase is Phase.VERIFY
    # VERIFY → PLAN 是合法边，运行时随后会发这条 phase_enter
    assert next_phase(new_state.phase, Phase.PLAN) is Phase.PLAN


def test_note_无decision是自由注释() -> None:
    assert apply(running(), StepEvent(EventKind.NOTE, {"message": "hi"})) == running()


def test_note_带decision必须在verify() -> None:
    with pytest.raises(IllegalTransition):
        apply(running(Phase.PLAN), StepEvent(EventKind.NOTE, {"decision": VERIFY_DONE}))


def test_note_未知decision被拒() -> None:
    with pytest.raises(IllegalTransition):
        apply(running(Phase.VERIFY), StepEvent(EventKind.NOTE, {"decision": "maybe"}))


# --------------------------------------------------------------- 终端状态与步数
@pytest.mark.parametrize("status", sorted(TERMINAL_STATUSES))
def test_终端状态吸收一切事件(status: TaskStatus) -> None:
    terminal = StepState(status=status, phase=Phase.VERIFY, step_no=3)
    for kind in ALL_KINDS:
        with pytest.raises(IllegalTransition):
            apply(terminal, StepEvent(kind, {"phase": "plan", "decision": VERIFY_DONE}))


def test_初次进入plan推进step_no() -> None:
    created = StepState(status=TaskStatus.CREATED, phase=None, budget_tokens=100)
    planned = apply(created, StepEvent(EventKind.PHASE_ENTER, {"phase": "plan"}))
    assert planned.phase is Phase.PLAN
    assert planned.status is TaskStatus.RUNNING
    assert planned.step_no == 1
    # 进其它阶段不再推进步数
    assert apply(planned, PHASE_EVENT).step_no == 1


def test_每个kind都有合法前置状态() -> None:
    """遍历确保没有"写了却永远触发不了"的分支。"""
    reachable = {
        EventKind.PHASE_ENTER,
        EventKind.LLM_REQUEST,
        EventKind.LLM_RESPONSE,
        EventKind.TOOL_CALL,
        EventKind.TOOL_RESULT,
        EventKind.APPROVAL_REQUEST,
        EventKind.APPROVAL_DECISION,
        EventKind.ERROR,
        EventKind.NOTE,
    }
    for kind in ALL_KINDS:
        assert kind in reachable
        found = False
        for status, phase in itertools.product(ALL_STATUSES, [*ALL_PHASES, None]):
            if status in TERMINAL_STATUSES:
                continue
            state = StepState(status=status, phase=phase, step_no=1)
            for payload in ({"phase": "verify"}, {"decision": VERIFY_DONE}, {"approved": True}, {}):
                try:
                    apply(state, StepEvent(kind, payload))
                except IllegalTransition:
                    continue
                found = True
                break
            if found:
                break
        assert found, f"{kind} 没有任何合法前置状态"


def test_as_dict_往返() -> None:
    state = running(
        Phase.OBSERVE, step_no=2, tool_calls=1, tokens_in=10, tokens_out=5, budget_tokens=99
    )
    assert StepState.from_dict(state.as_dict()) == state


def test_payload_里未知phase被拒() -> None:
    with pytest.raises(IllegalTransition):
        apply(running(), StepEvent(EventKind.PHASE_ENTER, {"phase": "deploy"}))
