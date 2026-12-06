"""test_store.py — 需要 PostgreSQL 的持久化测试。

最关键的一条是并发追加：seq 必须从 1 连续无洞。没有 advisory lock 时
"select max(seq)+1" 在并发下会撞唯一键或产生空洞，这条测试就是那个 bug 的哨兵。
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import psycopg
import pytest

from harness import db
from harness.artifacts import content_hash
from harness.fsm import EventKind, TaskStatus
from harness.store import ApprovalRequestWrite, Store

pytestmark = pytest.mark.db


async def test_创建任务与默认状态(store: Store) -> None:
    task = await store.create_task("把测试跑绿", budget_tokens=1000)
    assert task.status is TaskStatus.CREATED
    assert task.budget_tokens == 1000
    fetched = await store.get_task(task.id)
    assert fetched is not None
    assert fetched.id == task.id
    assert fetched.goal == "把测试跑绿"


async def test_未知任务返回None(store: Store) -> None:
    assert await store.get_task("00000000-0000-0000-0000-000000000000") is None


async def test_状态更新(store: Store) -> None:
    task = await store.create_task("x")
    await store.set_status(task.id, TaskStatus.RUNNING)
    fetched = await store.get_task(task.id)
    assert fetched is not None
    assert fetched.status is TaskStatus.RUNNING
    assert fetched.updated_at >= fetched.created_at



async def test_event_and_task_status_commit_together(store: Store) -> None:
    task = await store.create_task("atomic status")
    seq = await store.append_event(
        task.id,
        EventKind.PHASE_ENTER,
        {"phase": "plan"},
        task_status=TaskStatus.RUNNING,
    )
    assert seq == 1
    fetched = await store.get_task(task.id)
    assert fetched is not None
    assert fetched.status is TaskStatus.RUNNING
    assert len(await store.list_events(task.id)) == 1


async def test_approval_event_row_and_status_roll_back_together(store: Store) -> None:
    """审批行写入失败时，事件与 waiting_approval 投影也必须回滚。"""
    task = await store.create_task("atomic approval")
    with pytest.raises(psycopg.Error):
        await store.append_event(
            task.id,
            EventKind.APPROVAL_REQUEST,
            {"tool": "danger", "approval_id": "not-a-uuid"},
            task_status=TaskStatus.WAITING_APPROVAL,
            approval=ApprovalRequestWrite(
                approval_id="not-a-uuid",
                tool="danger",
                args={},
                risk="high",
                expires_at=datetime.now(UTC),
            ),
        )
    fetched = await store.get_task(task.id)
    assert fetched is not None
    assert fetched.status is TaskStatus.CREATED
    assert await store.list_events(task.id) == []
    assert await store.list_approvals(task.id) == []


async def test_seq从1连续(store: Store) -> None:
    task = await store.create_task("seq")
    seqs = [await store.append_event(task.id, EventKind.NOTE, {"i": index}) for index in range(5)]
    assert seqs == [1, 2, 3, 4, 5]
    assert await store.last_seq(task.id) == 5

    events = await store.list_events(task.id)
    assert [event.seq for event in events] == [1, 2, 3, 4, 5]
    assert events[0].kind is EventKind.NOTE
    assert events[0].payload == {"i": 0}


async def test_并发追加200条seq仍连续(store: Store) -> None:
    task = await store.create_task("并发")
    results = await asyncio.gather(
        *(store.append_event(task.id, EventKind.NOTE, {"i": index}) for index in range(200))
    )
    assert sorted(results) == list(range(1, 201))
    events = await store.list_events(task.id)
    assert [event.seq for event in events] == list(range(1, 201))


async def test_每任务seq各自从1开始(store: Store) -> None:
    a = await store.create_task("a")
    b = await store.create_task("b")
    assert await store.append_event(a.id, EventKind.NOTE, {}) == 1
    assert await store.append_event(b.id, EventKind.NOTE, {}) == 1
    assert await store.append_event(a.id, EventKind.NOTE, {}) == 2


async def test_list_events支持增量读取(store: Store) -> None:
    task = await store.create_task("增量")
    for index in range(4):
        await store.append_event(task.id, EventKind.NOTE, {"i": index})
    tail = await store.list_events(task.id, since_seq=2)
    assert [event.seq for event in tail] == [3, 4]


async def test_idem_key落库(store: Store) -> None:
    task = await store.create_task("idem")
    await store.append_event(task.id, EventKind.LLM_REQUEST, {"m": 1}, idem_key="abc123")
    (event,) = await store.list_events(task.id)
    assert event.idem_key == "abc123"


async def test_非法kind被数据库拒绝(store: Store, test_dsn: str) -> None:
    """绕过 fsm 直接写一个非法 kind，必须被 events_kind_check 拦住。

    刻意用裸 SQL 而不是 append_event：要验证的是数据库这一层兜底，
    即"就算有人绕过 store 的 API，坏数据也进不来"。
    """
    task = await store.create_task("坏 kind")
    async with await psycopg.AsyncConnection.connect(test_dsn) as conn:
        with pytest.raises(psycopg.errors.CheckViolation) as excinfo:
            await conn.execute(
                "insert into events (task_id, seq, kind, payload) values (%s, 1, 'deploy', '{}')",
                (task.id,),
            )
    assert "events_kind_check" in str(excinfo.value)


async def test_append_event拒绝裸字符串kind(store: Store) -> None:
    """传错类型要在入口就报清楚，而不是在下面变成 AttributeError。"""
    task = await store.create_task("类型")
    with pytest.raises(TypeError, match="kind 必须是 EventKind"):
        await store.append_event(task.id, "deploy", {})  # type: ignore[arg-type]


async def test_artifact内容寻址去重(store: Store) -> None:
    payload = {"sum": 5}
    first = await store.put_artifact("tool_result", payload)
    second = await store.put_artifact("tool_result", payload)
    assert first == second == content_hash(payload)
    assert await store.get_artifact(first) == payload


async def test_不存在的artifact返回None(store: Store) -> None:
    assert await store.get_artifact("0" * 64) is None


async def test_快照同seq只保留第一份(store: Store) -> None:
    task = await store.create_task("快照")
    seq = await store.append_event(task.id, EventKind.NOTE, {})
    await store.save_snapshot(task.id, seq, {"v": 1})
    await store.save_snapshot(task.id, seq, {"v": 2})
    snapshot = await store.latest_snapshot(task.id)
    assert snapshot is not None
    assert snapshot == (seq, {"v": 1})


async def test_最新快照按seq取(store: Store) -> None:
    task = await store.create_task("快照2")
    for index in range(3):
        seq = await store.append_event(task.id, EventKind.NOTE, {})
        await store.save_snapshot(task.id, seq, {"v": index})
    snapshot = await store.latest_snapshot(task.id)
    assert snapshot == (3, {"v": 2})


async def test_无快照返回None(store: Store) -> None:
    task = await store.create_task("空")
    assert await store.latest_snapshot(task.id) is None


async def test_migrate幂等第二次什么都不做(test_dsn: str) -> None:
    """重复迁移必须是空操作：CI 与本地都会反复跑，重复执行 DDL 会炸。"""
    assert await db.migrate(test_dsn) == []
    assert await db.migrate(test_dsn) == []


def test_main在已迁移时打印already_up_to_date(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], test_dsn: str
) -> None:
    monkeypatch.setenv("DATABASE_URL", test_dsn)
    assert db._main(["migrate"]) == 0
    assert "already up to date" in capsys.readouterr().out


async def test_任务输入快照能存能读(store: Store) -> None:
    """恢复要靠 spec 重建等价的 llm_request；只存 goal 是不够的。"""
    created = await store.create_task("目标", 100, spec={"tools": ["echo"], "model": "mock-1"})
    loaded = await store.get_task(created.id)
    assert loaded is not None
    assert loaded.spec == {"tools": ["echo"], "model": "mock-1"}


async def test_没给spec时是空dict(store: Store) -> None:
    created = await store.create_task("目标", 100)
    assert created.spec == {}


async def test_副作用先intent后applied(store: Store) -> None:
    task = await store.create_task("目标", 100)
    assert await store.begin_effect(task.id, "k1") is True
    assert await store.begin_effect(task.id, "k1") is False  # 第二次不是"第一次"

    pending = await store.pending_effects(task.id)
    assert [e.idem_key for e in pending] == ["k1"]
    assert pending[0].applied_at is None

    await store.finish_effect(task.id, "k1", {"ok": True})
    assert await store.pending_effects(task.id) == []
    done = await store.get_effect(task.id, "k1")
    assert done is not None and done.applied_at is not None
    assert done.result == {"ok": True}

    first_applied = done.applied_at
    await store.finish_effect(task.id, "k1", {"ok": False})  # 不该覆盖已生效的记录
    again = await store.get_effect(task.id, "k1")
    assert again is not None and again.applied_at == first_applied
    assert again.result == {"ok": True}


async def test_副作用按任务隔离(store: Store) -> None:
    a = await store.create_task("A", 100)
    b = await store.create_task("B", 100)
    assert await store.begin_effect(a.id, "same") is True
    assert await store.begin_effect(b.id, "same") is True  # 不同任务互不影响
    assert len(await store.list_effects(a.id)) == 1
    assert await store.get_effect(b.id, "missing") is None
