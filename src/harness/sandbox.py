"""sandbox.py — 不可信代码的执行边界。

负责：把一条命令丢进隔离环境，归一化 stdout/stderr/exit_code/耗时；
默认用 Docker（断网、只读根文件系统、内存与 pids 上限），Docker 不可用时降级到
LocalSandbox（cwd + 路径参数校验 + 超时）。
不负责：审批策略（approval.py）、事件落库（store.py）、工具 schema（tools/sandbox.py）。

两个实现共享同一个 Protocol：M1/M2 在没有 Docker 的机器上靠 LocalSandbox 跑通，
M3 切 Docker 时上层代码一行不改。但 LocalSandbox **不是安全边界**——它只是
"工作目录 + 参数校验 + 超时"，挡不住 `python -c "open('/etc/passwd')"` 这种代码内部的
越界访问；select_sandbox 在降级时会打 warning，绝不把"降级"伪装成"隔离"。

已知坑（Windows）：
- docker CLI 是客户端进程，`proc.kill()` 只杀客户端，容器还在 daemon 里跑；
  超时路径必须再显式 `docker kill <name>`，不能只靠 `--rm`。
- conftest/cli 为了 psycopg 把全局事件循环策略改成了 SelectorEventLoop，而
  SelectorEventLoop 在 Windows 上不支持子进程。因此本模块的同步入口 run_sync()
  显式用 ProactorEventLoop，不依赖全局策略。
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import subprocess
import sys
import time
import uuid
from collections.abc import Coroutine
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Protocol

from . import obs

DEFAULT_TIMEOUT_S: Final[float] = 10.0
DEFAULT_IMAGE: Final[str] = "harness-sandbox:latest"

# 沙箱层面的输出硬上限，防止 `while True: print(...)` 把宿主内存吃干。
# 工具层（tools/sandbox.py）会在它之上再截到 4000 字，那是给事件/上下文用的预算。
MAX_OUTPUT_CHARS: Final[int] = 64_000

# `docker run` 找不到镜像时的返回码与特征串。识别出来要抛 SandboxUnavailable，
# 而不是把一个"镜像没 build"的 125 当成用户代码失败。
_MISSING_IMAGE_MARKERS: Final[tuple[str, ...]] = (
    "Unable to find image",
    "pull access denied",
    "No such image",
)

# 容器里只允许调用 CPython；带 "-3" 是历史写法，Python 3.12 已删掉该选项。
_PYTHON_NAMES: Final[frozenset[str]] = frozenset({"python", "python3", "python.exe", "python3.exe"})

# LocalSandbox 允许透传的无参数解释器开关。白名单而不是黑名单：
# 新开关可能是 `-m`/`-c` 这类能指定代码来源的，默认拒绝更安全。
_SAFE_PYTHON_FLAGS: Final[frozenset[str]] = frozenset({"-B", "-E", "-I", "-S", "-u", "-q"})

# 子进程只继承这些环境变量：宿主的 DEEPSEEK_API_KEY 之类绝不进降级沙箱。
_SAFE_ENV_KEYS: Final[tuple[str, ...]] = (
    "PATH",
    "SYSTEMROOT",
    "WINDIR",
    "TEMP",
    "TMP",
    "HOME",
    "USERPROFILE",
    "LANG",
    "LC_ALL",
)


@dataclass(frozen=True, slots=True)
class SandboxResult:
    """一次沙箱执行的完整观测值。字段与事件 payload 一一对应。"""

    stdout: str
    stderr: str
    exit_code: int
    duration_ms: float
    truncated: bool


class SandboxError(RuntimeError):
    """沙箱无法完成本次执行（参数非法、启动失败等）。"""


class SandboxUnavailable(SandboxError):
    """Docker 不可用（未安装 / daemon 没起 / 镜像缺失）。

    单独一个类型是为了让调用方可以显式决定"失败"还是"降级"，
    而不是在 SandboxError 里猜。select_sandbox 是唯一允许自动降级的地方。
    """


class Sandbox(Protocol):
    async def run(self, cmd: list[str], *, timeout_s: float = DEFAULT_TIMEOUT_S) -> SandboxResult:
        """执行命令，超时视为失败（exit_code=124），不抛 TimeoutError。"""
        ...


def run_sync[T](coro: Coroutine[Any, Any, T]) -> T:
    """在同步上下文里跑一次沙箱调用（runtime 的 handler 契约是同步的）。

    Windows 上显式指定 ProactorEventLoop：SelectorEventLoop 不支持子进程，
    而项目为了 psycopg 把全局策略设成了 Selector。这里若跟随全局策略，
    DockerSandbox 会在 Windows 上抛 NotImplementedError。
    """
    if sys.platform == "win32":
        proactor = getattr(asyncio, "ProactorEventLoop", None)
        if proactor is not None:
            return asyncio.run(coro, loop_factory=proactor)
    return asyncio.run(coro)


def _docker_executable() -> str | None:
    """找到 docker CLI。先查 PATH，再查 Docker Desktop 的默认安装目录。

    为什么多做一步：MSYS/Git Bash 的 PATH 默认不含 Docker Desktop 的 bin，
    只查 PATH 会让 select_sandbox 静默降级成 LocalSandbox——监控上看起来"正常"，
    实际上隔离已经没了。Windows 上兜底到固定路径，比要求每个终端先 export 更可靠。
    """
    found = shutil.which("docker")
    if found is not None:
        return found
    if sys.platform == "win32":
        program_files = os.environ.get("PROGRAMFILES") or r"C:\Program Files"
        candidate = Path(program_files) / "Docker" / "Docker" / "resources" / "bin" / "docker.exe"
        if candidate.is_file():
            return str(candidate)
    return None


def _probe_docker(timeout_s: float = 5.0) -> tuple[bool, str]:
    """`docker info` 探活。返回 (是否可用, 原因)，原因会进日志。"""
    exe = _docker_executable()
    if exe is None:
        return False, "未找到 docker 可执行文件"
    try:
        proc = subprocess.run(
            [exe, "info"],
            capture_output=True,
            timeout=timeout_s,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"docker info 启动失败：{exc.__class__.__name__}"
    if proc.returncode != 0:
        # stderr 只取最后一行：docker info 报错动辄几十行，日志里要的是原因不是全文。
        tail = proc.stderr.decode("utf-8", errors="replace").strip().splitlines()
        return False, f"docker info 退出码 {proc.returncode}：{tail[-1] if tail else 'unknown'}"
    return True, "docker info 成功"


def docker_available(timeout_s: float = 5.0) -> bool:
    """对外暴露的探活入口，测试与 CLI 用它决定 skip / 降级。"""
    ok, _ = _probe_docker(timeout_s=timeout_s)
    return ok


def _docker_host_path(path: Path) -> str:
    """Docker Desktop 接受正斜杠的 Windows 绝对路径，且不会和卷分隔符 `:` 打架。"""
    return path.resolve().as_posix()


def _docker_kill(name: str) -> None:
    """兜底杀容器。失败不抛：超时路径里最重要的信息是"超时了"，不是清理报错。"""
    exe = _docker_executable()
    if exe is None:
        return
    try:
        subprocess.run(
            [exe, "kill", name],
            capture_output=True,
            timeout=10.0,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        obs.log("sandbox.kill_failed", level="warning", container=name)


def _decode_capped(data: bytes) -> tuple[str, bool]:
    text = data.decode("utf-8", errors="replace")
    if len(text) > MAX_OUTPUT_CHARS:
        return text[:MAX_OUTPUT_CHARS], True
    return text, False


async def _drain(stream: asyncio.StreamReader | None) -> bytes:
    """超时后尽力捞回已读出的部分输出；捞不到就返回空，不能让清理路径再抛。"""
    if stream is None:
        return b""
    try:
        return await asyncio.wait_for(stream.read(), timeout=2.0)
    except (TimeoutError, OSError, ValueError):
        return b""


@dataclass(frozen=True, slots=True)
class DockerSandbox:
    """一个容器一次执行：无状态、无复用，避免上一次的残留污染下一次。

    默认参数就是 M3 验收要求的四条：断网、只读、内存上限、最小权限。
    """

    workspace: Path
    image: str = DEFAULT_IMAGE
    memory: str = "256m"
    pids_limit: int = 64
    network: str = "none"
    read_only_workdir: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(self, "workspace", self.workspace.resolve())

    async def run(self, cmd: list[str], *, timeout_s: float = DEFAULT_TIMEOUT_S) -> SandboxResult:
        if not cmd:
            raise SandboxError("cmd 不能为空")
        exe = _docker_executable()
        if exe is None:
            # 不在这里偷偷换 LocalSandbox：降级只能由 select_sandbox 决定并记日志。
            raise SandboxUnavailable("docker 不可用：未找到可执行文件")

        name = f"harness-sandbox-{uuid.uuid4().hex[:12]}"
        argv = self._argv(exe, name, cmd)
        started = time.perf_counter()
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as exc:
            raise SandboxUnavailable(f"启动 docker CLI 失败：{exc}") from exc

        timed_out = False
        try:
            raw_out, raw_err = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
        except TimeoutError:
            timed_out = True
            raw_out, raw_err = await self._kill_and_drain(proc, name)

        duration_ms = (time.perf_counter() - started) * 1000.0
        stdout, out_cut = _decode_capped(raw_out)
        stderr, err_cut = _decode_capped(raw_err)
        exit_code = 124 if timed_out else (proc.returncode if proc.returncode is not None else -1)

        if not timed_out and exit_code == 125 and _looks_like_missing_image(stderr):
            raise SandboxUnavailable(
                f"镜像 {self.image} 不可用：先 docker build -t {self.image} docker/sandbox"
            )

        if timed_out:
            # 时间预算说明：duration_ms 含 docker kill 的往返，通常比 timeout_s 多几十到几百 ms。
            stderr = (
                f"{stderr}\n[sandbox] 超时（{timeout_s}s）：已 docker kill {name}；"
                "Windows 上杀 docker CLI 不会终止容器，所以必须显式 kill"
            ).strip()
        elif exit_code == 137:
            # docker 不会替 OOM 写 stderr；137 是"被 SIGKILL"，而在这个沙箱里最常见的原因是
            # 撞到 --memory。补一行诊断，避免测试与调用方对着空 stderr 猜。
            note = (
                f"[sandbox] Killed: 容器收到 SIGKILL（exit 137），"
                f"通常是 OOM（--memory={self.memory}，--memory-swap={self.memory}）"
            )
            stderr = f"{stderr}\n{note}".strip()

        return SandboxResult(
            stdout=stdout,
            stderr=stderr,
            exit_code=exit_code,
            duration_ms=round(duration_ms, 3),
            truncated=out_cut or err_cut,
        )

    def _argv(self, exe: str, name: str, cmd: list[str]) -> list[str]:
        argv = [
            exe,
            "run",
            "--rm",
            "--name",
            name,
            "--network",
            self.network,
            "--memory",
            self.memory,
            # 不同时限制 swap 的话，容器可以把匿名页换到磁盘，--memory 就只是个摆设。
            "--memory-swap",
            self.memory,
            "--pids-limit",
            str(self.pids_limit),
            "--user",
            "65534:65534",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--tmpfs",
            "/tmp:rw,size=16m",
            # SIGKILL/OOM 时管道里的缓冲会丢；unbuffered 让最后一行 traceback 留下来。
            "-e",
            "PYTHONUNBUFFERED=1",
            "-e",
            "PYTHONDONTWRITEBYTECODE=1",
        ]
        if self.read_only_workdir:
            # 根文件系统只读 + workspace 只读挂载：写 /etc、写 /workspace 都会失败。
            argv.append("--read-only")
        mount_mode = "ro" if self.read_only_workdir else "rw"
        argv.extend(
            [
                "-v",
                f"{_docker_host_path(self.workspace)}:/workspace:{mount_mode}",
                "-w",
                "/workspace",
                self.image,
                *cmd,
            ]
        )
        return argv

    async def _kill_and_drain(
        self, proc: asyncio.subprocess.Process, name: str
    ) -> tuple[bytes, bytes]:
        # 顺序很重要：先杀客户端（否则 wait 永远不返回），再 docker kill 容器。
        if proc.returncode is None:
            proc.kill()
        # docker kill 是同步 HTTP 调用，放线程里跑，避免卡住事件循环。
        await asyncio.to_thread(_docker_kill, name)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(proc.wait(), timeout=5.0)
        return (await _drain(proc.stdout), await _drain(proc.stderr))


def _looks_like_missing_image(stderr: str) -> bool:
    return any(marker.lower() in stderr.lower() for marker in _MISSING_IMAGE_MARKERS)


def _child_env() -> dict[str, str]:
    """给降级沙箱一个最小环境：足够 Python/Windows 启动，又不夹带宿主密钥。"""
    env = {key: os.environ[key] for key in _SAFE_ENV_KEYS if key in os.environ}
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


@dataclass(frozen=True, slots=True)
class LocalSandbox:
    """Docker 缺席时的受限实现：只在 workspace 里跑，命令参数里的越界路径一律拒绝。

    明确它不是安全边界：代码内部仍然可以 `open("C:/...")`。它能挡的是
    "模型把命令参数拼成 ../ 或绝对路径"这一类最廉价的越界，用于 M1/M2 与单元测试。
    """

    workspace: Path
    max_output_chars: int = MAX_OUTPUT_CHARS

    def __post_init__(self) -> None:
        object.__setattr__(self, "workspace", self.workspace.resolve())

    async def run(self, cmd: list[str], *, timeout_s: float = DEFAULT_TIMEOUT_S) -> SandboxResult:
        argv = self._validated_argv(cmd)
        return await self._execute(argv, timeout_s=timeout_s)

    async def run_python(self, code: str, *, timeout_s: float = DEFAULT_TIMEOUT_S) -> SandboxResult:
        """跑一段 Python 源码。代码内容不做路径校验（它是代码，不是路径）。"""
        if "\x00" in code:
            raise SandboxError("code 里不能有 NUL 字节")
        return await self._execute([sys.executable, "-I", "-B", "-c", code], timeout_s=timeout_s)

    def _validated_argv(self, cmd: list[str]) -> list[str]:
        if not cmd:
            raise SandboxError("cmd 不能为空")

        first = cmd[0]
        if not self._is_python(first):
            # 白名单解释器：LocalSandbox 的存在意义是"跑一小段 Python"，
            # 放开任意可执行文件等于把降级路径变成"没有沙箱"。
            raise SandboxError(f"LocalSandbox 只允许 Python 解释器，收到 {first!r}")
        argv = [sys.executable]

        index = 1
        while index < len(cmd):
            arg = cmd[index]
            if arg == "-c":
                if index + 1 >= len(cmd):
                    raise SandboxError("-c 后面缺少代码")
                code = cmd[index + 1]
                if "\x00" in code:
                    raise SandboxError("code 里不能有 NUL 字节")
                argv.extend(["-c", code])
                index += 2
                continue
            if arg.startswith("-"):
                if arg not in _SAFE_PYTHON_FLAGS:
                    raise SandboxError(f"LocalSandbox 拒绝解释器开关 {arg!r}")
                argv.append(arg)
                index += 1
                continue
            self._reject_escape(arg)
            argv.append(arg)
            index += 1
        return argv

    def _is_python(self, exe: str) -> bool:
        name = Path(exe).name.lower()
        if name in _PYTHON_NAMES:
            return True
        try:
            return Path(exe).resolve() == Path(sys.executable).resolve()
        except OSError:
            return False

    def _reject_escape(self, arg: str) -> None:
        """拒绝绝对路径、盘符、`..` 与解析后落到 workspace 之外的参数。"""
        if "\x00" in arg:
            raise SandboxError("参数里不能有 NUL 字节")
        # 用两种分隔符都切：Windows 上 `..\\` 与 `../` 都能穿越。
        normalized = arg.replace("\\", "/")
        if normalized.startswith("/") or normalized.startswith("//"):
            raise SandboxError(f"拒绝绝对路径：{arg!r}")
        if len(normalized) >= 2 and normalized[1] == ":" and normalized[0].isalpha():
            raise SandboxError(f"拒绝盘符路径：{arg!r}")
        if normalized.startswith("~"):
            raise SandboxError(f"拒绝家目录展开：{arg!r}")
        if ".." in normalized.split("/"):
            raise SandboxError(f"拒绝父目录穿越：{arg!r}")
        resolved = (self.workspace / normalized).resolve()
        if not resolved.is_relative_to(self.workspace):
            raise SandboxError(f"拒绝越界路径：{arg!r}")

    async def _execute(self, argv: list[str], *, timeout_s: float) -> SandboxResult:
        self.workspace.mkdir(parents=True, exist_ok=True)
        started = time.perf_counter()
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                cwd=str(self.workspace),
                env=_child_env(),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as exc:
            raise SandboxError(f"启动子进程失败：{exc}") from exc

        timed_out = False
        try:
            raw_out, raw_err = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
        except TimeoutError:
            timed_out = True
            if proc.returncode is None:
                proc.kill()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(proc.wait(), timeout=5.0)
            raw_out = await _drain(proc.stdout)
            raw_err = await _drain(proc.stderr)

        duration_ms = (time.perf_counter() - started) * 1000.0
        stdout, out_cut = _decode_capped(raw_out)
        stderr, err_cut = _decode_capped(raw_err)
        exit_code = 124 if timed_out else (proc.returncode if proc.returncode is not None else -1)
        if timed_out:
            stderr = f"{stderr}\n[sandbox] 超时（{timeout_s}s）：进程已 kill".strip()
        return SandboxResult(
            stdout=stdout,
            stderr=stderr,
            exit_code=exit_code,
            duration_ms=round(duration_ms, 3),
            truncated=out_cut or err_cut,
        )


def select_sandbox(workspace: Path) -> Sandbox:
    """优先 Docker；探活失败才降级，并把"为什么降级"写进日志。

    这是唯一允许自动降级的地方：DockerSandbox.run 自己遇到 Docker 消失时
    只会抛 SandboxUnavailable，绝不静默换成 LocalSandbox。
    """
    ws = workspace.resolve()
    ok, reason = _probe_docker()
    if ok:
        obs.log("sandbox.selected", backend="docker", image=DEFAULT_IMAGE, workspace=str(ws))
        return DockerSandbox(workspace=ws)
    obs.log(
        "sandbox.selected",
        level="warning",
        backend="local",
        reason=reason,
        workspace=str(ws),
    )
    return LocalSandbox(workspace=ws)
