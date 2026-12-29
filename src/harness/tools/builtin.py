"""builtin.py — 内置工具。

`echo` / `add` / `sleep` 都不改外部世界：M1/M2 要验证的是"决策→执行→观测→核验"
的闭环、事件完整性、以及崩溃恢复，不是工具本身有多能干。

`write_file` 是 M3 的第一把真刀：它真的写盘，所以 risk="medium"，必须走审批。
它的路径处理是白名单式的（只允许落在 workspace 目录里的相对路径），因为
"模型给出 ../.. 就写到宿主任意位置"是这类工具最常见的事故形态。

`sleep` 是为 M2 造的：它把"工具执行中"这个窗口拉长到几秒，让测试有确定的机会
在 effects 写了 intent、还没写 applied_at 的时候把进程杀掉。没有这个工具，
"崩溃恢复"就只能靠运气撞时间窗口，测出来的绿是假的。
"""

from __future__ import annotations

import os
import time
from collections.abc import Mapping
from pathlib import Path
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


# 默认写在 runs/workspace 下：和 docs/、src/ 隔开，误写也不会污染仓库。
# 环境变量只影响"写到哪"，不影响"能不能越界"——越界一律拒。
DEFAULT_WORKSPACE = Path("runs") / "workspace"
MAX_WRITE_BYTES = 64 * 1024
MAX_READ_BYTES = 64 * 1024


def _read_file(args: Mapping[str, Any]) -> dict[str, Any]:
    """Read a bounded UTF-8 file from the configured workspace only."""
    rel = _safe_relative(_require_str(args, "path"))
    root = _workspace_root()
    target = (root / rel).resolve(strict=True)
    if root not in target.parents:
        raise ValueError(f"解析后的路径在 workspace 之外：{target}")
    if not target.is_file():
        raise ValueError(f"路径不是普通文件：{rel.as_posix()}")
    size = target.stat().st_size
    if size > MAX_READ_BYTES:
        raise ValueError(f"文件 {size} 字节超过读取上限 {MAX_READ_BYTES}")
    content = target.read_text(encoding="utf-8")
    return {"path": rel.as_posix(), "content": content, "bytes": size}


def _workspace_root() -> Path:
    raw = os.environ.get("HARNESS_WORKSPACE")
    return Path(raw).expanduser().resolve() if raw else DEFAULT_WORKSPACE.resolve()


def _safe_relative(raw: str) -> Path:
    """把模型给的路径收窄成 workspace 内的相对路径。

    拒绝逻辑必须自己写，不能交给 resolve()：Windows 上 `C:x.txt` 是相对路径、
    `\\server\\share` 是 UNC，两种都能解析成功但落在 workspace 之外。
    """
    candidate = Path(raw)
    if candidate.is_absolute() or candidate.drive or candidate.root:
        raise ValueError(f"路径必须是 workspace 内的相对路径，收到 {raw!r}")
    parts = candidate.parts
    if not parts or any(part in ("..", ".") or part == "" for part in parts):
        raise ValueError(f"路径里不允许出现 .. 或空段，收到 {raw!r}")
    return candidate


def _write_file(args: Mapping[str, Any]) -> dict[str, Any]:
    rel, data = _write_parameters(args)
    root = _workspace_root()
    target = (root / rel).resolve()
    # 二次校验：即便路径拼接出了意外，也不允许 resolve 后跑到 root 之外。
    if root not in target.parents and target != root:
        raise ValueError(f"解析后的路径在 workspace 之外：{target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return {"path": rel.as_posix(), "bytes": len(data)}


def _write_parameters(args: Mapping[str, Any]) -> tuple[Path, bytes]:
    rel = _safe_relative(_require_str(args, "path"))
    data = _require_str(args, "content").encode("utf-8")
    if len(data) > MAX_WRITE_BYTES:
        raise ValueError(f"内容 {len(data)} 字节超过上限 {MAX_WRITE_BYTES}")
    return rel, data


def _validate_write(args: Mapping[str, Any]) -> None:
    _write_parameters(args)


def _workspace_scope() -> str:
    return os.path.normcase(str(_workspace_root()))


_BUILTINS: tuple[Tool, ...] = (
    Tool(
        name="read_file",
        description="读取 workspace 内一个 UTF-8 文件（只读，路径受限，最多 64 KiB）",
        params_schema={
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
            "additionalProperties": False,
        },
        risk="low",
        handler=_read_file,
        side_effect="read",
        resource_scope=_workspace_scope,
    ),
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
        side_effect="read",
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
        side_effect="read",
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
        side_effect="read",
    ),
    Tool(
        name="write_file",
        description="在 workspace 内写一个 UTF-8 文本文件（中风险，执行前需要人工批准）",
        params_schema={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "workspace 内的相对路径"},
                "content": {"type": "string"},
            },
            "required": ["path", "content"],
        },
        risk="medium",
        handler=_write_file,
        resource_scope=_workspace_scope,
        validate=_validate_write,
    ),
)


def register_builtin_tools() -> None:
    """幂等注册：测试与 CLI 都会调它，重复调用不应重复报错。"""
    for tool in _BUILTINS:
        if tool.name not in _REGISTERED:
            register(tool)
            _REGISTERED.add(tool.name)


_REGISTERED: set[str] = set()
