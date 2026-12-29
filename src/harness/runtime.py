"""runtime.py — 一次任务执行的唯一入口（首次运行与崩溃恢复共用）。

这里做四件事：

1. 驱动 PLAN→APPROVE→ACT→OBSERVE→VERIFY 循环，把每一步写成事件；
2. 在固定锚点存快照（PLAN 出口与 OBSERVE 出口）；
3. 工具执行前后各写一次 `effects`（intent / applied），让"做了一半"可被查出；
4. 中高风险工具在 ACT 前落一条待审批并停在 waiting_approval，把控制权交还给人；
   审批通过后从同一条事件日志继续，不重跑已经生效的副作用。

状态永远只由 `fsm.apply()` 算，运行时自己不算状态——它只负责按顺序发事件，
因为事件才是唯一真相。

刻意不做的事：不重试 provider（重试会在事件里留下"试了几次"的歧义）、
不并发跑工具、不等审批（waiting_approval 是持久状态，等下去会把事件循环和
"进程可以随时退出"这两条都破坏掉）。
"""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

import yaml
from psycopg import DataError

from . import artifacts
from .artifacts import ReplayDivergence
from .execution.identity import CURRENT_PROTOCOL_VERSION, CallIdentity, protocol_version
from .fsm import (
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
)
from .llm.provider import LlmRequest, LlmResponse, Provider, ProviderError
from .obs import log
from .replay import ReplayReport, append_tool_history, replay
from .store import ApprovalRequestWrite, ApprovalRow, EffectRow, EventRow, Store, TaskConflict
from .tools.builtin import register_builtin_tools
from .tools.registry import Tool, UnknownTool, get
from .tools.sandbox import register_sandbox_tools

DEFAULT_PARAMS: Final[dict[str, Any]] = {"temperature": 0.0}
DEFAULT_BUDGET_TOKENS: Final[int] = 20000
DEFAULT_MAX_STEPS: Final[int] = 20
DEFAULT_TOOLS: Final[tuple[str, ...]] = ("echo", "add")

# 24 小时是给人留的响应窗口：太短会让"过一夜再来批"变成失败，太长则让一条
# 早已没人记得的审批仍然能被执行。过期只拒绝新的决定，不改写已有历史。
APPROVAL_TTL: Final[timedelta] = timedelta(hours=24)
# 工具执行的硬上限。工具自己也可能有超时（沙箱就有），这里是最后一道：
# 没有它，一个卡住的工具会把整个任务挂到天荒地老，且事件日志里什么都不留。
# 允许用环境变量压低：故障注入要能在 100ms 量级上测这条路径，而不是等 60 秒。
DEFAULT_TOOL_TIMEOUT_S: Final[float] = 60.0

# resume_ms 的计时起点。放在模块级而不是函数里，是因为要覆盖"进程启动 →
# 导入 → 连库 → 重放 → 打出第一条新事件"这整段——只测重放会漏掉最慢的那部分。
PROCESS_START: Final[float] = time.perf_counter()

SYSTEM_PROMPT: Final[str] = (
    "你在一个受控执行框架里完成研发任务。每一步只能做一件事："
    "要么请求调用一个工具，要么给出最终答复。禁止编造工具结果。"
)


class ToolFailed(RuntimeError):
    """工具执行失败（抛异常或超时）。由运行时落成 error 事件，不向调用方抛。"""


class ResumeError(RuntimeError):
    """任务不可恢复：不存在、已终态、或事件日志不足以重建状态。"""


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

    @classmethod
    def from_stored(cls, raw: dict[str, Any]) -> TaskSpec | None:
        """从 `tasks.spec` 还原。字段不全就返回 None，让调用方显式退回到兜底值，
        而不是悄悄跑一个 tools 列表为空的等价任务。"""
        try:
            return cls(
                id=str(raw["id"]),
                goal=str(raw["goal"]),
                budget_tokens=int(raw["budget_tokens"]),
                max_steps=int(raw["max_steps"]),
                tools=tuple(str(tool) for tool in raw["tools"]),
            )
        except (KeyError, TypeError, ValueError):
            return None

    def as_dict(self) -> dict[str, Any]:
        """落到 `tasks.spec` 的那一份。恢复时要靠它重建等价的 llm_request。"""
        return {
            "id": self.id,
            "goal": self.goal,
            "tools": list(self.tools),
            "max_steps": self.max_steps,
            "budget_tokens": self.budget_tokens,
        }


@dataclass(frozen=True, slots=True)
class RunResult:
    task_id: str
    status: TaskStatus
    events: int
    step_no: int
    tool_calls: int
    tokens_used: int
    answer: str = ""
    # 只有 resume 才有值：从进程启动到第一条新事件的毫秒数。
    resume_ms: float | None = None
    replayed: int = 0
    cache_hit_rate: float | None = None


