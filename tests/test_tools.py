"""test_tools.py — 注册表与内置工具。"""

from __future__ import annotations

import sys
from collections.abc import Iterator

import pytest

from harness.sandbox import SandboxResult
from harness.tools import sandbox as sandbox_tools
from harness.tools.builtin import register_builtin_tools
from harness.tools.registry import REGISTRY, Tool, UnknownTool, get, names, register, schema_hash
from harness.tools.sandbox import register_sandbox_tools


@pytest.fixture(autouse=True)
def _builtins() -> None:
    register_builtin_tools()


def test_内置工具已注册() -> None:
    # 用子集断言：注册表里可能有 runtime 注册的 run_python（sandbox 工具）。
    assert {"add", "echo", "read_file", "sleep", "write_file"} <= set(names())


def test_重复注册幂等() -> None:
    register_builtin_tools()
    register_builtin_tools()
    assert {"add", "echo", "read_file", "sleep", "write_file"} <= set(names())


def test_只有write_file需要审批() -> None:
    """M3 之前"所有内置工具都是 low"；现在允许出现 medium，但只允许这一个。

    这条断言是防回归用的：谁再往注册表里塞一个不写审批的副作用工具，
    这里会立刻炸，而不是等到某次运行真的删了文件。
    """
    medium = {name for name, tool in REGISTRY.items() if tool.risk == "medium"}
    high = {name for name, tool in REGISTRY.items() if tool.risk == "high"}
    assert medium == {"write_file"}
    # high 目前只允许 run_python（容器里跑任意代码），多一个都要重新审。
    assert high <= {"run_python"}


def test_sleep_有上限且拒绝负数() -> None:
    with pytest.raises(ValueError, match="不能为负"):
        get("sleep").handler({"ms": -1})


def test_未知工具抛UnknownTool() -> None:
    with pytest.raises(UnknownTool) as excinfo:
        get("rm_rf")
    assert "rm_rf" in str(excinfo.value)


def test_echo_原样返回() -> None:
    assert get("echo").handler({"text": "你好"}) == {"echo": "你好"}


def test_add_相加() -> None:
    assert get("add").handler({"a": 2, "b": 3}) == {"sum": 5}


