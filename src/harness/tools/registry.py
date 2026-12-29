"""工具注册表与可供审批绑定的执行契约。"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass
from typing import Any, Final, Literal

from jsonschema import Draft202012Validator

from .. import artifacts

Risk = Literal["low", "medium", "high"]
SideEffect = Literal["read", "write"]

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
    side_effect: SideEffect = "write"
    implementation_version: str = "1"
    resource_scope: str | Callable[[], str] = "local"
    operation_key: Callable[[Mapping[str, Any]], str | None] | None = None
    operation_handler: Callable[[Mapping[str, Any], str], Any] | None = None
    validate: Callable[[Mapping[str, Any]], None] | None = None

    def __post_init__(self) -> None:
        if self.risk not in RISK_LEVELS:
            raise ValueError(f"tool {self.name}: unknown risk level {self.risk!r}")
        if self.side_effect not in ("read", "write"):
            raise ValueError(f"tool {self.name}: unknown side effect {self.side_effect!r}")
        if not self.implementation_version.strip():
            raise ValueError(f"tool {self.name}: missing implementation version")
        if self.side_effect == "read" and (
            self.operation_key is not None or self.operation_handler is not None
        ):
            raise ValueError(f"tool {self.name}: read tools do not use a business operation ID")
        Draft202012Validator.check_schema(self.params_schema)

    def validate_args(self, args: Mapping[str, Any]) -> None:
        # 检查结构和工具自有约束。错误中保留字段位置，避免复制参数内容。
        error = next(Draft202012Validator(self.params_schema).iter_errors(dict(args)), None)
        if error is not None:
            location = ".".join(map(str, error.absolute_path)) or "$"
            raise ValueError(f"工具 {self.name} 参数 {location} 不符合 {error.validator!r} 约束")
        if self.validate is not None:
            self.validate(deepcopy(dict(args)))

    def scope(self) -> str:
        scope = self.resource_scope() if callable(self.resource_scope) else self.resource_scope
        if not isinstance(scope, str) or not scope.strip():
            raise ValueError(f"工具 {self.name} 缺少执行范围")
        return scope

    def contract_digest(self, resource_scope: str) -> str:
        return artifacts.content_hash(
            {
                "name": self.name,
                "description": self.description,
                "params_schema": self.params_schema,
                "risk": self.risk,
                "side_effect": self.side_effect,
                "implementation_version": self.implementation_version,
                "resource_scope": resource_scope,
            }
        )

    def invoke(self, args: Mapping[str, Any], *, operation_id: str | None) -> Any:
        tool_args = deepcopy(dict(args))
        if self.operation_handler is not None and operation_id is not None:
            return self.operation_handler(tool_args, operation_id)
        return self.handler(tool_args)


REGISTRY: Final[dict[str, Tool]] = {}


def register(tool: Tool) -> Tool:
    if tool.name in REGISTRY:
        raise ValueError(f"tool already registered: {tool.name}")
    REGISTRY[tool.name] = tool
    return tool


def get(name: str, registry: Mapping[str, Tool] | None = None) -> Tool:
    try:
        return (REGISTRY if registry is None else registry)[name]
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