class Runtime:
    def __init__(
        self,
        store: Store,
        provider: Provider,
        spec: TaskSpec,
        *,
        model: str,
        params: dict[str, Any] | None = None,
        provider_opts: dict[str, Any] | None = None,
        registry: Mapping[str, Tool] | None = None,
    ) -> None:
        register_builtin_tools()
        # 沙箱工具只有在任务白名单里出现时才可能被调用；注册它不等于放开执行，
        # 而且 run_python 是 high 风险，必然先停在 waiting_approval。
        register_sandbox_tools()
        self._registry = None if registry is None else dict(registry)
        self._store = store
        self._provider = provider
        self._spec = spec
        self._model = model
        self._params = dict(DEFAULT_PARAMS if params is None else params)
        # provider 的"剧本"也是这次运行的输入之一（mock 用哪套脚本），
        # 不落进 spec 的话，resume 会用一个不同的 provider 去续同一条历史。
        self._provider_opts = dict(provider_opts or {})
        self._state = StepState(budget_tokens=spec.budget_tokens)
        self._history: list[dict[str, Any]] = [{"role": "user", "content": spec.goal}]
        self._task_id: str = ""
        self._last_seq: int = 0
        self._answer: str = ""
        self._report: ReplayReport | None = None
        self._resume_ms: float | None = None
        self._measure_resume: bool = False
        self._protocol_version = CURRENT_PROTOCOL_VERSION
        self._response_seq = 0
        self._operations: dict[str, str] = {}
        self._write_scopes: set[tuple[str, str]] = set()

    # ---------------------------------------------------------------- 公开入口
    async def run(self) -> RunResult:
        task = await self._store.create_task(
            self._spec.goal,
            self._spec.budget_tokens,
            spec={
                **self._spec.as_dict(),
                "protocol_version": self._protocol_version,
                "provider": self._provider.name,
                "provider_opts": self._provider_opts,
                "model": self._model,
                "params": self._params,
            },
        )
        self._task_id = task.id
        log("task.created", task_id=task.id, spec=self._spec.id)

        async with self._store.task_guard(task.id):
            await self._drive()
            return self._result()

    async def resume(self, task_id: str, *, assume_applied: bool = False) -> RunResult:
        async with self._store.task_guard(task_id):
            return await self._resume_locked(task_id, assume_applied=assume_applied)

    async def _resume_locked(self, task_id: str, *, assume_applied: bool) -> RunResult:
        """从事件日志恢复并继续跑。

        v2 对未确认的写入等待核对。只有 v1 支持 assume_applied。
        """
        task = await self._store.get_task(task_id)
        if task is None:
            raise ResumeError(f"没有这个任务：{task_id}")
        if task.status in TERMINAL_STATUSES:
            raise ResumeError(f"任务 {task_id} 已经是终态 {task.status.value}，不需要恢复")
        self._protocol_version = protocol_version(task.spec or {})
        if self._protocol_version == 2 and assume_applied:
            raise ResumeError("v2 任务不能使用 --assume-applied，请使用 harness reconcile 核对回执")

        stored = TaskSpec.from_stored(task.spec or {})
        if stored is not None:
            # 恢复时以库里那份输入为准：拿 yaml 重跑一遍会得到不同的 llm_request，
            # 幂等键随之改变，缓存必然不命中。
            self._spec = stored
        report = await replay(
            self._store,
            task_id,
            goal=task.goal,
            budget_tokens=task.budget_tokens or self._spec.budget_tokens,
        )
        self._task_id = task_id
        self._state = report.state
        self._history = list(report.history)
        self._last_seq = report.last_seq
        self._report = report
        if self._protocol_version == 2:
            for event in report.events:
                if event.kind is EventKind.TOOL_CALL:
                    self._remember_operation(
                        str(event.payload["tool"]), CallIdentity.from_payload(event.payload)
                    )
        self._measure_resume = True
        log(
            "task.resumed",
            task_id=task_id,
            replayed=report.event_count,
            cache_hit_rate=report.cache_hit_rate,
            snapshot_seq=report.snapshot_seq,
            phase=report.state.phase.value if report.state.phase else "none",
        )

        try:
            if self._state.status is TaskStatus.WAITING_APPROVAL:
                # 审批没被决定时绝不在这里等：等下去会让"人可以下班、进程可以退出"
                # 这条承诺失效。直接返回 waiting_approval，由下一次 resume 推进。
                await self._settle_approval()
                # 被拒绝时 _settle_approval 已经把任务落成 failed；仍 pending 时状态不变。
                # 两者都不该继续调模型，只有 approved 才会回到 running。
                if self._state.status in (
                    TaskStatus.WAITING_APPROVAL,
                    TaskStatus.FAILED,
                ):
                    return self._result()
            else:
                await self._settle_interrupted(assume_applied)
            await self._drive()
        except ResumeError:
            raise
        except (ProviderError, UnknownTool, ValueError, IllegalTransition, ToolFailed) as exc:
            await self._record_error(type(exc).__name__, exc)
        except ReplayDivergence as exc:
            await self._record_error("ReplayDivergence", exc)
        return self._result()

    # ------------------------------------------------------------------ 主循环
    async def _drive(self) -> None:
        """首次运行与恢复共用。两者唯一的差别是"要不要先发一条 phase_enter(plan)"：
        首次运行从 created 进来要发；恢复时状态已经停在 PLAN 里就不能再发一次
        （PLAN→PLAN 是非法转移）。"""
        try:
            await self._loop()
        except (ProviderError, UnknownTool, ValueError, IllegalTransition, ToolFailed) as exc:
            # 已知的失败类型：记 error 事件、任务落 failed，不吞掉、不重试。
            await self._record_error(type(exc).__name__, exc)
        except TaskConflict:
            raise
        except asyncio.CancelledError as exc:
            # Do not bury a potentially live worker behind a terminal failure.
            if self._protocol_version == 1 or self._state.phase is not Phase.ACT:
                await self._record_error(type(exc).__name__, exc)
            raise
        except BaseException as exc:
            await self._record_error(type(exc).__name__, exc)
            raise

    async def _loop(self) -> None:
        while True:
            # 用 _is_terminal() 而不是直接读属性：mypy 认为"方法调用不会改状态"，
            # 循环入口的窄化会一直带到这里，把预算超限的 return 判成不可达。
            if _is_terminal(self._state):
                return
            if self._state.status in (
                TaskStatus.WAITING_APPROVAL,
                TaskStatus.WAITING_RECONCILIATION,
            ):
                # 状态已持久化，人可以在进程退出后再做决定。
                return
            if self._state.status is TaskStatus.CREATED or self._state.phase is not Phase.PLAN:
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
        schemas = {
            tool.name: {
                "name": tool.name,
                "description": tool.description,
                "parameters": tool.params_schema,
            }
            for tool in (get(name, self._registry) for name in self._spec.tools)
        }
        request = LlmRequest(
            model=self._model, params=dict(self._params), messages=messages, tool_schemas=schemas
        )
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
        response_payload = _response_payload(response)
        response_ref = await self._store.put_artifact("llm_response", response_payload)
        # 事件 payload 与 artifact 用同一份字段：评估脚本读事件就够了，
        # 不必再去 artifacts 里捞一次；两者不一致时以 artifact 为准（它才是重放依据）。
        event_payload = {k: v for k, v in response_payload.items()}
        event_payload["response_ref"] = response_ref
        self._response_seq = await self._emit(
            EventKind.LLM_RESPONSE, event_payload, idem_key=idem_key
        )
        await self._snapshot("plan_exit")
        return response

    async def _execute(self, response: LlmResponse) -> None:
        name = response.tool_name
        if name is None:
            raise ProviderError("stop_reason=tool_call 但没有 tool_name")
        tool = self._allowed_tool(name)
        args = dict(response.tool_args)
        identity = self._identify(tool, args)
        needs_confirmation = (
            identity is not None
            and identity.operation_source == "runtime"
            and (tool.name, identity.resource_scope) in self._write_scopes
        )

        if self._state.phase is Phase.PLAN:
            await self._emit(EventKind.PHASE_ENTER, {"phase": Phase.APPROVE.value})
        if tool.risk != "low" or needs_confirmation:
            if self._state.phase is Phase.ACT:
                raise ResumeError(f"工具 {tool.name} 现在需要审批，请重新审核后发起调用")
            await self._request_approval(tool, args, identity)
            return
        await self._call_tool(tool, args, identity)

    def _allowed_tool(self, name: str) -> Tool:
        if name not in self._spec.tools:
            raise UnknownTool(f"工具 {name!r} 不在本任务白名单 {list(self._spec.tools)} 里")
        return get(name, self._registry)

    def _identify(self, tool: Tool, args: dict[str, Any]) -> CallIdentity | None:
        if self._protocol_version == 1:
            return None
        if self._response_seq <= 0:
            raise ReplayDivergence("工具调用缺少已持久化的模型响应序号")
        identity = CallIdentity.create(self._task_id, self._response_seq, tool, args)
        previous = self._operations.get(identity.effect_key)
        if previous is not None and previous != identity.fingerprint:
            raise ValueError(f"工具 {tool.name} 在同一业务键下提交了不同的调用内容")
        return identity

    def _remember_operation(self, name: str, identity: CallIdentity) -> None:
        if identity.operation_id is not None:
            self._operations[identity.effect_key] = identity.fingerprint
            self._write_scopes.add((name, identity.resource_scope))

    def _check_contract(self, tool: Tool, args: dict[str, Any], identity: CallIdentity) -> None:
        try:
            current = CallIdentity.create(self._task_id, identity.response_seq, tool, args)
        except ValueError as exc:
            raise ResumeError(f"工具 {tool.name} 的参数或契约已变更，请重新审核") from exc
        if current != identity:
            raise ResumeError(f"工具 {tool.name} 的参数或契约已变更，请重新审核")

    async def _call_tool(
        self, tool: Tool, args: dict[str, Any], identity: CallIdentity | None
    ) -> None:
        payload: dict[str, Any] = {"tool": tool.name, "args": args}
        if identity is None:
            tool_key = artifacts.tool_idem_key(tool.name, args)
        else:
            tool_key = identity.effect_key
            payload.update(identity.as_payload())
        if self._state.phase is not Phase.ACT:
            await self._emit(EventKind.PHASE_ENTER, {"phase": Phase.ACT.value})
        await self._emit(EventKind.TOOL_CALL, payload, idem_key=tool_key)
        if identity is not None:
            self._remember_operation(tool.name, identity)
        await self._apply_tool(tool, args, tool_key, identity=identity)

    async def _request_approval(
        self, tool: Tool, args: dict[str, Any], identity: CallIdentity | None
    ) -> None:
        """写 approval_request 事件与 approvals 行，然后停在 waiting_approval。

        先发事件再用它返回的 seq 落库：seq 是事件与审批行之间唯一的绑定关系，
        恢复时靠它判断"这条已决定的审批是不是最后一次请求"。
        """
        approval_id = str(uuid.uuid4())
        expires_at = datetime.now(UTC) + APPROVAL_TTL
        await self._emit(
            EventKind.APPROVAL_REQUEST,
            {
                "tool": tool.name,
                "args": args,
                "risk": tool.risk,
                "approval_id": approval_id,
                "expires_at": expires_at.isoformat(),
                **({} if identity is None else identity.as_payload()),
            },
            approval=ApprovalRequestWrite(
                approval_id=approval_id,
                tool=tool.name,
                args=args,
                risk=tool.risk,
                expires_at=expires_at,
            ),
        )
        log(
            "approval.requested",
            task_id=self._task_id,
            approval_id=approval_id,
            tool=tool.name,
            risk=tool.risk,
        )

    async def _settle_approval(self) -> None:
        """把 waiting_approval 上的审批决定落成事件，并执行/拒绝被批准的工具。

        必须校验 approval.seq 等于最后一条 approval_request 的 seq：否则一条很早
        以前批准过的旧行，可能在"新请求刚写进事件、审批行还没落库就崩了"时被误当成
        当前批准，等于用旧授权执行新参数。
        """
        approvals = await self._store.list_approvals(self._task_id)
        if not approvals:
            raise ResumeError(
                f"任务 {self._task_id} 停在 waiting_approval，但 approvals 表里没有记录"
            )
        approval = approvals[-1]
        request = self._last_event(EventKind.APPROVAL_REQUEST)
        if request is None or approval.seq != request.seq:
            raise ResumeError(
                f"任务 {self._task_id} 的最后一次审批请求与审批行对不上 "
                f"（approval seq={approval.seq}），拒绝用旧授权继续"
            )

        identity = None
        if self._protocol_version == 2:
            payload = request.payload
            if (
                approval.id != payload.get("approval_id")
                or approval.tool != payload.get("tool")
                or approval.risk != payload.get("risk")
                or artifacts.content_hash(approval.args)
                != artifacts.content_hash(payload.get("args"))
            ):
                raise ResumeError(f"审批 {approval.id} 的参数或身份与原请求不一致，请重新审核")
            identity = CallIdentity.from_payload(payload)
        if approval.status == "pending":
            log("approval.still_pending", task_id=self._task_id, approval_id=approval.id)
            return
        if approval.status == "rejected":
            await self._emit_approval_decision(approval, approved=False, identity=identity)
            await self._record_rejection(approval.tool, approval.decided_by)
            return
        if approval.status != "approved":
            raise ResumeError(f"审批 {approval.id} 的状态是 {approval.status}，无法继续")

        args = dict(approval.args)
        tool = self._approved_tool(approval.tool, args, identity)
        await self._emit_approval_decision(approval, approved=True, identity=identity)
        await self._call_tool(tool, args, identity)

    async def _record_rejection(self, tool: str, decided_by: Any) -> None:
        await self._emit(
            EventKind.ERROR,
            {
                "type": "ApprovalRejected",
                "message": f"工具 {tool} 的审批被 {decided_by or '未知用户'} 拒绝，任务终止",
            },
        )

    async def _emit_approval_decision(
        self, approval: ApprovalRow, *, approved: bool, identity: CallIdentity | None
    ) -> None:
        await self._emit(
            EventKind.APPROVAL_DECISION,
            {
                "approved": approved,
                "approval_id": approval.id,
                "tool": approval.tool,
                "risk": approval.risk,
                "decided_by": approval.decided_by,
                "decided_at": (
                    None if approval.decided_at is None else approval.decided_at.isoformat()
                ),
                **({} if identity is None else identity.as_payload()),
            },
        )

    def _approved_tool(
        self, name: str, args: dict[str, Any], identity: CallIdentity | None
    ) -> Tool:
        try:
            tool = self._allowed_tool(name)
        except UnknownTool as exc:
            if identity is None:
                raise
            raise ResumeError(f"已审批的工具 {name} 当前不可用，请重新审核") from exc
        if identity is not None:
            self._check_contract(tool, args, identity)
        return tool

    async def _apply_tool(
        self,
        tool: Tool | str,
        args: dict[str, Any],
        tool_key: str,
        *,
        identity: CallIdentity | None = None,
    ) -> None:
        """提交写入意图或消耗已批准的重试，然后执行工具。"""
        name = tool if isinstance(tool, str) else tool.name
        write = identity is not None and identity.side_effect == "write"
        version = 1
        existing = None
        if identity is not None:
            existing = await self._store.get_effect(self._task_id, tool_key)
        elif not await self._store.begin_effect(self._task_id, tool_key):
            existing = await self._store.get_effect(self._task_id, tool_key)
            if existing is None:
                raise ReplayDivergence(f"工具 {name} 的意图缺少对应台账")
        if existing is not None:
            if existing.applied_at is not None:
                log("tool.reused", task_id=self._task_id, tool=name, idem_key=tool_key)
                await self._emit_tool_result(
                    name,
                    args,
                    existing.result,
                    tool_key,
                    reused=True,
                    identity=identity,
                    reconciliation=existing.reconciliation,
                )
                await self._finish_step(name, VERIFY_RETRY, "effect_already_applied")
                return
            if identity is None:
                raise ReplayDivergence(
                    f"工具 {name} 的副作用 {tool_key[:12]}… 处于'不确定'状态，"
                    "请用 harness resume 处理（默认不重跑）"
                )
            if write and not existing.retry_authorized:
                await self._wait_for_reconciliation(
                    identity, tool_key, existing.version, "receipt_missing"
                )
                return

        if isinstance(tool, str):
            tool = self._approved_tool(name, args, identity)
        if identity is not None:
            self._check_contract(tool, args, identity)
            if existing is None and not await self._store.begin_effect(self._task_id, tool_key):
                raise TaskConflict(f"task {self._task_id}: effect intent appeared concurrently")
        if identity is not None and existing is not None:
            version = await self._store.claim_effect_retry(
                self._task_id,
                tool_key,
                expected_version=existing.version,
                requires_authorization=write,
            )
            await self._emit(
                EventKind.NOTE,
                {
                    "message": "工具重试已登记",
                    "effect_retry_started": {
                        "call_id": identity.call_id,
                        "operation_id": identity.operation_id,
                        "effect_version": version,
                    },
                },
                idem_key=tool_key,
            )
        if identity is not None:
            self._check_contract(tool, args, identity)

        try:
            timeout_s = _tool_timeout_s()
            async with asyncio.timeout(timeout_s):
                if identity is None:
                    result: Any = await asyncio.to_thread(tool.handler, args)
                else:
                    result = await asyncio.to_thread(
                        tool.invoke, args, operation_id=identity.operation_id
                    )
        except TimeoutError as exc:
            if identity is not None and write:
                await self._wait_for_reconciliation(identity, tool_key, version, "timeout")
                return
            raise ToolFailed(f"工具 {tool.name} 超过 {timeout_s:.2f}s 未返回") from exc
        except Exception as exc:
            if identity is not None and write:
                await self._wait_for_reconciliation(identity, tool_key, version, "handler_error")
                return
            raise ToolFailed(f"工具 {tool.name} 失败：{type(exc).__name__}: {exc}") from exc
        if identity is None:
            await self._store.finish_effect(self._task_id, tool_key, result)
        else:
            try:
                if write:
                    artifacts.canonical_json(result)
                await self._store.finish_effect(
                    self._task_id, tool_key, result, expected_version=version
                )
            except (TypeError, ValueError, DataError):
                if not write:
                    raise
                await self._wait_for_reconciliation(identity, tool_key, version, "receipt_unusable")
                return
        await self._emit_tool_result(tool.name, args, result, tool_key, identity=identity)
        await self._finish_step(tool.name, VERIFY_RETRY, "step_ok")

    async def _wait_for_reconciliation(
        self, identity: CallIdentity, tool_key: str, version: int, reason: str
    ) -> None:
        await self._emit(
            EventKind.NOTE,
            {
                "reconciliation_required": {
                    "operation_id": identity.operation_id,
                    "call_id": identity.call_id,
                    "effect_version": version,
                    "reason": reason,
                }
            },
            idem_key=tool_key,
        )

    async def _emit_tool_result(
        self,
        name: str,
        args: dict[str, Any],
        result: Any,
        tool_key: str,
        *,
        assumed: bool = False,
        uncertain: bool = False,
        reused: bool = False,
        identity: CallIdentity | None = None,
        reconciliation: dict[str, Any] | None = None,
    ) -> None:
        stored_result = result if identity is None else {"result": result}
        result_ref = await self._store.put_artifact("tool_result", stored_result)
        payload: dict[str, Any] = {
            "tool": name,
            "ok": not uncertain,
            "result": result,
            "result_ref": result_ref,
        }
        if assumed:
            # 名字写全：`assumed_applied` 表示"没证据证明它生效了，是我们按策略认的"，
            # 和 `reused`（有记录证明执行过）、`uncertain`（不知道）三者在 inspect 里一眼可辨。
            payload["assumed_applied"] = True
        if uncertain:
            payload["uncertain"] = True
        if reused:
            payload["reused"] = True
        if identity is not None:
            payload.update(identity.as_payload())
        if reconciliation is not None:
            payload["reconciliation"] = reconciliation
        # 结果同时内联一份：它通常很小，内联能让 inspect 一步看懂"到底算出了什么"，
        # 而 result_ref 保证重放时比对的是同一份内容。
        await self._emit(EventKind.TOOL_RESULT, payload, idem_key=tool_key)
        call_id = artifacts.tool_call_id(tool_key) if identity is None else identity.call_id
        append_tool_history(self._history, name, args, result, call_id)

    async def _finish_step(self, name: str, decision: str, reason: str) -> None:
        """一步的后半段：OBSERVE → 快照 → VERIFY → 判定。"""
        if self._state.phase is not Phase.OBSERVE:
            await self._emit(EventKind.PHASE_ENTER, {"phase": Phase.OBSERVE.value})
        await self._snapshot("observe_exit")
        await self._emit(EventKind.PHASE_ENTER, {"phase": Phase.VERIFY.value})
        if decision == VERIFY_RETRY and self._state.step_no >= self._spec.max_steps:
            # 步数用完了：这不算错误，是策略。事件里留下 reason，inspect 能看出区别。
            await self._emit(
                EventKind.NOTE,
                {"decision": VERIFY_GIVE_UP, "tool": name, "reason": "max_steps_reached"},
            )
            return
        await self._emit(EventKind.NOTE, {"decision": decision, "tool": name, "reason": reason})

    # ------------------------------------------------------------------ 恢复
    async def _settle_interrupted(self, assume_applied: bool) -> None:
        """把"上次被杀时正在做的那一步"收尾，让状态回到可继续的边界上。"""
        if self._protocol_version == 1:
            pending = await self._store.pending_effects(self._task_id)
            if pending:
                await self._settle_pending_effects(pending, assume_applied)
                return

        if _is_terminal(self._state) or self._state.status is TaskStatus.WAITING_RECONCILIATION:
            return

        phase = self._state.phase
        if phase is Phase.PLAN:
            # llm_response 已经持久化、但 tool_call/VERIFY 尚未写入时，沿用 artifact
            # 中的决定继续执行；重新询问模型会产生重复费用，也可能换一条执行路线。
            response = await self._pending_response()
            if response is not None:
                if response.stop_reason == "final":
                    self._answer = response.text
                    await self._emit(EventKind.PHASE_ENTER, {"phase": Phase.VERIFY.value})
                    await self._emit(
                        EventKind.NOTE,
                        {"decision": VERIFY_DONE, "answer": response.text, "resumed": True},
                    )
                    return
                if response.stop_reason == "tool_call":
                    await self._execute(response)
                    return
                raise ReplayDivergence(
                    f"已保存的 LLM 响应 stop_reason 无效：{response.stop_reason!r}"
                )
            # 没有 llm_response 事件表示模型调用尚未被确认；_drive 会重新请求模型。
            return

        if phase is Phase.ACT:
            last_call = self._last_tool_call()
            identity = None
            if self._protocol_version == 2:
                response_event = self._last_event(EventKind.LLM_RESPONSE)
                if response_event is None:
                    raise ReplayDivergence("状态停在 ACT，但事件里找不到模型响应")
                if last_call is None or last_call.get("response_seq") != response_event.seq:
                    await self._resume_before_tool_call()
                    return
                identity = CallIdentity.from_payload(last_call)
            if last_call is None:
                raise ReplayDivergence("状态停在 ACT，但事件里找不到 tool_call")
            name = str(last_call["tool"])
            args = dict(last_call["args"])
            key = artifacts.tool_idem_key(name, args) if identity is None else identity.effect_key
            if self._has_tool_result(key, call_id=None if identity is None else identity.call_id):
                # 崩在 tool_result 之后、phase_enter(observe) 之前：结果已经在库里，
                # 只差收尾。再发一条 tool_result 会让同一个工具出现两次结果。
                await self._finish_step(name, VERIFY_RETRY, "resumed_after_result")
                return
            tool: Tool | str = self._allowed_tool(name) if identity is None else name
            await self._apply_tool(tool, args, key, identity=identity)
            return

        if phase is Phase.OBSERVE:
            await self._finish_step(name="", decision=VERIFY_RETRY, reason="resumed_in_observe")
            return

        if phase is Phase.VERIFY:
            if self._protocol_version == 2 and self._report is not None:
                last = self._report.events[-1]
                if last.kind is EventKind.NOTE and last.payload.get("decision") == VERIFY_RETRY:
                    return
            stop, text = self._last_response_kind()
            if stop == "final":
                # 崩在"已拿到最终答复、还没记 done"之间：不要重新规划，直接记账。
                self._answer = text
                await self._emit(
                    EventKind.NOTE, {"decision": VERIFY_DONE, "answer": text, "resumed": True}
                )
                return
            await self._emit(
                EventKind.NOTE,
                {"decision": VERIFY_RETRY, "tool": "", "reason": "resumed_in_verify"},
            )
            return

        if phase is Phase.APPROVE:
            if self._protocol_version == 2:
                await self._resume_before_tool_call()
                return
            # 崩在"批准了但还没进 ACT"之间：退回 PLAN 重新决策（APPROVE→PLAN 是
            # fsm 里合法的"未执行"边）。若同一个中风险工具被再次选中，会重新走一次
            # 审批——这比拿旧批准直接执行更安全。
            await self._emit(EventKind.PHASE_ENTER, {"phase": Phase.PLAN.value})
            return

    async def _resume_before_tool_call(self) -> None:
        """复用同一条模型回复与已持久化的审批决定。"""
        response = await self._pending_response()
        if response is None or response.stop_reason != "tool_call":
            raise ReplayDivergence("找不到当前步骤已保存的工具调用决定")
        request = self._last_event(EventKind.APPROVAL_REQUEST)
        if request is None or request.payload.get("response_seq") != self._response_seq:
            await self._execute(response)
            return
        decision = self._last_event(EventKind.APPROVAL_DECISION)
        if decision is None or decision.payload.get("approval_id") != request.payload.get(
            "approval_id"
        ):
            raise ReplayDivergence("状态已离开审批等待，但找不到当前审批决定")
        name = str(request.payload["tool"])
        if not decision.payload["approved"]:
            await self._record_rejection(name, decision.payload.get("decided_by"))
            return
        args = dict(request.payload["args"])
        identity = CallIdentity.from_payload(request.payload)
        await self._call_tool(self._approved_tool(name, args, identity), args, identity)

    async def _settle_pending_effects(self, pending: list[EffectRow], assume_applied: bool) -> None:
        """以 v1 的原有语义处理未完成的副作用。"""
        for effect in pending:
            call = self._tool_call_by_key(effect.idem_key)
            name = str(call["tool"]) if call else "unknown"
            if assume_applied:
                assumed = {
                    "assumed_applied": True,
                    "reason": "进程在工具执行中被杀，--assume-applied 视为已生效",
                }
                await self._store.finish_effect(self._task_id, effect.idem_key, assumed)
                await self._emit_tool_result(
                    name, call_args(call), assumed, effect.idem_key, assumed=True
                )
                await self._finish_step(name, VERIFY_RETRY, "resumed_assumed_applied")
                continue

            uncertain = {
                "uncertain": True,
                "reason": "有 intent 没有 applied_at：无法判断副作用是否生效，按策略不重跑",
            }
            await self._emit_tool_result(
                name, call_args(call), uncertain, effect.idem_key, uncertain=True
            )
            await self._emit(EventKind.PHASE_ENTER, {"phase": Phase.OBSERVE.value})
            await self._snapshot("observe_exit")
            await self._emit(EventKind.PHASE_ENTER, {"phase": Phase.VERIFY.value})
            await self._emit(
                EventKind.NOTE,
                {
                    "decision": VERIFY_GIVE_UP,
                    "tool": name,
                    "reason": "uncertain_effect",
                },
            )
            return  # 一次只可能有一个在飞的工具，且此时任务已终态

    # -------------------------------------------------------------------- 基础
    def _last_tool_call(self) -> dict[str, Any] | None:
        report = self._report
        if report is None:
            return None
        for event in reversed(report.events):
            if event.kind is EventKind.TOOL_CALL:
                return event.payload
        return None

    def _last_event(self, kind: EventKind) -> EventRow | None:
        report = self._report
        if report is None:
            return None
        for event in reversed(report.events):
            if event.kind is kind:
                return event
        return None

    def _tool_call_by_key(self, idem_key: str) -> dict[str, Any] | None:
        report = self._report
        if report is None:
            return None
        for event in reversed(report.events):
            if event.kind is EventKind.TOOL_CALL and event.idem_key == idem_key:
                return event.payload
        return None

    def _has_tool_result(self, idem_key: str, *, call_id: str | None = None) -> bool:
        report = self._report
        if report is None:
            return False
        return any(
            event.kind is EventKind.TOOL_RESULT
            and event.idem_key == idem_key
            and (call_id is None or call_id == event.payload.get("call_id"))
            for event in report.events
        )

    async def _pending_response(self) -> LlmResponse | None:
        """取最后一条已保存的 LLM 决策，仅用于 PLAN 出口的崩溃恢复。"""
        report = self._report
        if report is None or not report.events:
            return None
        event = report.events[-1]
        if self._protocol_version == 2:
            for event in reversed(report.events):
                if event.kind is EventKind.LLM_RESPONSE:
                    break
                if event.kind is EventKind.PHASE_ENTER and event.payload.get("phase") == Phase.PLAN:
                    return None
        if event.kind is not EventKind.LLM_RESPONSE:
            return None
        ref = event.payload.get("response_ref")
        if not isinstance(ref, str):
            raise ReplayDivergence(f"第 {event.seq} 条 llm_response 缺少 response_ref")
        payload = await self._store.get_artifact(ref)
        if not isinstance(payload, dict):
            raise ReplayDivergence(f"第 {event.seq} 条 llm_response artifact 缺失或格式错误")
        self._response_seq = event.seq
        try:
            return LlmResponse(
                stop_reason=str(payload["stop_reason"]),
                text=str(payload.get("text") or ""),
                tool_name=(None if payload.get("tool_name") is None else str(payload["tool_name"])),
                tool_args=dict(payload.get("tool_args") or {}),
                tokens_in=int(payload.get("tokens_in") or 0),
                tokens_out=int(payload.get("tokens_out") or 0),
                ttft_ms=(None if payload.get("ttft_ms") is None else int(payload["ttft_ms"])),
                cache_hit_tokens=(
                    None
                    if payload.get("cache_hit_tokens") is None
                    else int(payload["cache_hit_tokens"])
                ),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ReplayDivergence(
                f"第 {event.seq} 条 llm_response artifact 无法还原：{exc}"
            ) from exc

    def _last_response_kind(self) -> tuple[str | None, str]:
        report = self._report
        if report is None:
            return None, ""
        for event in reversed(report.events):
            if event.kind is EventKind.LLM_RESPONSE:
                return str(event.payload.get("stop_reason")), str(event.payload.get("text") or "")
        return None, ""

    def _build_messages(self) -> list[dict[str, Any]]:
        manifest = "；".join(
            f"{tool.name}({artifacts.canonical_json(tool.params_schema.get('properties', {}))})"
            for tool in (self._allowed_tool(n) for n in sorted(self._spec.tools))
        )
        system = f"{SYSTEM_PROMPT}可用工具：{manifest}。"
        return [{"role": "system", "content": system}, *self._history]

    async def _emit(
        self,
        kind: EventKind,
        payload: dict[str, Any],
        *,
        idem_key: str | None = None,
        approval: ApprovalRequestWrite | None = None,
    ) -> int:
        """先用纯状态机校验，再原子追加事件、状态投影与审批行。

        DB 事务提交后再替换内存状态。非法事件不会进入事件表；进程若在提交后退出，
        resume 会从已提交事件重建状态。
        """
        next_state = apply(self._state, StepEvent(kind, payload))
        seq = await self._store.append_event(
            self._task_id,
            kind,
            payload,
            idem_key,
            task_status=next_state.status,
            expected_seq=self._last_seq,
            approval=approval,
        )
        self._state = next_state
        self._last_seq = seq
        if self._measure_resume and self._resume_ms is None:
            self._resume_ms = (time.perf_counter() - PROCESS_START) * 1000.0
            log(
                "task.resume_first_event", task_id=self._task_id, seq=seq, resume_ms=self._resume_ms
            )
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

    def _result(self) -> RunResult:
        report = self._report
        return RunResult(
            task_id=self._task_id,
            status=self._state.status,
            events=self._last_seq,
            step_no=self._state.step_no,
            tool_calls=self._state.tool_calls,
            tokens_used=self._state.tokens_used,
            answer=self._answer,
            resume_ms=self._resume_ms,
            replayed=0 if report is None else report.event_count,
            cache_hit_rate=None if report is None else report.cache_hit_rate,
        )


def call_args(call: dict[str, Any] | None) -> dict[str, Any]:
    return {} if call is None else dict(call.get("args") or {})


def _tool_timeout_s() -> float:
    """每次调用时读环境变量：测试可以在同一个进程里改它，不必重载模块。"""
    raw = os.getenv("HARNESS_TOOL_TIMEOUT_S")
    if not raw:
        return DEFAULT_TOOL_TIMEOUT_S
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_TOOL_TIMEOUT_S
    return value if value > 0 else DEFAULT_TOOL_TIMEOUT_S


def _is_terminal(state: StepState) -> bool:
    return state.is_terminal


def _response_payload(response: LlmResponse) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "stop_reason": response.stop_reason,
        "text": response.text,
        "tool_name": response.tool_name,
        "tool_args": response.tool_args,
        "tokens_in": response.tokens_in,
        "tokens_out": response.tokens_out,
    }
    # 延迟与缓存命中只有真实 provider 有；mock 下不写这两个键，
    # 免得评估脚本把 None 当 0 算进平均。
    if response.ttft_ms is not None:
        payload["ttft_ms"] = response.ttft_ms
    if response.cache_hit_tokens is not None:
        payload["cache_hit_tokens"] = response.cache_hit_tokens
    return payload


__all__ = ["ResumeError", "RunResult", "Runtime", "TaskSpec", "ToolFailed"]
