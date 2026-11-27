"""llm/__init__.py — 模型提供方。

mock 是默认：一切验收数字必须可复现，而真实模型的输出不可复现。
deepseek 在 M4 接入，它的数字单独标注来源与日期，不和 mock 混在一起。
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

from .mock import (
    FINAL_APPROVAL_TEXT,
    RESUME_FINAL_TEXT,
    RESUME_SCRIPT,
    SCRIPT_APPROVAL,
    MockProvider,
)
from .provider import LlmRequest, LlmResponse, Provider, ProviderError

if TYPE_CHECKING:
    from harness.config import Settings

__all__ = [
    "LlmRequest",
    "LlmResponse",
    "MockProvider",
    "Provider",
    "ProviderError",
    "build_provider",
]


def build_provider(
    name: str,
    *,
    mock_plan: str = "default",
    settings: Settings | None = None,
    tools: Sequence[str] | None = None,
) -> Provider:
    """按名字造 provider。

    `mock_plan` 是给恢复/审批测试用的剧本开关，落成显式参数而不是环境变量，
    免得"同一条命令跑出不同事件"变成谜案。`settings` 只在真实 provider 分支用：
    密钥从环境变量读，绝不进参数默认值。
    """
    if name == "mock":
        if mock_plan == "default":
            return MockProvider()
        if mock_plan == "resume":
            return MockProvider(script=RESUME_SCRIPT, final_text=RESUME_FINAL_TEXT)
        if mock_plan == "approval":
            return MockProvider(script=SCRIPT_APPROVAL, final_text=FINAL_APPROVAL_TEXT)
        raise ProviderError(f"未知 mock 剧本: {mock_plan}（可选 default、resume、approval）")
    if name == "deepseek":
        if settings is None:
            raise ProviderError("deepseek 需要 Settings（模型名、base_url、密钥都从环境读）")
        from harness.config import ConfigError

        from .deepseek import DeepSeekProvider

        try:
            api_key = settings.require_api_key()
        except ConfigError as exc:
            # 统一成 ProviderError：调用方（cli）只需要处理一种"provider 不可用"。
            raise ProviderError(str(exc)) from exc

        return DeepSeekProvider(
            api_key=api_key,
            base_url=settings.deepseek_base_url,
            model=settings.model,
            tools=list(tools) if tools is not None else None,
        )
    raise ProviderError(f"未知 provider: {name}（可选 mock、deepseek）")
