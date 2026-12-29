"""test_demo.py — `harness demo` 的那条路径：真起进程、真杀、真恢复。

这个用例比别的慢（一次完整的杀+恢复大约 4–6 秒），但它测的是"演示用的那条路"本身：
如果 demo 只靠手工点过，它烂掉时没人会发现。
"""

from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest

from harness.config import load_settings
from harness.demo import DEMO_ATTEMPTS, render_report, run_demo
from harness.fsm import EventKind, TaskStatus
from harness.store import Store, open_store

pytestmark = pytest.mark.db


def test_演示能杀掉并恢复(store: Store, test_dsn: str) -> None:
    settings = replace(load_settings(), database_url=test_dsn)
    progress: list[str] = []

    async def _go() -> tuple[object, Store]:
        own = await open_store(test_dsn)
        try:
            return await run_demo(
                own, settings, attempts=DEMO_ATTEMPTS, progress=progress.append
            ), own
        finally:
            await own.aclose()

    report, _ = asyncio.run(_go())

    assert report.status is TaskStatus.SUCCEEDED
    assert any("强制终止子进程" in message for message in progress)
    assert any("只有 intent" in message for message in progress)
    assert any("Runtime.resume" in message for message in progress)
    assert any("恢复完成" in message for message in progress)
    # 杀点在工具执行中：恢复必须从事件重放开始，而不是从头再跑
    assert report.replayed > 0
    assert report.pending_before_resume >= 1
    # 验证历史键一致。只读工具中断后应实际重试。
    assert report.cache_hit_rate == 1.0
    assert report.events_before_kill >= 5
    # 副作用表里每个 idem_key 只有一行，且最终都 applied
    assert all(
        not (effect.result or {}).get("assumed_applied")
        for effect in report.effects
        if isinstance(effect.result, dict)
    )
    keys = [effect.idem_key for effect in report.effects]
    assert len(keys) == len(set(keys))
    assert all(effect.applied_at is not None for effect in report.effects)
    # 事件的 seq 严格连续，且事件能重放出终态
    seqs = [event.seq for event in report.timeline]
    assert seqs == list(range(1, len(seqs) + 1))
    tool_calls = [e for e in report.timeline if e.kind is EventKind.TOOL_CALL]
    assert len(tool_calls) == 3


def test_演示报表把关键数字都打出来(store: Store, test_dsn: str) -> None:
    settings = replace(load_settings(), database_url=test_dsn)

    async def _go() -> object:
        own = await open_store(test_dsn)
        try:
            return await run_demo(own, settings, attempts=DEMO_ATTEMPTS)
        finally:
            await own.aclose()

    report = asyncio.run(_go())
    lines = render_report(report, summarize=lambda event: event.kind.value)  # type: ignore[arg-type]
    text = "\n".join(lines)
    assert "tool_call" in text
    assert "重放键校验率 100.00%" in text
    assert "终态      succeeded" in text
    assert "重复 idem_key 0 次" in text
    assert text.count("applied") >= 1
