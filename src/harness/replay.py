"""replay.py — 从事件日志把状态重新算出来，并证明"重放没有分叉"。

恢复的核心不是"接着跑"，而是**先证明自己没记错**。所以这里做三件事：

1. 按 seq 顺序把事件逐条喂给 `fsm.apply()`，重建 `StepState` 与对话历史；
2. 每一个 `llm_request` / `tool_call` 都必须命中 artifact 缓存，并且用重算的
   idem_key 与库里存的那一个逐字符比对——不一致就是 `ReplayDivergence`；
3. 与最新快照比对：快照是加速用的，不是真相；真相是事件。两者不一致时
   **相信事件、报告分叉**，而不是拿快照去覆盖事件。

这里绝不调用 provider，也绝不调用工具 handler：重放只读不写。
一旦重放开始执行有副作用的东西，"恢复"就变成了"再跑一遍"，那是另一件事（也更危险）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from . import artifacts
from .artifacts import ReplayDivergence
from .execution.identity import CallIdentity, protocol_version
from .fsm import EventKind, Phase, StepEvent, StepState, apply
from .store import EventRow, Store


@dataclass(frozen=True, slots=True)
class ReplayReport:
    task_id: str
    state: StepState
    history: list[dict[str, Any]]
    # 事件本身也带出去：恢复时要靠它找到"最后一条 tool_call"和"最后一条 llm_response"，
    # dry-run 也要靠它列清单。再查一次库只会多一次可能不一致的读。
    events: list[EventRow]
    llm_requests: int
    tool_calls: int
    cache_hits: int
    snapshot_seq: int | None
    snapshot_checked: bool
    protocol_version: int = 1

    @property
    def last_seq(self) -> int:
        return self.events[-1].seq if self.events else 0

    @property
    def event_count(self) -> int:
        return len(self.events)

    @property
    def cache_hit_rate(self) -> float:
        """replay 模式下这个值必须是 1.0。返回比例而不是"命中数"，
        是为了让断言写成 `== 1.0` 而不是 `== 总数`（后者容易被算错）。"""
        expected = self.llm_requests + self.tool_calls
        return 1.0 if expected == 0 else self.cache_hits / expected


async def replay(
    store: Store, task_id: str, *, goal: str, budget_tokens: int | None
) -> ReplayReport:
    """把 task 的事件流重放到内存里。

    调用方拿到的是"假设进程此刻刚醒过来"的状态：state、history、最后一条 seq。
    之后继续往前跑，就是真正的新事件了。
    """
    task = await store.get_task(task_id)
    version = protocol_version(task.spec or {}) if task is not None else 1
    events = await store.list_events(task_id)
    if not events:
        raise ReplayDivergence(f"任务 {task_id} 没有任何事件，无从恢复")

    state = StepState(budget_tokens=budget_tokens or 0)
    history: list[dict[str, Any]] = [{"role": "user", "content": goal}]
    llm_requests = 0
    tool_calls = 0
    cache_hits = 0
    last_tool: EventRow | None = None
    last_response: EventRow | None = None
    last_request: EventRow | None = None
    approval_request: EventRow | None = None
    approval_granted = False
    result_recorded = False
    operations: dict[str, str] = {}

    snapshot = await store.latest_snapshot(task_id)
    snapshot_seq = None if snapshot is None else snapshot[0]
    state_at_snapshot: dict[str, Any] | None = None

    for expected_seq, event in enumerate(events, start=1):
        if event.seq != expected_seq:
            # 少一条事件，后面的"重放"就只是在猜。宁可拒绝恢复，也不要给一个看起来
            # 成功的、其实缺了一段的执行。
            raise ReplayDivergence(
                f"事件 seq 不连续：期望 {expected_seq}，实际 {event.seq}"
                f"（共 {len(events)} 条；seq 有洞说明日志被删过或写过非事务路径）"
            )
        if (
            version == 1
            and "call_id" in event.payload
            and event.kind
            in (
                EventKind.APPROVAL_REQUEST,
                EventKind.APPROVAL_DECISION,
                EventKind.TOOL_CALL,
                EventKind.TOOL_RESULT,
            )
        ):
            raise ReplayDivergence(f"第 {event.seq} 条事件的调用身份与任务协议版本不一致")

        match event.kind:
            case EventKind.PHASE_ENTER if event.payload.get("phase") == Phase.PLAN.value:
                last_response = last_request = approval_request = None
                approval_granted = result_recorded = False
                if version == 2:
                    last_tool = None
            case EventKind.LLM_REQUEST:
                payload = event.payload
                cached = await _require_artifact(
                    store, payload.get("messages_ref"), event, "请求体"
                )
                recomputed = artifacts.llm_idem_key(
                    str(payload.get("model")), dict(payload.get("params") or {}), cached["messages"]
                )
                _check_idem(event, recomputed, "llm_request")
                if version == 2 and (
                    not isinstance(cached, dict)
                    or cached.get("model") != payload.get("model")
                    or cached.get("params") != payload.get("params")
                    or cached["messages"][1:] != history
                ):
                    raise ReplayDivergence(f"第 {event.seq} 条模型请求与历史对话不一致")
                last_request = event
                llm_requests += 1
                cache_hits += 1
            case EventKind.LLM_RESPONSE:
                # 响应体也校验，但不计入命中率：命中率衡量的是"决策能不能复用缓存"，
                # 分母是 llm_request + tool_call，把响应/结果也算进去会得到 >1 的怪数。
                response = await _require_artifact(
                    store, event.payload.get("response_ref"), event, "响应体"
                )
                if version == 2 and (
                    last_request is None
                    or last_response is not None
                    or last_request.idem_key != event.idem_key
                    or artifacts.content_hash(response)
                    != artifacts.content_hash(
                        {key: val for key, val in event.payload.items() if key != "response_ref"}
                    )
                ):
                    raise ReplayDivergence(f"第 {event.seq} 条模型响应与已保存的请求或响应体不一致")
                last_response = event
            case EventKind.APPROVAL_REQUEST if version == 2:
                _v2_call(event, task_id, last_response)
                approval_request = event
            case EventKind.APPROVAL_DECISION if version == 2:
                if (
                    approval_request is None
                    or event.payload.get("approval_id")
                    != approval_request.payload.get("approval_id")
                    or event.payload.get("tool") != approval_request.payload.get("tool")
                    or event.payload.get("risk") != approval_request.payload.get("risk")
                    or CallIdentity.from_payload(event.payload)
                    != CallIdentity.from_payload(approval_request.payload)
                    or type(event.payload.get("approved")) is not bool
                ):
                    raise ReplayDivergence(f"第 {event.seq} 条审批决定与原请求不一致")
                approval_granted = event.payload["approved"]
            case EventKind.TOOL_CALL:
                if version == 2:
                    identity = _v2_call(event, task_id, last_response)
                    if last_tool is not None:
                        raise ReplayDivergence(f"第 {event.seq} 条记录重复发起同一模型响应的调用")
                    if approval_request is not None and (
                        not approval_granted
                        or identity != CallIdentity.from_payload(approval_request.payload)
                    ):
                        raise ReplayDivergence(f"第 {event.seq} 条调用与已批准的工具契约不一致")
                    if (
                        operations.setdefault(identity.effect_key, identity.fingerprint)
                        != identity.fingerprint
                    ):
                        raise ReplayDivergence(f"第 {event.seq} 条调用重复使用有冲突的业务键")
                    recomputed = identity.effect_key
                else:
                    recomputed = artifacts.tool_idem_key(
                        str(event.payload.get("tool")), dict(event.payload.get("args") or {})
                    )
                _check_idem(event, recomputed, "tool_call")
                last_tool = event
                tool_calls += 1
                cache_hits += 1
            case EventKind.TOOL_RESULT:
                result = await _require_artifact(
                    store, event.payload.get("result_ref"), event, "工具结果"
                )
                if last_tool is None:
                    raise ReplayDivergence("tool_result 前面没有对应的 tool_call：对话历史无法重建")
                name = str(last_tool.payload["tool"])
                args = dict(last_tool.payload.get("args") or {})
                if version == 2:
                    identity = CallIdentity.from_payload(last_tool.payload)
                    if (
                        result_recorded
                        or CallIdentity.from_payload(event.payload) != identity
                        or event.payload.get("tool") != name
                        or not isinstance(result, dict)
                        or "result" not in result
                        or artifacts.content_hash(event.payload.get("result"))
                        != artifacts.content_hash(result["result"])
                    ):
                        raise ReplayDivergence(f"第 {event.seq} 条工具结果与原调用不一致")
                    _check_idem(event, identity.effect_key, "tool_result")
                    result_recorded = True
                    result = result["result"]
                    call_id = identity.call_id
                else:
                    call_id = artifacts.tool_call_id(artifacts.tool_idem_key(name, args))
                append_tool_history(history, name, args, result, call_id)
            case _:
                pass

        state = apply(state, StepEvent(event.kind, event.payload))
        if snapshot_seq is not None and event.seq == snapshot_seq:
            state_at_snapshot = state.as_dict()

    snapshot_checked = False
    if snapshot is not None:
        stored = snapshot[1].get("state")
        if state_at_snapshot is None:
            raise ReplayDivergence(f"快照 @seq {snapshot_seq} 超过了事件总数 {len(events)}")
        if stored != state_at_snapshot:
            raise ReplayDivergence(
                f"快照 @seq {snapshot_seq} 与事件重放结果不一致："
                f"事件说 {state_at_snapshot}，快照说 {stored}。以事件为准"
            )
        snapshot_checked = True

    return ReplayReport(
        task_id=task_id,
        state=state,
        history=history,
        events=events,
        llm_requests=llm_requests,
        tool_calls=tool_calls,
        cache_hits=cache_hits,
        snapshot_seq=snapshot_seq,
        snapshot_checked=snapshot_checked,
        protocol_version=version,
    )


def _v2_call(event: EventRow, task_id: str, response: EventRow | None) -> CallIdentity:
    payload = event.payload
    name, args = payload.get("tool"), payload.get("args")
    if (
        response is None
        or response.payload.get("stop_reason") != "tool_call"
        or not isinstance(name, str)
        or not isinstance(args, dict)
        or response.payload.get("tool_name") != name
        or artifacts.content_hash(response.payload.get("tool_args")) != artifacts.content_hash(args)
    ):
        raise ReplayDivergence(f"第 {event.seq} 条 {event.kind.value} 与当前模型响应不一致")
    identity = CallIdentity.from_payload(payload)
    identity.verify(task_id, response.seq, name, args)
    return identity


def append_tool_history(
    history: list[dict[str, Any]], name: str, args: dict[str, Any], result: Any, call_id: str
) -> None:
    """重建 history 的规则必须与 runtime 写的时候**逐字一致**。

    差一个字符，下一次 llm_request 的 idem_key 就变了，缓存不再命中——
    这就是为什么"恢复后还能不能续上"本质上取决于这里而不是 provider。
    """
    history.append(
        {
            "role": "assistant",
            "content": f"调用工具 {name}，参数 {artifacts.canonical_json(args)}",
            "tool_calls": [
                {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": name, "arguments": artifacts.canonical_json(args)},
                }
            ],
        }
    )
    history.append(
        {"role": "tool", "tool_call_id": call_id, "content": artifacts.canonical_json(result)}
    )


def _check_idem(event: EventRow, recomputed: str, what: str) -> None:
    if event.idem_key is None:
        raise ReplayDivergence(f"第 {event.seq} 条 {what} 没有 idem_key，无法验证缓存命中")
    if recomputed != event.idem_key:
        raise ReplayDivergence(
            f"第 {event.seq} 条 {what} 的 idem_key 对不上："
            f"重算得到 {recomputed}，库里是 {event.idem_key}"
            "（说明有未固定的输入——温度/模型名/工具 schema 变了）"
        )


async def _require_artifact(store: Store, ref: Any, event: EventRow, what: str) -> Any:
    if not isinstance(ref, str):
        raise ReplayDivergence(f"第 {event.seq} 条 {event.kind.value} 缺少 artifact 引用")
    payload = await store.get_artifact(ref)
    if payload is None:
        raise ReplayDivergence(
            f"第 {event.seq} 条 {event.kind.value} 的{what}在缓存里找不到（ref={ref}）。"
            "replay 模式不允许重跑，只能失败"
        )
    actual = artifacts.content_hash(payload)
    if actual != ref:
        raise ReplayDivergence(
            f"第 {event.seq} 条 {event.kind.value} 的{what}内容与引用不符："
            f"ref={ref}，实际 hash={actual}"
        )
    return payload


__all__ = ["ReplayReport", "replay"]
