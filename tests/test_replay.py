"""test_replay.py — 重放必须能证明"没记错"，否则恢复就是猜。

五条断言对应五种"日志不可信"的情形：seq 有洞、请求体丢了、幂等键对不上、
快照与事件不一致、以及正常重放的命中率必须是 100%。全部离线跑（FakeStore），
不依赖 PostgreSQL，因此任何机器上都会执行。
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Any

import pytest

from harness.artifacts import ReplayDivergence
from harness.fsm import TERMINAL_STATUSES, TaskStatus
from harness.llm.mock import MockProvider
from harness.replay import replay
from harness.runtime import Runtime, TaskSpec
from test_runtime import FakeStore


def spec(**kwargs: Any) -> TaskSpec:
    base = TaskSpec(id="t-replay", goal="把 mock 任务跑通", budget_tokens=20000, max_steps=10)
    return replace(base, **kwargs)


async def _finished_run() -> tuple[FakeStore, str]:
    store = FakeStore()
    result = await Runtime(store, MockProvider(), spec(), model="mock-1").run()
    assert result.status is TaskStatus.SUCCEEDED
    return store, result.task_id


async def test_正常重放命中率是百分之百() -> None:
    store, task_id = await _finished_run()

    report = await replay(store, task_id, goal=spec().goal, budget_tokens=20000)

    assert report.event_count == 35
    assert report.last_seq == 35
    assert report.cache_hit_rate == 1.0
    assert report.llm_requests == 4
    assert report.tool_calls == 3
    assert report.state.status is TaskStatus.SUCCEEDED
    assert report.history[0] == {"role": "user", "content": spec().goal}
    # 三次工具调用的结果都应该回到 history 里，且最后一条是 mock 的终稿。
    assert sum(1 for m in report.history if m.get("role") == "tool") == 3


async def test_快照被校验过一次() -> None:
    store, task_id = await _finished_run()

    report = await replay(store, task_id, goal=spec().goal, budget_tokens=20000)

    assert report.snapshot_checked is True
    assert report.snapshot_seq is not None


async def test_seq有洞时拒绝恢复() -> None:
    store, task_id = await _finished_run()
    # 删掉中间一条：seq 会从 7 跳到 9，重放不能假装没看见。
    del store.events[7]

    with pytest.raises(ReplayDivergence, match="seq 不连续"):
        await replay(store, task_id, goal=spec().goal, budget_tokens=20000)


async def test_请求体artifact丢了时拒绝恢复() -> None:
    store, task_id = await _finished_run()
    store.artifacts.clear()

    with pytest.raises(ReplayDivergence, match="缓存里找不到"):
        await replay(store, task_id, goal=spec().goal, budget_tokens=20000)


async def test_缓存内容被篡改时拒绝恢复() -> None:
    store, task_id = await _finished_run()
    index = next(i for i, e in enumerate(store.events) if e.kind.value == "llm_request")
    ref = store.events[index].payload["messages_ref"]
    kind, payload = store.artifacts[ref]
    # 改缓存里的请求体：ref 是内容寻址的，一改就和 hash 对不上了。
    store.artifacts[ref] = (
        kind,
        {**payload, "messages": [*payload["messages"], {"role": "user", "content": "篡改"}]},
    )

    with pytest.raises(ReplayDivergence, match="与引用不符"):
        await replay(store, task_id, goal=spec().goal, budget_tokens=20000)


async def test_幂等键对不上时拒绝恢复() -> None:
    store, task_id = await _finished_run()
    index = next(i for i, e in enumerate(store.events) if e.kind.value == "llm_request")
    # 事件里的 idem_key 被改过：缓存内容本身没问题，但"这条请求的指纹"对不上。
    store.events[index] = replace(store.events[index], idem_key="0" * 64)

    with pytest.raises(ReplayDivergence, match="idem_key 对不上"):
        await replay(store, task_id, goal=spec().goal, budget_tokens=20000)


async def test_快照与事件不一致时以事件为准且报分叉() -> None:
    store, task_id = await _finished_run()
    task_snapshots = [s for s in store.snapshots if s[0] == task_id]
    assert task_snapshots
    # 只有最新那份快照会被校验：latest_snapshot 取的是最后一条。
    _, seq, state = task_snapshots[-1]
    broken = {**state, "state": {**state["state"], "tool_calls": 99}}
    store.snapshots = [
        (task_id, seq, broken) if s is task_snapshots[-1] else s for s in store.snapshots
    ]

    with pytest.raises(ReplayDivergence, match="快照"):
        await replay(store, task_id, goal=spec().goal, budget_tokens=20000)


async def test_没有事件的任务无从恢复() -> None:
    store = FakeStore()
    with pytest.raises(ReplayDivergence, match="没有任何事件"):
        await asyncio.wait_for(
            replay(store, "task-不存在", goal="x", budget_tokens=1000), timeout=5
        )


async def test_重放是只读的() -> None:
    store, task_id = await _finished_run()
    before_events = len(store.events)
    before_artifacts = len(store.artifacts)
    before_snapshots = len(store.snapshots)

    await replay(store, task_id, goal=spec().goal, budget_tokens=20000)

    assert len(store.events) == before_events
    assert len(store.artifacts) == before_artifacts
    assert len(store.snapshots) == before_snapshots
    assert TERMINAL_STATUSES  # 只是让导入不为空
