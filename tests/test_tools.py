"""test_tools.py — 注册表与内置工具。"""

from __future__ import annotations

import pytest

from harness.tools.builtin import register_builtin_tools
from harness.tools.registry import REGISTRY, Tool, UnknownTool, get, names, register, schema_hash


@pytest.fixture(autouse=True)
def _builtins() -> None:
    register_builtin_tools()


def test_内置工具已注册() -> None:
    assert names() == ["add", "echo", "sleep"]


def test_重复注册幂等() -> None:
    register_builtin_tools()
    register_builtin_tools()
    assert names() == ["add", "echo", "sleep"]


def test_所有内置工具都是低风险() -> None:
    """M1/M2 没有审批通道，注册一个 medium/high 工具就等于给 runtime 埋一颗雷。"""
    assert {REGISTRY[name].risk for name in names()} == {"low"}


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


def test_内置工具都是低风险() -> None:
    assert {tool.risk for tool in REGISTRY.values()} == {"low"}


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
