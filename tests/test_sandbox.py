"""test_sandbox.py — Docker 沙箱隔离验收（AGENTS.md §9）+ LocalSandbox 边界。

四条验收：断网、只读挂载、内存上限、越界写被拒。Docker 不可用时整个文件 skip，
而不是 fail——但 skip 原因必须写明是"没有 Docker"还是"镜像 build 失败"，
否则报告上的绿色会让人误以为隔离已验证过。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from harness.sandbox import (
    DEFAULT_IMAGE,
    MAX_OUTPUT_CHARS,
    DockerSandbox,
    LocalSandbox,
    SandboxError,
    SandboxResult,
    run_sync,
    select_sandbox,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
_DOCKER_BUILD_TIMEOUT_S = 900


def _docker_executable() -> str | None:
    """与 harness.sandbox 同样的解析顺序：PATH 优先，其次 Windows 默认安装目录。"""
    found = shutil.which("docker")
    if found is not None:
        return found
    if sys.platform == "win32":
        program_files = os.environ.get("PROGRAMFILES") or r"C:\Program Files"
        candidate = Path(program_files) / "Docker" / "Docker" / "resources" / "bin" / "docker.exe"
        if candidate.is_file():
            return str(candidate)
    return None


def _probe_docker() -> tuple[bool, str]:
    exe = _docker_executable()
    if exe is None:
        return False, "未找到 docker 可执行文件"
    try:
        proc = subprocess.run(
            [exe, "info"], capture_output=True, text=True, timeout=10, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"docker info 无法执行：{exc!r}"
    if proc.returncode != 0:
        tail = proc.stderr.strip().splitlines()
        return False, f"docker info 退出码 {proc.returncode}：{tail[-1] if tail else 'unknown'}"
    return True, ""


_READY, _READY_REASON = _probe_docker()
if not _READY:
    pytest.skip(
        f"Docker 不可用（{_READY_REASON}）：沙箱隔离验收需要 Docker Desktop 与 linux 引擎",
        allow_module_level=True,
    )


@pytest.fixture(scope="session")
def sandbox_image() -> str:
    """镜像不存在时才 build；build 失败 skip 而不是 fail。

    网络抖动导致拉不到 python:3.12-alpine 是环境问题，不该把"隔离没验证"
    伪装成"隔离有 bug"。skip 原因里带 build 的 stderr 尾部，方便判断。
    """
    exe = _docker_executable()
    assert exe is not None  # 模块级探活已经保证
    inspect = subprocess.run(
        [exe, "image", "inspect", DEFAULT_IMAGE],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if inspect.returncode == 0:
        return DEFAULT_IMAGE
    build = subprocess.run(
        [exe, "build", "-t", DEFAULT_IMAGE, str(REPO_ROOT / "docker" / "sandbox")],
        capture_output=True,
        text=True,
        timeout=_DOCKER_BUILD_TIMEOUT_S,
        check=False,
    )
    if build.returncode != 0:
        tail = "\n".join(build.stderr.strip().splitlines()[-8:])
        pytest.skip(
            f"镜像 {DEFAULT_IMAGE} build 失败（可能是网络/daemon），跳过 Docker 用例：\n{tail}"
        )
    return DEFAULT_IMAGE


@pytest.fixture
def box(sandbox_image: str, tmp_path: Path) -> DockerSandbox:
    return DockerSandbox(workspace=tmp_path, image=sandbox_image)


def _run(box: DockerSandbox, code: str, *, timeout_s: float = 10.0) -> SandboxResult:
    return run_sync(box.run(["python", "-c", code], timeout_s=timeout_s))


# ---------------------------------------------------------------------------
# 四条隔离验收
# ---------------------------------------------------------------------------


def test_断网_容器无法外连(box: DockerSandbox) -> None:
    result = _run(
        box,
        "import socket; socket.create_connection(('1.1.1.1', 53), 2)",
    )
    assert result.exit_code != 0
    # 具体文案由内核给（ENETUNREACH），断言它来自"网络不可达"而不是语法错误。
    assert "Network" in result.stderr or "Connection" in result.stderr


def test_只读挂载_workspace不可写(box: DockerSandbox) -> None:
    # 只能写容器内的挂载点路径：宿主绝对路径在容器里不存在，拿它测只会测到"路径不存在"。
    target = "/workspace/should_not_exist.txt"
    result = _run(box, f"open({target!r}, 'w').write('x')")
    assert result.exit_code != 0
    assert "Read-only" in result.stderr or "Permission denied" in result.stderr


def test_内存上限_大分配被OOM杀掉(box: DockerSandbox) -> None:
    result = _run(box, "b = bytearray(600 * 1024 * 1024)")
    assert result.exit_code != 0
    combined = result.stdout + result.stderr
    # 两种情况都合法：malloc 直接失败（MemoryError）或 cgroup OOM 发 SIGKILL（exit 137，
    # DockerSandbox 会补一行 "Killed" 诊断，否则 stderr 是空的）。
    assert "MemoryError" in combined or "Killed" in combined


def test_越界写_etc_passwd被拒(box: DockerSandbox) -> None:
    result = _run(box, "open('/etc/passwd', 'a').write('x')")
    assert result.exit_code != 0
    assert "Permission denied" in result.stderr or "Read-only" in result.stderr


# ---------------------------------------------------------------------------
# 基础行为：正常执行、超时、输出上限
# ---------------------------------------------------------------------------


def test_正常代码可以执行(box: DockerSandbox) -> None:
    result = _run(box, "print('hello from sandbox')")
    assert result.exit_code == 0
    assert "hello from sandbox" in result.stdout
    assert result.duration_ms > 0


def test_超时被杀且耗时接近预算(box: DockerSandbox) -> None:
    started = time.perf_counter()
    result = _run(box, "import time; time.sleep(5)", timeout_s=0.5)
    elapsed_s = time.perf_counter() - started
    assert result.exit_code != 0
    # 0.5s 预算 + docker kill 往返；上限放宽到 5s，避免慢机器上偶发红。
    assert 400.0 <= result.duration_ms < 5000.0
    assert elapsed_s < 5.0
    assert "超时" in result.stderr


def test_输出超过沙箱上限被标记truncated(box: DockerSandbox) -> None:
    result = _run(box, "print('x' * 70000)")
    assert result.exit_code == 0
    assert result.truncated is True
    assert len(result.stdout) == MAX_OUTPUT_CHARS


def test_select_sandbox_优先选择docker(tmp_path: Path) -> None:
    box = select_sandbox(tmp_path)
    assert isinstance(box, DockerSandbox)


# ---------------------------------------------------------------------------
# LocalSandbox：降级路径的边界（不是安全边界，但越界参数必须当场拒绝）
# ---------------------------------------------------------------------------


def test_LocalSandbox_在workspace内执行python(tmp_path: Path) -> None:
    local = LocalSandbox(workspace=tmp_path)
    result = run_sync(local.run_python("print(1 + 1)"))
    assert result.exit_code == 0
    assert result.stdout.strip() == "2"


def test_LocalSandbox_超时返回124(tmp_path: Path) -> None:
    local = LocalSandbox(workspace=tmp_path)
    result = run_sync(local.run_python("import time; time.sleep(5)", timeout_s=0.5))
    assert result.exit_code == 124
    assert result.duration_ms >= 400.0
    assert "超时" in result.stderr


@pytest.mark.parametrize(
    ("arg", "hint"),
    [
        ("../../tmp/x.py", "父目录"),
        ("/etc/passwd", "绝对路径"),
        (r"C:\Windows\win.ini", "盘符"),
        ("~/x.py", "家目录"),
    ],
)
def test_LocalSandbox_拒绝越界路径参数(tmp_path: Path, arg: str, hint: str) -> None:
    local = LocalSandbox(workspace=tmp_path)
    with pytest.raises(SandboxError, match=hint):
        run_sync(local.run(["python", arg]))


def test_LocalSandbox_只允许python解释器(tmp_path: Path) -> None:
    local = LocalSandbox(workspace=tmp_path)
    with pytest.raises(SandboxError, match="只允许 Python"):
        run_sync(local.run(["cmd.exe", "/c", "echo"]))
    with pytest.raises(SandboxError, match="不能为空"):
        run_sync(local.run([]))


def test_LocalSandbox_不继承宿主密钥(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test-should-not-leak")
    local = LocalSandbox(workspace=tmp_path)
    result = run_sync(local.run_python("import os; print(os.environ.get('DEEPSEEK_API_KEY'))"))
    assert result.exit_code == 0
    assert result.stdout.strip() == "None"
