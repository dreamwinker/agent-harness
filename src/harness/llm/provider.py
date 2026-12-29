"""provider.py — 模型调用的最小契约。

只有一个方法，没有基类、没有重试装饰器、没有流式回调：
M1 要证明的是"事件能重放"，不是"抽象层够通用"。§12 的"先跑通再抽象"。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable


class ProviderError(RuntimeError):
    """提供方不可用/返回不可解析。调用方应把它变成 error 事件，而不是裸异常。"""


@dataclass(frozen=True, slots=True)
class LlmRequest:
    model: str
    params: dict[str, Any]
    messages: list[dict[str, Any]]
    tool_schemas: dict[str, dict[str, Any]] | None = None


@dataclass(frozen=True, slots=True)
class LlmResponse:
    """一次补全的结果。

    stop_reason 只用两个值就能驱动 M1 的状态机：
      - "tool_call"：模型要求执行工具，tool_name/tool_args 必填
      - "final"：模型认为任务完成，text 是答复
    """

    stop_reason: str
    text: str = ""
    tool_name: str | None = None
    tool_args: dict[str, Any] = field(default_factory=dict)
    tokens_in: int = 0
    tokens_out: int = 0
    # 只有真实 provider 能填这两个：mock 是本地函数调用，"首 token 延迟"没有意义。
    # 留 None 而不是 0，是为了让 eval 能区分"没测"和"测出来是 0"。
    ttft_ms: int | None = None
    cache_hit_tokens: int | None = None


@runtime_checkable
class Provider(Protocol):
    name: str

    async def complete(self, request: LlmRequest) -> LlmResponse: ...
