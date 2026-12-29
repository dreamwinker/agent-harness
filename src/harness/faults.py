"""faults.py — 三类故障的注入器，用于 M4 的"坏了会怎样"验收。

为什么故障要真的走到生产代码路径上：

  500 与畸形 JSON 都打在 DeepSeekProvider 的 SSE 解析上（用 httpx.MockTransport
  替换网络层，解析逻辑一行不改）；工具超时打在 Runtime 的工具执行路径上
  （真的起一个慢工具，真的等超时）。如果为了测试另写一条"假路径"，那测到的
  就只是测试代码自己。

三个故障对应三种不同的责任方：
  - http_500   模型服务端故障 → provider 重试或报错 → 运行时落 error 事件
  - bad_json   模型输出的参数不可用 → 绝不能拿 {} 去执行副作用
  - tool_timeout 工具卡死 → 必须有硬上限，否则任务永远挂着
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Mapping
from typing import Any

import httpx

from .llm.deepseek import DeepSeekProvider

# 三个故障名就是报告里的分项名，别改字符串，否则历史证据与脚本对不上。
DEFECTS = ("http_500", "bad_json", "tool_timeout")


def _sse(chunks: list[dict[str, Any]]) -> bytes:
    """按 OpenAI 的 SSE 格式拼一段流式响应。"""
    lines = []
    for chunk in chunks:
        lines.append(f"data: {json.dumps(chunk, ensure_ascii=False)}")
        lines.append("")
    lines.append("data: [DONE]")
    lines.append("")
    return "\n".join(lines).encode("utf-8")


def _tool_call_chunk(name: str, arguments: str) -> dict[str, Any]:
    return {
        "choices": [
            {
                "index": 0,
                "delta": {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_fault",
                            "type": "function",
                            "function": {"name": name, "arguments": arguments},
                        }
                    ]
                },
                "finish_reason": None,
            }
        ]
    }


def transport_for(defect: str) -> httpx.MockTransport:
    """按故障类型造一个假网络。返回的 transport 只被测试/证据脚本使用。"""

    def handler(request: httpx.Request) -> httpx.Response:
        if defect == "http_500":
            return httpx.Response(
                500,
                json={"error": {"message": "internal server error (injected)"}},
                request=request,
            )
        if defect == "bad_json":
            # 故意把 JSON 截断：provider 必须在这里报错，而不是把半个 JSON 交给工具。
            return httpx.Response(
                200,
                content=_sse(
                    [
                        _tool_call_chunk("echo", '{"text": "半截'),
                        {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
                    ]
                ),
                headers={"content-type": "text/event-stream"},
                request=request,
            )
        raise ValueError(f"未知故障: {defect}（可选 {', '.join(DEFECTS)}）")

    return httpx.MockTransport(handler)


def faulty_provider(defect: str, *, api_key: str = "sk-fault-injection") -> DeepSeekProvider:
    """一个"网络坏了"的 DeepSeekProvider：解析逻辑与线上完全相同。"""
    if defect == "tool_timeout":
        raise ValueError("tool_timeout 是工具故障，不是 provider 故障；见 slow_tool()")
    return DeepSeekProvider(
        api_key=api_key,
        base_url="https://api.deepseek.invalid",
        model="deepseek-chat",
        retries=0,  # 故障注入要看到失败本身，不要被重试掩盖
        tools=["echo"],
        client=httpx.AsyncClient(transport=transport_for(defect)),
    )


SLOW_TOOL_NAME = "slow_echo"


def register_slow_tool() -> None:
    """注册 slow_echo（低风险）。重复注册是幂等的，测试与脚本可以各自调用。"""
    from .tools.registry import REGISTRY, Tool, register

    if SLOW_TOOL_NAME in REGISTRY:
        return
    register(
        Tool(
            name=SLOW_TOOL_NAME,
            description="故意睡一段时间再回显，用于验证工具超时路径。",
            params_schema={
                "type": "object",
                "properties": {
                    "text": {"type": "string"},
                    "sleep_s": {"type": "number"},
                },
                "required": [],
            },
            risk="low",
            handler=slow_tool(),
            side_effect="read",
        )
    )


def slow_tool() -> Callable[[Mapping[str, Any]], dict[str, Any]]:
    """一个必然超过超时的工具 handler。

    真睡而不是直接 raise：它要验证的是"等待"这条路径（asyncio.timeout +
    线程池），直接 raise 只能验证异常路径。
    """

    def handler(args: Mapping[str, Any]) -> dict[str, Any]:
        time.sleep(float(args.get("sleep_s", 1.0)))
        return {"echo": args.get("text", "")}

    return handler


__all__ = [
    "DEFECTS",
    "SLOW_TOOL_NAME",
    "faulty_provider",
    "register_slow_tool",
    "slow_tool",
    "transport_for",
]
