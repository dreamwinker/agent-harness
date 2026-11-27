"""mock.py — 零成本、可复现的模型替身。

为什么必须有它：M1 的验收要求"同一条命令跑出同一串事件"。真实模型做不到这一点
（温度、版本、服务端 A/B 都在变），所以凡是要进文档、进测试的数字，一律来自 mock。

它不假装聪明：不解析 goal，不总结结果，只按"已经收到几条 tool 消息"推进固定脚本。
脚本用到的三个工具都是 low risk——写文件、跑命令那类中高风险工具要等 M3 的审批
通道，M1 里根本没有放行路径，写进脚本只会让验收跑到一半失败。
"""

from __future__ import annotations

from typing import Any, Final

from .provider import LlmRequest, LlmResponse

# (tool_name, tool_args) 的固定剧本。索引 = 已经返回的 tool 消息条数。
SCRIPT: Final[tuple[tuple[str, dict[str, Any]], ...]] = (
    ("echo", {"text": "step-1"}),
    ("add", {"a": 2, "b": 3}),
    ("echo", {"text": "step-3"}),
)

FINAL_TEXT: Final[str] = "mock: 三步工具调用已完成，未执行任何真实副作用。"


def estimate_tokens(messages: list[dict[str, Any]]) -> int:
    """极粗的 token 估算：4 字符 ≈ 1 token。

    只用于让预算逻辑有东西可算；它对真实计费没有参考价值，文档里也不会出现它。
    """
    return max(1, len(str(messages)) // 4)


class MockProvider:
    name = "mock"

    async def complete(self, request: LlmRequest) -> LlmResponse:
        done = sum(1 for message in request.messages if message.get("role") == "tool")
        tokens_in = estimate_tokens(request.messages)
        if done < len(SCRIPT):
            tool_name, tool_args = SCRIPT[done]
            return LlmResponse(
                stop_reason="tool_call",
                tool_name=tool_name,
                tool_args=dict(tool_args),
                tokens_in=tokens_in,
                tokens_out=estimate_tokens([{"name": tool_name, "args": tool_args}]),
            )
        return LlmResponse(
            stop_reason="final",
            text=FINAL_TEXT,
            tokens_in=tokens_in,
            tokens_out=estimate_tokens([{"text": FINAL_TEXT}]),
        )
