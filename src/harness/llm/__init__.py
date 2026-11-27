"""llm/__init__.py — 模型提供方。

M1 只交付 mock：一切验收数字必须可复现，而真实模型的输出不可复现。
deepseek 的接入在 M2，且要同时带来 token 成本与失败率的实测记录。
"""

from .mock import (
    FINAL_APPROVAL_TEXT,
    RESUME_FINAL_TEXT,
    RESUME_SCRIPT,
    SCRIPT_APPROVAL,
    MockProvider,
)
from .provider import LlmRequest, LlmResponse, Provider, ProviderError

__all__ = [
    "LlmRequest",
    "LlmResponse",
    "MockProvider",
    "Provider",
    "ProviderError",
    "build_provider",
]


def build_provider(name: str, *, mock_plan: str = "default") -> Provider:
    """按名字造 provider。

    只认 mock：M1/M2 的所有数字都必须能重跑，真实模型做不到这一点。
    `mock_plan` 是给 M2 恢复测试用的剧本开关（"resume" 版最后一步是 sleep），
    落成显式参数而不是环境变量，免得"同一条命令跑出不同事件"变成谜案。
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
        raise ProviderError(
            "deepseek provider 尚未实现：M1/M2 只交付可复现的 mock，真实模型在 M3 接入"
        )
    raise ProviderError(f"未知 provider: {name}（可选 mock）")
