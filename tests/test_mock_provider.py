"""test_mock_provider.py — mock 的确定性。

它是所有可复现数字的来源，所以"同输入同输出"必须被钉死，而不是靠印象。
"""

from __future__ import annotations

import pytest

from harness.llm import build_provider
from harness.llm.mock import FINAL_TEXT, SCRIPT, MockProvider
from harness.llm.provider import LlmRequest, ProviderError


def _request(tool_turns: int) -> LlmRequest:
    messages: list[dict[str, object]] = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "goal"},
    ]
    for index in range(tool_turns):
        messages.append({"role": "assistant", "content": "call tool"})
        messages.append({"role": "tool", "content": f"result-{index}"})
    return LlmRequest(model="m", params={"temperature": 0.0}, messages=messages)


@pytest.mark.asyncio
async def test_按剧本依次请求三个工具() -> None:
    provider = MockProvider()
    seen: list[tuple[str, dict[str, object]]] = []
    for turn in range(len(SCRIPT)):
        response = await provider.complete(_request(turn))
        assert response.stop_reason == "tool_call"
        assert response.tool_name is not None
        seen.append((response.tool_name, dict(response.tool_args)))
    assert seen == [(name, dict(args)) for name, args in SCRIPT]


@pytest.mark.asyncio
async def test_脚本走完后给final() -> None:
    response = await MockProvider().complete(_request(len(SCRIPT)))
    assert response.stop_reason == "final"
    assert response.text == FINAL_TEXT


@pytest.mark.asyncio
async def test_同输入同输出() -> None:
    a = await MockProvider().complete(_request(1))
    b = await MockProvider().complete(_request(1))
    assert a == b


@pytest.mark.asyncio
async def test_token估算为正() -> None:
    response = await MockProvider().complete(_request(0))
    assert response.tokens_in > 0
    assert response.tokens_out > 0


def test_脚本只用低风险工具() -> None:
    """mock 跑的是 M1 的验收路径，脚本里出现中高风险工具就等于验收必然失败。"""
    from harness.tools.builtin import register_builtin_tools
    from harness.tools.registry import get

    register_builtin_tools()
    assert {get(name).risk for name, _ in SCRIPT} == {"low"}


def test_build_provider_只放行已实现的() -> None:
    assert isinstance(build_provider("mock"), MockProvider)


def test_build_provider_真实模型缺配置时显式报错() -> None:
    # 不传 settings 时不能悄悄造出一个"看起来能用"的 provider：
    # 那会让用户在第一次真调用时才发现 key/base_url 没配。
    with pytest.raises(ProviderError, match="需要 Settings"):
        build_provider("deepseek")


def test_build_provider_真实模型缺密钥时报出环境变量名() -> None:
    from harness.config import Settings

    settings = Settings(
        database_url="postgresql://u:p@127.0.0.1:5433/x",
        provider="deepseek",
        model="deepseek-chat",
        deepseek_base_url="https://api.deepseek.com",
        deepseek_api_key=None,
        budget_tokens=None,
        max_steps=20,
        log_level="INFO",
    )
    with pytest.raises(ProviderError, match="DEEPSEEK_API_KEY"):
        build_provider("deepseek", settings=settings)


def test_build_provider_拒绝未知名字() -> None:
    with pytest.raises(ProviderError, match="未知 provider"):
        build_provider("gpt-4o")
