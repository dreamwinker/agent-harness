"""tools/sandbox.py — 把沙箱暴露成一个工具。

负责：注册 `run_python`（risk=high），把 SandboxResult 裁剪成事件/上下文能承受的
{stdout, stderr, exit_code, duration_ms, truncated}。
不负责：审批（high 风险会由 runtime 的审批闸门拦成 waiting_approval）、
沙箱实现本身（sandbox.py）。

为什么是 high：这段代码能在宿主机以外跑任意 Python，是"能执行"而非"只读"。
为什么 handler 是同步函数：registry 的契约是 `Callable[[Mapping], Any]`，runtime 会把它
放进 `asyncio.to_thread`；所以这里用 sandbox.run_sync 自己开一次事件循环，
不能把 async 函数直接塞进注册表。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict
from pathlib import Path
from typing import Any, Final

from .. import artifacts, obs
from ..sandbox import DockerSandbox, LocalSandbox, Sandbox, SandboxResult, run_sync, select_sandbox
from .registry import REGISTRY, Tool, register

# 模型一次最多能塞进来的源码长度。4000 字足够写几十行验证脚本，
# 又不会让一次工具调用把上下文预算吃穿。
MAX_CODE_CHARS: Final[int] = 4000

# 工具结果回给模型/事件的上限。stderr 也截：traceback 可以上千行，
# 而事件 payload 进 jsonb 后是要被反复读的，不能无界。
MAX_RESULT_CHARS: Final[int] = 4000

DEFAULT_TOOL_TIMEOUT_S: Final[float] = 10.0

_sandbox: Sandbox | None = None


def configure_sandbox(sandbox: Sandbox | None) -> None:
    """注入/清除沙箱实例。测试用它避免真的起容器；CLI 可用来显式指定后端。"""
    global _sandbox
    _sandbox = sandbox


def _current_sandbox() -> Sandbox:
    """首次调用时才探活并选择后端：import 本模块不应触发 docker info。"""
    global _sandbox
    if _sandbox is None:
        _sandbox = select_sandbox(Path.cwd())
    return _sandbox


def _truncate(text: str) -> tuple[str, bool]:
    if len(text) <= MAX_RESULT_CHARS:
        return text, False
    return text[:MAX_RESULT_CHARS], True


def _python_code(args: Mapping[str, Any]) -> str:
    code = args.get("code")
    if not isinstance(code, str):
        raise ValueError(f"参数 'code' 必须是字符串，收到 {code!r}")
    if not code.strip():
        raise ValueError("参数 'code' 不能为空")
    if len(code) > MAX_CODE_CHARS:
        raise ValueError(f"code 长度 {len(code)} 超过上限 {MAX_CODE_CHARS}")
    return code


def _validate_python(args: Mapping[str, Any]) -> None:
    _python_code(args)


def _sandbox_scope() -> str:
    sandbox = _current_sandbox()
    config = {"workspace": str(Path.cwd())}
    if isinstance(sandbox, (DockerSandbox, LocalSandbox)):
        config = {key: str(value) for key, value in asdict(sandbox).items()}
    return artifacts.canonical_json([type(sandbox).__module__, type(sandbox).__qualname__, config])


def _run_python(args: Mapping[str, Any]) -> dict[str, Any]:
    code = _python_code(args)

    sandbox = _current_sandbox()
    # Python 3.12 已删除 `-3` 选项（实测 `Unknown option: -3`），这里用 `-c`。
    try:
        result: SandboxResult = run_sync(
            sandbox.run(
                ["python", "-c", code],
                timeout_s=DEFAULT_TOOL_TIMEOUT_S,
            )
        )
    except Exception as exc:
        # 只记类型与沙箱后端，不记 stderr/stdout：里面可能有用户代码里的数据。
        obs.log(
            "tool.run_python.failed",
            level="warning",
            error=exc.__class__.__name__,
            sandbox=type(sandbox).__name__,
        )
        raise

    stdout, out_cut = _truncate(result.stdout)
    stderr, err_cut = _truncate(result.stderr)
    return {
        "stdout": stdout,
        "stderr": stderr,
        "exit_code": result.exit_code,
        "duration_ms": result.duration_ms,
        "truncated": result.truncated or out_cut or err_cut,
    }


_TOOL: Final[Tool] = Tool(
    name="run_python",
    description=(
        "在隔离沙箱（默认 Docker：断网、只读文件系统、内存上限）里执行一段 Python 代码，"
        "返回 stdout/stderr/exit_code。用于验证环境或做计算，不能访问宿主文件系统。"
    ),
    params_schema={
        "type": "object",
        "properties": {
            "code": {
                "type": "string",
                "maxLength": MAX_CODE_CHARS,
                "description": f"要执行的 Python 源码，最多 {MAX_CODE_CHARS} 字",
            }
        },
        "required": ["code"],
        "additionalProperties": False,
    },
    risk="high",
    handler=_run_python,
    resource_scope=_sandbox_scope,
    validate=_validate_python,
)


def register_sandbox_tools() -> None:
    """幂等注册：runtime / CLI / 测试都可能调用，重复调用不应报错。"""
    if _TOOL.name not in REGISTRY:
        register(_TOOL)
