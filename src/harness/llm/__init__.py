"""llm/__init__.py — 模型提供方。

M1 只交付 mock：一切验收数字必须可复现，而真实模型的输出不可复现。
deepseek 的接入在 M2，且要同时带来 token 成本与失败率的实测记录。
"""

from .mock import MockProvider
from .provider import LlmRequest, LlmResponse, Provider, ProviderError

__all__ = [
    "LlmRequest",
    "LlmResponse",
    "MockProvider",
    "Provider",
    "ProviderError",
    "build_provider",
]


def build_provider(name: str) -> Provider:
    """按名字造 provider。

    deepseek 先显式拒绝而不是留一个"看起来能用"的 stub：一个会抛异常的类
    很容易被误当成已支持，而这正是文档里最不该出现的谎言。
    """
    if name == "mock":
        return MockProvider()
    if name == "deepseek":
        raise ProviderError(
            "deepseek provider 尚未实现：M1 只交付可复现的 mock，真实模型在 M2 接入"
        )
    raise ProviderError(f"未知 provider: {name}（可选：mock）")
