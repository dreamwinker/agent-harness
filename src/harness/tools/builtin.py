"""builtin.py — 内置工具。

三个，且都不改外部世界：M1/M2 要验证的是"决策→执行→观测→核验"的闭环、
事件完整性、以及崩溃恢复，不是工具本身有多能干。带副作用的工具（写文件/跑命令）
必须有沙箱与审批才允许注册，否则"能跑"的代价是"能删库"。

`sleep` 是为 M2 造的：它把"工具执行中"这个窗口拉长到几秒，让测试有确定的机会
在 effects 写了 intent、还没写 applied_at 的时候把进程杀掉。没有这个工具，
"崩溃恢复"就只能靠运气撞时间窗口，测出来的绿是假的。
"""

from __future__ import annotations

import time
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


MAX_SLEEP_MS = 10_000


def _sleep(args: Mapping[str, Any]) -> dict[str, Any]:
    ms = _require_int(args, "ms")
    if ms < 0:
        raise ValueError(f"参数 'ms' 不能为负，收到 {ms}")
    # 上限是故意的：测试要的是"可预期的窗口"，不是"能挂住 CI 一小时"。
    time.sleep(min(ms, MAX_SLEEP_MS) / 1000.0)
    return {"slept_ms": min(ms, MAX_SLEEP_MS)}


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
    Tool(
        name="sleep",
        description="等待若干毫秒，用于验证崩溃恢复时'执行到一半'的窗口",
        params_schema={
            "type": "object",
            "properties": {"ms": {"type": "integer"}},
            "required": ["ms"],
        },
        risk="low",
        handler=_sleep,
    ),
)


def register_builtin_tools() -> None:
    """幂等注册：测试与 CLI 都会调它，重复调用不应重复报错。"""
    for tool in _BUILTINS:
        if tool.name not in _REGISTERED:
            register(tool)
            _REGISTERED.add(tool.name)


_REGISTERED: set[str] = set()
