"""runtime.py — 一次任务执行的唯一入口。

这里做三件事：驱动 PLAN→APPROVE→ACT→OBSERVE→VERIFY 循环、把每一步写成事件、
在固定锚点存快照。所有状态变化都走 fsm.apply()，运行时自己不算状态——它只负责
"按顺序发事件"，因为事件才是唯一真相。

刻意不做的事：不重试 provider（重试策略会在事件里留下"试了几次"的坑，M2 再谈）、
不并发跑工具、不做审批（M3）。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import yaml

from . import artifacts
from .fsm import (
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
)
from .llm.provider import LlmRequest, LlmResponse, Provider, ProviderError
from .obs import log
from .store import Store
from .tools.builtin import register_builtin_tools
from .tools.registry import UnknownTool, get

DEFAULT_PARAMS: Final[dict[str, Any]] = {"temperature": 0.0}
DEFAULT_BUDGET_TOKENS: Final[int] = 20000
DEFAULT_MAX_STEPS: Final[int] = 20
DEFAULT_TOOLS: Final[tuple[str, ...]] = ("echo", "add")

SYSTEM_PROMPT: Final[str] = (
    "你在一个受控执行框架里完成研发任务。每一步只能做一件事："
    "要么请求调用一个工具，要么给出最终答复。禁止编造工具结果。"
)


class ApprovalRequired(RuntimeError):
    """工具风险等级高于 low，但没有可用的审批通道。

    M1 没有审批表写入路径，所以这里必须失败。硬闯会让"没人批准就执行了中风险工具"
    变成一个只有日志里才看得见的默认行为，而那正是要防的事。
    """


@dataclass(frozen=True, slots=True)
class TaskSpec:
    """evals/tasks/*.yaml 的加载结果。字段少是故意的：任务描述越自由，越难重放。"""

    id: str
    goal: str
    budget_tokens: int = DEFAULT_BUDGET_TOKENS
    max_steps: int = DEFAULT_MAX_STEPS
    tools: tuple[str, ...] = DEFAULT_TOOLS

    @classmethod
    def from_yaml(cls, path: Path) -> TaskSpec:
        raw: Any = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError(f"{path}: 顶层必须是映射，收到 {type(raw).__name__}")
        for key in ("id", "goal"):
            if not isinstance(raw.get(key), str) or not raw[key].strip():
                raise ValueError(f"{path}: 缺少非空字符串字段 {key!r}")
        tools = raw.get("tools", list(DEFAULT_TOOLS))
        if not isinstance(tools, list) or not all(isinstance(t, str) for t in tools):
            raise ValueError(f"{path}: tools 必须是字符串数组")
        return cls(
            id=str(raw["id"]),
            goal=str(raw["goal"]),
            budget_tokens=int(raw.get("budget_tokens", DEFAULT_BUDGET_TOKENS)),
            max_steps=int(raw.get("max_steps", DEFAULT_MAX_STEPS)),
            tools=tuple(tools),
        )


@dataclass(frozen=True, slots=True)
class RunResult:
    task_id: str
    status: TaskStatus
    events: int
    step_no: int
    tool_calls: int
    tokens_used: int
    answer: str = ""


class Runtime:
    def __init__(
        self,
        store: Store,
        provider: Provider,
        spec: TaskSpec,
        *,
        model: str,
        params: dict[str, Any] | None = None,
    ) -> None:
        register_builtin_tools()
        self._store = store
        self._provider = provider
        self._spec = spec
        self._model = model
        self._params = dict(DEFAULT_PARAMS if params is None else params)
        self._state = StepState(budget_tokens=spec.budget_tokens)
        self._history: list[dict[str, Any]] = [{"role": "user", "content": spec.goal}]
        self._task_id: str = ""
        self._last_seq: int = 0
        self._answer: str = ""

    # ---------------------------------------------------------------- 公开入口
    async def run(self) -> RunResult:
        task = await self._store.create_task(self._spec.goal, self._spec.budget_tokens)
        self._task_id = task.id
        log("task.created", task_id=task.id, spec=self._spec.id)

        try:
            await self._loop()
        except ApprovalRequired as exc:
            await self._record_error("ApprovalRequired", exc)
        except (ProviderError, UnknownTool, ValueError, IllegalTransition) as exc:
            # 已知的失败类型：记 error 事件、任务落 failed，不吞掉、不重试。
            await self._record_error(type(exc).__name__, exc)
        except BaseException as exc:
            await self._record_error(type(exc).__name__, exc)
            raise

        events = await self._store.last_seq(self._task_id)
        log("task.finished", task_id=self._task_id, status=self._state.status.value, events=events)
        return RunResult(
            task_id=self._task_id,
            status=self._state.status,
            events=events,
            step_no=self._state.step_no,
            tool_calls=self._state.tool_calls,
            tokens_used=self._state.tokens_used,
            answer=self._answer,
        )

    # ------------------------------------------------------------------ 主循环
    async def _loop(self) -> None:
        while True:
            # 用 _is_terminal() 而不是直接读属性：mypy 认为"方法调用不会改状态"，
            # 循环入口的窄化会一直带到这里，把预算超限的 return 判成不可达。
            if _is_terminal(self._state):
                return
            await self._emit(EventKind.PHASE_ENTER, {"phase": Phase.PLAN.value})
            response = await self._plan()
            if _is_terminal(self._state):
                # 预算在 apply(llm_response) 里被判定超限，已直接终态。不再发后续事件：
                # "超预算"不是一次失败的调用，而是一次被拒绝继续的调用。
                return

            if response.stop_reason == "final":
                self._answer = response.text
                await self._emit(EventKind.PHASE_ENTER, {"phase": Phase.VERIFY.value})
                await self._emit(EventKind.NOTE, {"decision": VERIFY_DONE, "answer": response.text})
                return
            if response.stop_reason != "tool_call":
                raise ProviderError(f"未知 stop_reason: {response.stop_reason!r}")
            await self._execute(response)

    async def _plan(self) -> LlmResponse:
        messages = self._build_messages()
        request = LlmRequest(model=self._model, params=dict(self._params), messages=messages)
        idem_key = artifacts.llm_idem_key(request.model, request.params, messages)

        # messages 只进 artifact，不进事件 payload：payload 是要被人肉读的，
        # 一条完整对话内联进去会让 inspect 直接不可读（且会顺带把 prompt 里的
        # 敏感内容复制到第二个地方）。
        request_ref = await self._store.put_artifact(
            "llm_request",
            {"model": request.model, "params": request.params, "messages": messages},
        )
        await self._emit(
            EventKind.LLM_REQUEST,
            {
                "model": request.model,
                "params": request.params,
                "messages_ref": request_ref,
                "messages_len": len(messages),
            },
            idem_key=idem_key,
        )

        response = await self._provider.complete(request)
        response_ref = await self._store.put_artifact("llm_response", _response_payload(response))
        await self._emit(
            EventKind.LLM_RESPONSE,
            {
                "stop_reason": response.stop_reason,
                "text": response.text,
                "tool_name": response.tool_name,
                "tool_args": response.tool_args,
                "tokens_in": response.tokens_in,
                "tokens_out": response.tokens_out,
                "response_ref": response_ref,
            },
            idem_key=idem_key,
        )
        await self._snapshot("plan_exit")
        return response

    async def _execute(self, response: LlmResponse) -> None:
        name = response.tool_name
        if name is None:
            raise ProviderError("stop_reason=tool_call 但没有 tool_name")
        if name not in self._spec.tools:
            raise UnknownTool(
                f"模型请求了未授权的工具 {name!r}（本任务允许：{list(self._spec.tools)}）"
            )
        tool = get(name)
        if tool.risk != "low":
            raise ApprovalRequired(f"工具 {name} 的风险等级是 {tool.risk}，审批通道在 M3 才可用")

        args = dict(response.tool_args)
        tool_key = artifacts.tool_idem_key(tool.name, args)

        await self._emit(EventKind.PHASE_ENTER, {"phase": Phase.APPROVE.value})
        await self._emit(EventKind.PHASE_ENTER, {"phase": Phase.ACT.value})
        await self._emit(EventKind.TOOL_CALL, {"tool": tool.name, "args": args}, idem_key=tool_key)

        result: Any = tool.handler(args)
        result_ref = await self._store.put_artifact("tool_result", result)
        # 结果同时内联一份：它通常很小，内联能让 inspect 一步看懂"到底算出了什么"，
        # 而 result_ref 保证重放时比对的是同一份内容。
        await self._emit(
            EventKind.TOOL_RESULT,
            {"tool": tool.name, "ok": True, "result": result, "result_ref": result_ref},
            idem_key=tool_key,
        )
        self._history.append(
            {
                "role": "assistant",
                "content": f"调用工具 {tool.name}，参数 {artifacts.canonical_json(args)}",
            }
        )
        self._history.append({"role": "tool", "content": artifacts.canonical_json(result)})

        await self._emit(EventKind.PHASE_ENTER, {"phase": Phase.OBSERVE.value})
        await self._snapshot("observe_exit")
        await self._emit(EventKind.PHASE_ENTER, {"phase": Phase.VERIFY.value})

        # M1 的核验规则只有一条：工具没抛异常、且步数还有余量，就继续规划。
        # 这不是"智能核验"，但它是可解释的，而且能证明 VERIFY 这一环不是摆设。
        if self._state.step_no < self._spec.max_steps:
            await self._emit(
                EventKind.NOTE,
                {"decision": VERIFY_RETRY, "tool": tool.name, "reason": "step_ok"},
            )
        else:
            await self._emit(
                EventKind.NOTE,
                {"decision": VERIFY_GIVE_UP, "tool": tool.name, "reason": "max_steps_reached"},
            )

    # -------------------------------------------------------------------- 基础
    def _build_messages(self) -> list[dict[str, Any]]:
        manifest = "；".join(
            f"{tool.name}({artifacts.canonical_json(tool.params_schema.get('properties', {}))})"
            for tool in (get(n) for n in sorted(self._spec.tools))
        )
        system = f"{SYSTEM_PROMPT}可用工具：{manifest}。"
        return [{"role": "system", "content": system}, *self._history]

    async def _emit(
        self, kind: EventKind, payload: dict[str, Any], *, idem_key: str | None = None
    ) -> int:
        """追加事件并推进状态。

        顺序不能反：先落库再 apply，意味着"库里的事件"严格领先于"内存里的状态"。
        反过来的话，进程在两者之间挂掉会留下"状态改了但事件没写"的幽灵。
        """
        seq = await self._store.append_event(self._task_id, kind, payload, idem_key)
        self._state = apply(self._state, StepEvent(kind, payload))
        self._last_seq = seq
        await self._store.set_status(self._task_id, self._state.status)
        log(
            "event",
            task_id=self._task_id,
            seq=seq,
            kind=kind.value,
            status=self._state.status.value,
        )
        return seq

    async def _snapshot(self, anchor: str) -> None:
        await self._store.save_snapshot(
            self._task_id,
            self._last_seq,
            {"anchor": anchor, "state": self._state.as_dict()},
        )

    async def _record_error(self, error_type: str, exc: BaseException) -> None:
        if self._state.is_terminal:
            log("error.ignored", task_id=self._task_id, type=error_type, message=str(exc))
            return
        try:
            await self._emit(EventKind.ERROR, {"type": error_type, "message": str(exc)})
        except IllegalTransition as nested:
            # 连 error 事件都发不出去（例如状态停在 waiting_approval）：只能落日志，
            # 但必须让调用方知道任务没有干净地结束。
            log("error.unrecorded", task_id=self._task_id, type=error_type, message=str(nested))


def _is_terminal(state: StepState) -> bool:
    return state.is_terminal


def _response_payload(response: LlmResponse) -> dict[str, Any]:
    return {
        "stop_reason": response.stop_reason,
        "text": response.text,
        "tool_name": response.tool_name,
        "tool_args": response.tool_args,
        "tokens_in": response.tokens_in,
        "tokens_out": response.tokens_out,
    }


__all__ = ["ApprovalRequired", "RunResult", "Runtime", "TaskSpec"]
