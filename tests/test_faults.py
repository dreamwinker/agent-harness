"""tests/test_faults.py — 三类故障必须变成事件，而不是异常或静默重试。

每条用例都在断言同一个契约：**故障之后，进程活着、事件里有 error、任务落 failed**。
"""

from __future__ import annotations

from typing import Any

import pytest

from harness.faults import faulty_provider, register_slow_tool
from harness.fsm import EventKind, TaskStatus
from harness.llm.mock import MockProvider
from harness.runtime import Runtime, TaskSpec


def _spec(tools: list[str]) -> TaskSpec:
    return TaskSpec(
        id="fault-test",
        goal="注入一次故障，看运行时怎么收场",
        budget_tokens=20000,
        max_steps=3,
        tools=tools,
    )


async def _run(store: Any, provider: Any, spec: TaskSpec) -> Any:
    return await Runtime(store, provider, spec, model="deepseek-chat").run()


@pytest.mark.db
async def test_模型返回500时落error事件(store: Any) -> None:
    result = await _run(store, faulty_provider("http_500"), _spec(["echo"]))
    assert result.status is TaskStatus.FAILED
    error = next(e for e in await store.list_events(result.task_id) if e.kind is EventKind.ERROR)
    assert error.payload["type"] == "DeepSeekError"
    assert "500" in error.payload["message"]
    # 失败时不该留下假的 tool_result：模型压根没说清楚要调什么工具
    kinds = [e.kind for e in await store.list_events(result.task_id)]
    assert EventKind.TOOL_RESULT not in kinds


@pytest.mark.db
async def test_工具参数畸形JSON时落error事件(store: Any) -> None:
    result = await _run(store, faulty_provider("bad_json"), _spec(["echo"]))
    assert result.status is TaskStatus.FAILED
    error = next(e for e in await store.list_events(result.task_id) if e.kind is EventKind.ERROR)
    assert error.payload["type"] == "DeepSeekError"
    assert "JSON" in error.payload["message"]
    kinds = [e.kind for e in await store.list_events(result.task_id)]
    assert EventKind.TOOL_CALL not in kinds


@pytest.mark.db
async def test_工具超时落error事件(store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    register_slow_tool()
    # 把上限压到 50ms：这条路径要验证的是"到点就收"，不是真的等一分钟。
    monkeypatch.setenv("HARNESS_TOOL_TIMEOUT_S", "0.05")
    provider = MockProvider(script=(("slow_echo", {"sleep_s": 0.5}),), final_text="x")
    result = await _run(store, provider, _spec(["slow_echo"]))
    assert result.status is TaskStatus.FAILED
    error = next(e for e in await store.list_events(result.task_id) if e.kind is EventKind.ERROR)
    assert error.payload["type"] == "ToolFailed"
    assert "未返回" in error.payload["message"]
    kinds = [e.kind for e in await store.list_events(result.task_id)]
    # 超时的工具没有结果：不能补一条 ok 的 tool_result 假装它跑完了
    assert EventKind.TOOL_RESULT not in kinds


@pytest.mark.db
async def test_工具抛任意异常也落error事件(store: Any) -> None:
    from harness.tools.registry import Tool, register

    def boom(args: Any) -> None:
        raise OSError("磁盘满了")

    if "boom" not in __import__("harness.tools.registry", fromlist=["REGISTRY"]).REGISTRY:
        register(
            Tool(
                name="boom",
                description="总是失败",
                params_schema={"type": "object", "properties": {}},
                risk="low",
                handler=boom,
                side_effect="read",
            )
        )
    provider = MockProvider(script=(("boom", {}),), final_text="x")
    result = await _run(store, provider, _spec(["boom"]))
    assert result.status is TaskStatus.FAILED
    error = next(e for e in await store.list_events(result.task_id) if e.kind is EventKind.ERROR)
    assert error.payload["type"] == "ToolFailed"
    assert "磁盘满了" in error.payload["message"]
