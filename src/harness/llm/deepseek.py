"""llm/deepseek.py — 真实模型，走 OpenAI 兼容协议。

这个模块只负责"把一次补全变成 LlmResponse"，不负责重试策略、预算、审批：
那些属于运行时。它唯一多带的东西是 **TTFT 与缓存命中 token**——M4 要报的
延迟与成本指标只能在这里量，事后从别处补是补不出来的。

三个刻意的选择：
1. **流式请求**。非流式也能拿到 usage，但拿不到"第一个 token 什么时候到"；
   TTFT 是 M4 的核心指标之一，所以从一开始就用 stream。
2. **不吞错误**。HTTP 4xx/5xx、工具参数不是合法 JSON，一律抛 ProviderError，
   由运行时落成 error 事件。M4 的故障注入要靠这条路径，不能在 provider 里
   静默重试到"看起来成功"。
3. **不引 SDK**。一个 POST + 一段 SSE 解析就够，装 openai 包会把版本兼容
   问题带进来；这条协议三年没变过。
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import httpx

from .provider import LlmRequest, LlmResponse, ProviderError

_DEFAULT_TIMEOUT_S = 120.0
# 只重试"明显是临时故障"的状态码。500 也重试一次：DeepSeek 偶发 5xx 比限流更常见。
_RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})


class DeepSeekError(ProviderError):
    """DeepSeek 调用失败。消息里不含 key、不含完整响应体（可能含用户数据）。"""


def _tool_schema(names: list[str]) -> list[dict[str, Any]]:
    """把注册表里的工具转成 OpenAI 的 function schema。

    只传名字而不是传整个 Registry：任务的白名单才决定模型能看见哪些工具，
    把全部工具都塞给模型等于让它去猜。
    """
    from harness.tools import registry

    out: list[dict[str, Any]] = []
    for name in names:
        tool = registry.get(name)
        out.append(
            {
                "type": "function",
                "function": {
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.params_schema,
                },
            }
        )
    return out


class DeepSeekProvider:
    """OpenAI 兼容的 chat/completions 客户端。"""

    name = "deepseek"

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str = "https://api.deepseek.com",
        model: str = "deepseek-chat",
        timeout_s: float = _DEFAULT_TIMEOUT_S,
        retries: int = 1,
        tools: list[str] | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        if not api_key:
            raise DeepSeekError("缺少 DEEPSEEK_API_KEY：密钥只从环境变量读")
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._model = model
        self._timeout_s = timeout_s
        self._retries = retries
        self._tools = tools
        self._client = client

    async def complete(self, request: LlmRequest) -> LlmResponse:
        payload: dict[str, Any] = {
            "model": request.model or self._model,
            "messages": request.messages,
            "temperature": request.params.get("temperature", 0.0),
            "stream": True,
            # 不开这个，流式响应里就没有 usage；没有 usage 就报不出 token 成本。
            "stream_options": {"include_usage": True},
        }
        if self._tools:
            # A shared provider can serve tasks with different allowlists and schemas.
            definitions = (
                _tool_schema(self._tools)
                if request.tool_schemas is None
                else [
                    {"type": "function", "function": request.tool_schemas[name]}
                    for name in self._tools
                    if name in request.tool_schemas
                ]
            )
            if definitions:
                payload["tools"] = definitions
                payload["tool_choice"] = "auto"

        last_error: Exception | None = None
        for attempt in range(self._retries + 1):
            try:
                return await self._once(payload)
            except _Retryable as exc:
                last_error = exc.cause
                if attempt < self._retries:
                    await asyncio.sleep(0.5 * (attempt + 1))
        raise DeepSeekError(f"DeepSeek 连续失败：{last_error}")

    async def _once(self, payload: dict[str, Any]) -> LlmResponse:
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        }
        url = f"{self._base_url}/chat/completions"
        started = time.perf_counter()
        ttft_ms: int | None = None
        chunks: list[str] = []
        calls: dict[int, dict[str, Any]] = {}
        usage: dict[str, Any] = {}
        finish_reason: str | None = None

        client = self._client or httpx.AsyncClient(timeout=self._timeout_s)
        owns_client = self._client is None
        try:
            async with client.stream("POST", url, json=payload, headers=headers) as response:
                if response.status_code >= 400:
                    # Provider error bodies can echo credentials. Events are durable.
                    error = DeepSeekError(f"DeepSeek HTTP {response.status_code}")
                    if response.status_code in _RETRYABLE_STATUS:
                        raise _Retryable(error) from error
                    raise error
                async for line in response.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data = line[len("data:") :].strip()
                    if data == "[DONE]":
                        break
                    try:
                        event = json.loads(data)
                    except json.JSONDecodeError as exc:
                        raise DeepSeekError(f"流式响应不是合法 JSON：{exc.msg}") from exc
                    if not isinstance(event, dict):
                        continue
                    if isinstance(event.get("usage"), dict):
                        usage = event["usage"]
                    for choice in event.get("choices") or []:
                        delta = choice.get("delta") or {}
                        piece = delta.get("content")
                        if piece:
                            if ttft_ms is None:
                                ttft_ms = int((time.perf_counter() - started) * 1000)
                            chunks.append(piece)
                        for call in delta.get("tool_calls") or []:
                            if ttft_ms is None:
                                ttft_ms = int((time.perf_counter() - started) * 1000)
                            index = int(call.get("index", 0))
                            slot = calls.setdefault(
                                index, {"id": None, "name": None, "arguments": ""}
                            )
                            if call.get("id"):
                                slot["id"] = call["id"]
                            function = call.get("function") or {}
                            if function.get("name"):
                                slot["name"] = function["name"]
                            if function.get("arguments"):
                                slot["arguments"] += function["arguments"]
                        if choice.get("finish_reason"):
                            finish_reason = choice["finish_reason"]
        except httpx.HTTPError as exc:
            raise _Retryable(DeepSeekError(f"DeepSeek 网络错误：{type(exc).__name__}")) from exc
        finally:
            if owns_client:
                await client.aclose()

        text = "".join(chunks)
        tokens_in = int(usage.get("prompt_tokens") or 0)
        tokens_out = int(usage.get("completion_tokens") or 0)
        cache_hit = usage.get("prompt_cache_hit_tokens")
        cache_hit_tokens = None if cache_hit is None else int(cache_hit)

        if calls:
            first = calls[min(calls)]
            name = first["name"] or ""
            raw_args = first["arguments"] or "{}"
            try:
                args = json.loads(raw_args)
            except json.JSONDecodeError as exc:
                # 畸形 JSON 是 M4 故障注入的第三类故障：必须显式失败，
                # 不能塞个 {} 进工具让副作用拿着错的参数跑。
                raise DeepSeekError(
                    f"工具参数不是合法 JSON（tool={name}，原因：{exc.msg}）"
                ) from exc
            if not isinstance(args, dict):
                raise DeepSeekError(f"工具参数必须是 JSON 对象（tool={name}）")
            return LlmResponse(
                stop_reason="tool_call",
                text=text,
                tool_name=name,
                tool_args=args,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                ttft_ms=ttft_ms,
                cache_hit_tokens=cache_hit_tokens,
            )

        if finish_reason == "length":
            raise DeepSeekError("模型输出被 max_tokens 截断（finish_reason=length）")
        return LlmResponse(
            stop_reason="final",
            text=text,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            ttft_ms=ttft_ms,
            cache_hit_tokens=cache_hit_tokens,
        )


class _Retryable(Exception):
    """内部信号：这次失败值得重试一次。不暴露给调用方。"""

    def __init__(self, cause: Exception) -> None:
        super().__init__(str(cause))
        self.cause = cause
