"""builtin.py — 内置工具。

只有两个，且都无副作用：M1 要验证的是"决策→执行→观测→核验"的闭环与事件完整性，
不是工具本身有多能干。带副作用的工具（写文件/跑命令）必须有沙箱与审批才允许注册，
否则"能跑"的代价是"能删库"。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .registry import Tool, register


def _require_str(args: Mapping[str, Any], key: str) -> str:
    value = args.get(key)
    if not isinstance(value, str):
        raise ValueError(f"参数 {key!r} 必须是字符串，收到 {value!r}")
    return value


def _require_int(args: Mapping[str, Any], key: str) -> int:
    value = args.get(key)
    # bool 是 int 的子类：true 混进 a/b 会让 add 算出 1+true=2 这种结果，
    # 而模型确实会这么发，所以在入口就拒掉。
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"参数 {key!r} 必须是整数，收到 {value!r}")
    return value


def _echo(args: Mapping[str, Any]) -> dict[str, Any]:
    return {"echo": _require_str(args, "text")}


def _add(args: Mapping[str, Any]) -> dict[str, Any]:
    return {"sum": _require_int(args, "a") + _require_int(args, "b")}


_BUILTINS: tuple[Tool, ...] = (
    Tool(
        name="echo",
        description="原样返回传入的文本，用于验证调用链是否连通",
        params_schema={
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
        risk="low",
        handler=_echo,
    ),
    Tool(
        name="add",
        description="整数相加，用于验证参数解析与结果回传",
        params_schema={
            "type": "object",
            "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}},
            "required": ["a", "b"],
        },
        risk="low",
        handler=_add,
    ),
)


def register_builtin_tools() -> None:
    """幂等注册：测试与 CLI 都会调它，重复调用不应重复报错。"""
    for tool in _BUILTINS:
        if tool.name not in _REGISTERED:
            register(tool)
            _REGISTERED.add(tool.name)


_REGISTERED: set[str] = set()
