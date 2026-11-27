"""registry.py — 工具注册表。

工具 = 名字 + 参数 schema + 风险等级 + 一个纯函数风格的 handler。
没有插件发现、没有 entry_points、没有动态导入：M1 只需要 2 个工具，
一上来就做插件系统会把"审批门禁"这件真正重要的事拖到后面。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Final, Literal

from .. import artifacts

Risk = Literal["low", "medium", "high"]

# 风险等级决定"能不能不打招呼就执行"。M1 只放行 low：中高风险需要的审批通道在 M3。
RISK_LEVELS: Final[frozenset[str]] = frozenset({"low", "medium", "high"})


class UnknownTool(KeyError):
    """模型要求调用一个不存在的工具。这是模型侧错误，要变成 error 事件而不是 500。"""

    def __str__(self) -> str:  # KeyError 默认会把消息再套一层引号
        return str(self.args[0]) if self.args else "unknown tool"


@dataclass(frozen=True, slots=True)
class Tool:
    name: str
    description: str
    params_schema: dict[str, Any]
    risk: Risk
    handler: Callable[[Mapping[str, Any]], Any]

    def __post_init__(self) -> None:
        if self.risk not in RISK_LEVELS:
            raise ValueError(f"tool {self.name}: unknown risk level {self.risk!r}")


REGISTRY: Final[dict[str, Tool]] = {}


def register(tool: Tool) -> Tool:
    if tool.name in REGISTRY:
        raise ValueError(f"tool already registered: {tool.name}")
    REGISTRY[tool.name] = tool
    return tool


def get(name: str) -> Tool:
    try:
        return REGISTRY[name]
    except KeyError:
        raise UnknownTool(f"unknown tool: {name}") from None


def names() -> list[str]:
    return sorted(REGISTRY)


def schema_hash() -> str:
    """所有工具声明的指纹。

    M2 重放时要拿它比对：工具参数语义变了（比如 echo 从"原样返回"改成"大写"），
    旧事件就必须被判定为不可重放，而不是拿着旧结果假装一致。
    """
    return artifacts.content_hash(
        [
            {
                "name": tool.name,
                "description": tool.description,
                "params": tool.params_schema,
                "risk": tool.risk,
            }
            for tool in (REGISTRY[name] for name in names())
        ]
    )
