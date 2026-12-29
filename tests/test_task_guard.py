"""Real PostgreSQL ownership, disconnection and stale projection tests."""

import asyncio

import pytest

from harness.fsm import EventKind, TaskStatus
from harness.store import Store, TaskConflict

pytestmark = pytest.mark.db


async def test_guard_excludes_second_driver_but_not_other_tasks(store: Store) -> None:
    task = await store.create_task("first", 100)
    other = await store.create_task("second", 100)
    async with store.task_guard(task.id):
        with pytest.raises(TaskConflict):
            async with store.task_guard(task.id.upper()):
                pytest.fail("second writer entered")
        async with store.task_guard(other.id):
            await store.append_event(other.id, EventKind.NOTE, {}, expected_seq=0)
        await store.append_event(task.id, EventKind.NOTE, {}, expected_seq=0)
    async with store.task_guard(task.id):
        with pytest.raises(TaskConflict):
            await store.append_event(
                task.id, EventKind.NOTE, {}, task_status=TaskStatus.FAILED, expected_seq=0
            )
        current = await store.get_task(task.id)
        assert current is not None and current.status == TaskStatus.CREATED
        assert await store.last_seq(task.id) == 1


async def test_lost_session_cannot_commit_late_effect(store: Store) -> None:
    task = await store.create_task("late", 100)
    async with store.task_guard(task.id):
        assert await store.begin_effect(task.id, "write")
        async with store.writer(task.id) as session:
            await session.close()
        async with store.task_guard(task.id):
            await store.finish_effect(task.id, "write", {"source": "new"})
        with pytest.raises(TaskConflict):
            await store.finish_effect(task.id, "write", {"source": "old"})
        with pytest.raises(TaskConflict):
            await store.append_event(task.id, EventKind.NOTE, {}, expected_seq=0)
    effect = await store.get_effect(task.id, "write")
    assert effect is not None and effect.result == {"source": "new"}
    assert await store.last_seq(task.id) == 0


async def test_guard_released_on_cancellation(store: Store) -> None:
    task = await store.create_task("cancel", 100)
    entered = asyncio.Event()

    async def driver() -> None:
        async with store.task_guard(task.id):
            entered.set()
            await asyncio.Event().wait()

    owner = asyncio.create_task(driver())
    await asyncio.wait_for(entered.wait(), 5)
    owner.cancel()
    with pytest.raises(asyncio.CancelledError):
        await owner
    async with store.task_guard(task.id):
        assert await store.last_seq(task.id) == 0
