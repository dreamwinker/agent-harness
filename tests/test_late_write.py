"""A cancelled await does not cancel a worker thread or undo a write."""

import asyncio
import threading

import pytest

from harness.fsm import TaskStatus
from harness.llm.mock import MockProvider
from harness.runtime import Runtime, TaskSpec
from harness.store import Store
from harness.tools.registry import Tool

pytestmark = pytest.mark.db


@pytest.mark.parametrize("interrupt", ["timeout", "cancel"])
async def test_late_write_is_never_reissued(
    store: Store, monkeypatch: pytest.MonkeyPatch, interrupt: str
) -> None:
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    writes = []

    def handler(args):
        started.set()
        if not release.wait(15):
            raise RuntimeError("test gate timed out")
        writes.append("receipt")
        finished.set()
        return "receipt"

    def driver():
        tool = Tool(
            "late", "simulated write", {"type": "object"}, "low", handler, side_effect="write"
        )
        return Runtime(
            store,
            MockProvider(script=(("late", {}),)),
            TaskSpec("test", "late", tools=("late",)),
            model="mock",
            registry={"late": tool},
        )

    monkeypatch.setenv("HARNESS_TOOL_TIMEOUT_S", "0.5" if interrupt == "timeout" else "30")
    run = asyncio.create_task(driver().run())
    try:
        assert await asyncio.to_thread(started.wait, 5)
        task = await store.newest_task()
        assert task is not None
        if interrupt == "cancel":
            run.cancel()
            with pytest.raises(asyncio.CancelledError):
                await run
            result = await driver().resume(task.id)
        else:
            result = await run
        assert result.status == TaskStatus.WAITING_RECONCILIATION
        assert not writes
    finally:
        release.set()
    assert await asyncio.to_thread(finished.wait, 5)
    assert len(await store.pending_effects(task.id)) == 1
    assert (await driver().resume(task.id)).status == TaskStatus.WAITING_RECONCILIATION
    assert writes == ["receipt"]