@pytest.mark.parametrize("args", [{"a": True, "b": 1}, {"a": 1}, {"a": "1", "b": 2}, {}])
def test_add_拒绝非法参数(args: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        get("add").handler(args)


def test_echo_拒绝非字符串() -> None:
    with pytest.raises(ValueError):
        get("echo").handler({"text": 42})


def test_内置工具风险等级受控() -> None:
    assert {tool.risk for tool in REGISTRY.values()} <= {"low", "medium", "high"}


def test_schema_hash_稳定() -> None:
    assert schema_hash() == schema_hash()


def test_schema_hash_随注册变化() -> None:
    before = schema_hash()
    register(
        Tool(
            name="temp_probe",
            description="仅测试用",
            params_schema={"type": "object", "properties": {}},
            risk="low",
            handler=lambda args: {},
        )
    )
    try:
        assert schema_hash() != before
    finally:
        REGISTRY.pop("temp_probe")


def test_非法风险等级被拒() -> None:
    with pytest.raises(ValueError):
        Tool(
            name="bad",
            description="x",
            params_schema={},
            risk="critical",  # type: ignore[arg-type]
            handler=lambda args: {},
        )


class _FakeSandbox:
    """只实现 run 的替身：工具层要测的是校验/截断/透传，不是 Docker 本身。"""

    def __init__(self, result: SandboxResult) -> None:
        self.result = result
        self.calls: list[tuple[list[str], float]] = []

    async def run(self, cmd: list[str], *, timeout_s: float = 10.0) -> SandboxResult:
        self.calls.append((cmd, timeout_s))
        return self.result


@pytest.fixture
def _run_python_tool() -> Iterator[None]:
    register_sandbox_tools()
    try:
        yield
    finally:
        REGISTRY.pop("run_python", None)
        sandbox_tools.configure_sandbox(None)


def test_run_python注册为高风险且幂等(_run_python_tool: None) -> None:
    register_sandbox_tools()
    assert names().count("run_python") == 1
    tool = get("run_python")
    assert tool.risk == "high"
    assert tool.params_schema["required"] == ["code"]


def test_run_python拒绝非法code(_run_python_tool: None) -> None:
    handler = get("run_python").handler
    with pytest.raises(ValueError, match="必须是字符串"):
        handler({"code": 42})
    with pytest.raises(ValueError, match="不能为空"):
        handler({"code": "   "})
    with pytest.raises(ValueError, match="超过上限"):
        handler({"code": "x" * 4001})


def test_run_python走沙箱并截断输出(_run_python_tool: None) -> None:
    fake = _FakeSandbox(
        SandboxResult(
            stdout="a" * 5000,
            stderr="b" * 5000,
            exit_code=1,
            duration_ms=12.5,
            truncated=False,
        )
    )
    sandbox_tools.configure_sandbox(fake)
    result = get("run_python").handler({"code": "print('x')"})
    assert result["exit_code"] == 1
    assert result["duration_ms"] == 12.5
    assert len(result["stdout"]) == 4000
    assert len(result["stderr"]) == 4000
    assert result["truncated"] is True
    cmd, timeout_s = fake.calls[0]
    assert cmd[:2] == ["python", "-c"]
    assert timeout_s == 10.0


def test_run_python短输出原样返回(_run_python_tool: None) -> None:
    fake = _FakeSandbox(
        SandboxResult(stdout="ok\n", stderr="", exit_code=0, duration_ms=3.0, truncated=False)
    )
    sandbox_tools.configure_sandbox(fake)
    assert get("run_python").handler({"code": "print('ok')"}) == {
        "stdout": "ok\n",
        "stderr": "",
        "exit_code": 0,
        "duration_ms": 3.0,
        "truncated": False,
    }


def test_write_file_落在workspace里(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("HARNESS_WORKSPACE", str(tmp_path))
    result = get("write_file").handler({"path": "sub/demo.txt", "content": "你好"})
    assert result == {"path": "sub/demo.txt", "bytes": 6}
    assert (tmp_path / "sub" / "demo.txt").read_text(encoding="utf-8") == "你好"


def test_read_file_只读workspace内的UTF8文件(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("HARNESS_WORKSPACE", str(tmp_path))
    target = tmp_path / "src" / "module.py"
    target.parent.mkdir()
    content = "value = 42\n"
    data = content.encode("utf-8")
    target.write_bytes(data)
    assert get("read_file").handler({"path": "src/module.py"}) == {
        "path": "src/module.py",
        "content": content,
        "bytes": len(data),
    }


@pytest.mark.parametrize("path", ["../outside.py", "/outside.py", "missing.py"])
def test_read_file_拒绝越界或不存在的文件(path: str, tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("HARNESS_WORKSPACE", str(tmp_path))
    with pytest.raises((ValueError, FileNotFoundError)):
        get("read_file").handler({"path": path})


def test_read_file_拒绝workspace外的符号链接(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("HARNESS_WORKSPACE", str(tmp_path / "workspace"))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_text("secret", encoding="utf-8")
    link = workspace / "link.txt"
    try:
        link.symlink_to(outside)
    except OSError as exc:
        pytest.skip(f"当前权限无法创建符号链接：{exc}")
    with pytest.raises(ValueError, match="workspace 之外"):
        get("read_file").handler({"path": "link.txt"})


def test_read_file_拒绝超大文件(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("HARNESS_WORKSPACE", str(tmp_path))
    (tmp_path / "large.txt").write_text("x" * (64 * 1024 + 1), encoding="utf-8")
    with pytest.raises(ValueError, match="超过读取上限"):
        get("read_file").handler({"path": "large.txt"})


@pytest.mark.parametrize(
    "path",
    [
        "../escape.txt",
        "a/../../b.txt",
        "/abs.txt",
        # 盘符只在 Windows 上有特殊含义；在 POSIX 上 C:\x.txt 就是一个普通文件名，
        # 拒掉它反而不对，所以这条用例按平台决定跑不跑。
        pytest.param(
            "C:\\x.txt",
            marks=pytest.mark.skipif(sys.platform != "win32", reason="盘符语义只在 Windows 上成立"),
        ),
    ],
)
def test_write_file_拒绝越界路径(path: str, tmp_path, monkeypatch) -> None:
    """路径白名单必须自己写：Windows 上 C:x.txt 与 \\\\server\\share 都能"解析成功"。"""
    monkeypatch.setenv("HARNESS_WORKSPACE", str(tmp_path))
    with pytest.raises(ValueError):
        get("write_file").handler({"path": path, "content": "x"})


def test_write_file_拒绝超大内容(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("HARNESS_WORKSPACE", str(tmp_path))
    with pytest.raises(ValueError, match="超过上限"):
        get("write_file").handler({"path": "big.txt", "content": "x" * (64 * 1024 + 1)})
