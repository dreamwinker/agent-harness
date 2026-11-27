"""store.py — 事件、快照、artifact、任务的持久化。

负责：seq 分配（advisory lock）、事件追加与读取、快照读写、artifact 存取、任务状态更新。
不负责：业务语义（fsm/runtime 决定"该不该"），也不做状态机校验——校验只有一处，
在 fsm.py；store 只负责把已经合法的决定如实写下去。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Self

import psycopg
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from . import artifacts
from .db import make_pool
from .fsm import EventKind, TaskStatus


@dataclass(frozen=True, slots=True)
class TaskRow:
    id: str
    goal: str
    status: TaskStatus
    budget_tokens: int | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class EventRow:
    task_id: str
    seq: int
    kind: EventKind
    payload: dict[str, Any]
    idem_key: str | None
    created_at: datetime


def _dict_row(raw: Any) -> dict[str, Any]:
    """把游标行收窄成 dict。

    psycopg 的行类型取决于连接池的 row_factory，而类型签名里看不出这一点；
    真拿到 tuple 说明池建错了，这里立刻炸比后面 row["id"] 抛 TypeError 更好查。
    """
    if not isinstance(raw, dict):
        raise TypeError(f"期望 dict 行，实际是 {type(raw).__name__}：检查连接池的 row_factory")
    return raw


def _task_from_row(row: dict[str, Any]) -> TaskRow:
    return TaskRow(
        id=str(row["id"]),
        goal=str(row["goal"]),
        status=TaskStatus(row["status"]),
        budget_tokens=row["budget_tokens"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _event_from_row(row: dict[str, Any]) -> EventRow:
    return EventRow(
        task_id=str(row["task_id"]),
        seq=int(row["seq"]),
        kind=EventKind(row["kind"]),
        payload=row["payload"],
        idem_key=row["idem_key"],
        created_at=row["created_at"],
    )


class Store:
    def __init__(self, pool: AsyncConnectionPool) -> None:
        self._pool = pool

    @classmethod
    async def connect(cls, dsn: str) -> Self:
        return cls(await make_pool(dsn))

    async def aclose(self) -> None:
        await self._pool.close()

    async def ping(self) -> None:
        """探活：让"连不上库"在 CLI 的第一秒就报出来，而不是跑到一半。"""
        async with self._pool.connection() as conn:
            await conn.execute("select 1")

    # ------------------------------------------------------------------ 任务
    async def create_task(self, goal: str, budget_tokens: int | None = None) -> TaskRow:
        row_id = str(uuid.uuid4())
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                """
                insert into tasks (id, goal, status, budget_tokens)
                values (%s, %s, %s, %s)
                returning id, goal, status, budget_tokens, created_at, updated_at
                """,
                (row_id, goal, TaskStatus.CREATED.value, budget_tokens),
            )
            raw = await cursor.fetchone()
        if raw is None:  # pragma: no cover - returning 一定有一行
            raise RuntimeError("insert ... returning 没有返回行")
        return _task_from_row(_dict_row(raw))

    async def get_task(self, task_id: str) -> TaskRow | None:
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                """
                select id, goal, status, budget_tokens, created_at, updated_at
                from tasks where id = %s
                """,
                (task_id,),
            )
            raw = await cursor.fetchone()
        return None if raw is None else _task_from_row(_dict_row(raw))

    async def set_status(self, task_id: str, status: TaskStatus) -> None:
        async with self._pool.connection() as conn:
            await conn.execute(
                "update tasks set status = %s, updated_at = now() where id = %s",
                (status.value, task_id),
            )

    # ------------------------------------------------------------------ 事件
    async def append_event(
        self,
        task_id: str,
        kind: EventKind,
        payload: dict[str, Any],
        idem_key: str | None = None,
    ) -> int:
        """追加一条事件，返回新 seq。

        seq 的连续性靠 pg_advisory_xact_lock(task_id)：同一任务的并发追加被串行化，
        事务结束时锁自动释放。不用 DB sequence 是因为它全局递增，会在每个任务内留空洞。
        """
        if not isinstance(kind, EventKind):
            # 传进来裸字符串是调用方的 bug；报清楚类型，别让它在下面变成
            # "str has no attribute value" 这种看不出源头的 AttributeError。
            raise TypeError(f"kind 必须是 EventKind，收到 {type(kind).__name__}: {kind!r}")
        async with self._pool.connection() as conn, conn.transaction():
            await conn.execute("select pg_advisory_xact_lock(hashtext(%s)::bigint)", (task_id,))
            cursor = await conn.execute(
                "select coalesce(max(seq), 0) + 1 as next_seq from events where task_id = %s",
                (task_id,),
            )
            raw = await cursor.fetchone()
            if raw is None:  # pragma: no cover - 聚合查询一定有一行
                raise RuntimeError("seq 查询没有返回行")
            seq = int(_dict_row(raw)["next_seq"])
            await conn.execute(
                """
                insert into events (task_id, seq, kind, payload, idem_key)
                values (%s, %s, %s, %s, %s)
                """,
                (task_id, seq, kind.value, Jsonb(payload), idem_key),
            )
        return seq

    async def list_events(self, task_id: str, since_seq: int = 0) -> list[EventRow]:
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                """
                select task_id, seq, kind, payload, idem_key, created_at
                from events where task_id = %s and seq > %s order by seq
                """,
                (task_id, since_seq),
            )
            rows = await cursor.fetchall()
        return [_event_from_row(_dict_row(row)) for row in rows]

    async def last_seq(self, task_id: str) -> int:
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                "select coalesce(max(seq), 0) as seq from events where task_id = %s", (task_id,)
            )
            raw = await cursor.fetchone()
        if raw is None:  # pragma: no cover
            raise RuntimeError("seq 查询没有返回行")
        return int(_dict_row(raw)["seq"])

    # ------------------------------------------------------------------ 快照
    async def save_snapshot(self, task_id: str, seq: int, state: dict[str, Any]) -> None:
        async with self._pool.connection() as conn:
            await conn.execute(
                """
                insert into snapshots (task_id, seq, state) values (%s, %s, %s)
                on conflict (task_id, seq) do nothing
                """,
                (task_id, seq, Jsonb(state)),
            )

    async def latest_snapshot(self, task_id: str) -> tuple[int, dict[str, Any]] | None:
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                "select seq, state from snapshots where task_id = %s order by seq desc limit 1",
                (task_id,),
            )
            raw = await cursor.fetchone()
        if raw is None:
            return None
        row = _dict_row(raw)
        return int(row["seq"]), row["state"]

    # --------------------------------------------------------------- artifact
    async def put_artifact(self, kind: str, payload: Any) -> str:
        """按内容寻址写入。同 hash 已存在就什么都不做——这正是"同内容同键"的落地。"""
        digest = artifacts.content_hash(payload)
        async with self._pool.connection() as conn:
            await conn.execute(
                """
                insert into artifacts (hash, kind, payload) values (%s, %s, %s)
                on conflict (hash) do nothing
                """,
                (digest, kind, Jsonb(payload)),
            )
        return digest

    async def get_artifact(self, digest: str) -> Any | None:
        async with self._pool.connection() as conn:
            cursor = await conn.execute("select payload from artifacts where hash = %s", (digest,))
            raw = await cursor.fetchone()
        return None if raw is None else _dict_row(raw)["payload"]


async def open_store(dsn: str) -> Store:
    # 先用一条独立连接探活：连接被拒是立刻返回的（毫秒级），
    # 而连接池在库没起来时会一直重试到 PoolTimeout（默认 10 秒），
    # 让人以为"程序卡住了"。探活失败时连池都不用建。
    probe = await psycopg.AsyncConnection.connect(dsn, connect_timeout=5)
    await probe.close()

    store = await Store.connect(dsn)
    try:
        await store.ping()
    except Exception:
        await store.aclose()
        raise
    return store


__all__ = ["EventRow", "Store", "TaskRow", "open_store"]
