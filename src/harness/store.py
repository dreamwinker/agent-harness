"""store.py — 事件、快照、artifact、任务的持久化。

负责：seq 分配（advisory lock）、事件追加与读取、快照读写、artifact 存取、任务状态更新、
审批落库。
不负责：业务语义（fsm/runtime 决定"该不该"），也不做状态机校验——校验只有一处，
在 fsm.py；store 只负责把已经合法的决定如实写下去。
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Self

import psycopg
from psycopg.rows import dict_row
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
    # 任务输入的完整快照（工具白名单、步数上限、模型名…）。恢复时要靠它重建
    # 等价的 llm_request，否则 idem_key 会变、replay 必然分叉。
    spec: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class EffectRow:
    """副作用幂等表的一行。

    intent_at 是"打算做"，applied_at 是"做完了"。两者之间被杀掉，就是
    "不确定到底做没做"——这种情况绝不能重跑，只能交给 VERIFY 决策。
    """

    task_id: str
    idem_key: str
    intent_at: datetime
    applied_at: datetime | None
    result: Any | None
    version: int = 1
    retry_authorized: bool = False
    reconciliation: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class EventRow:
    task_id: str
    seq: int
    kind: EventKind
    payload: dict[str, Any]
    idem_key: str | None
    created_at: datetime


@dataclass(frozen=True, slots=True)
class ApprovalRow:
    """一次人工审批。seq 指向触发它的 approval_request 事件，两者必须对得上。

    args 存的是"人类当时看到的参数"而不是事后重新解析的结果——审批的语义是
    "批准这一份具体参数"，模型后续再改参数必须重新走审批。
    """

    id: str
    task_id: str
    seq: int
    tool: str
    args: dict[str, Any]
    risk: str
    status: str
    decided_by: str | None
    decided_at: datetime | None
    expires_at: datetime | None


@dataclass(frozen=True, slots=True)
class ApprovalRequestWrite:
    """与 approval_request 事件在同一事务中写入的审批行数据。"""

    approval_id: str
    tool: str
    args: dict[str, Any]
    risk: str
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class ReconciliationWrite:
    """与核对事件在同一事务中更新的副作用台账。"""

    idem_key: str
    expected_version: int
    applied: bool
    retry_authorized: bool
    result: Any | None = None
    reconciliation: dict[str, Any] | None = None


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
        spec=row["spec"],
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


def _effect_from_row(row: dict[str, Any]) -> EffectRow:
    return EffectRow(
        task_id=str(row["task_id"]),
        idem_key=str(row["idem_key"]),
        intent_at=row["intent_at"],
        applied_at=row["applied_at"],
        result=row["result"],
        version=int(row["version"]),
        retry_authorized=bool(row["retry_authorized"]),
        reconciliation=row["reconciliation"],
    )


def _approval_from_row(row: dict[str, Any]) -> ApprovalRow:
    return ApprovalRow(
        id=str(row["id"]),
        task_id=str(row["task_id"]),
        seq=int(row["seq"]),
        tool=str(row["tool"]),
        args=row["args"],
        risk=str(row["risk"]),
        status=str(row["status"]),
        decided_by=row["decided_by"],
        decided_at=row["decided_at"],
        expires_at=row["expires_at"],
    )


class ApprovalError(RuntimeError):
    """审批相关的业务错误。CLI 捕获它给人话，不把栈丢给用户。"""


class ApprovalNotFound(ApprovalError):
    """审批 id 不存在（或已被别的库清掉）。"""


class ApprovalNotPending(ApprovalError):
    """审批已经被决定过；重复决定必须报错，不能悄悄覆盖第一次的判断。"""


class TaskConflict(RuntimeError):
    """Another driver owns the task or advanced its event stream."""


class Store:
    def __init__(self, pool: AsyncConnectionPool) -> None:
        self._pool = pool
        self._guard: ContextVar[tuple[str, psycopg.AsyncConnection[Any]] | None] = ContextVar(
            "task_guard", default=None
        )

    @asynccontextmanager
    async def task_guard(self, task_id: str) -> AsyncIterator[None]:
        # Two-int advisory keys never overlap the bigint transaction lock.
        # Closing this dedicated session releases its lock even on cancellation.
        dsn = self._pool.conninfo
        if not isinstance(dsn, str):
            raise TypeError("task_guard requires a static connection string")
        async with await psycopg.AsyncConnection.connect(
            dsn, autocommit=True, row_factory=dict_row, connect_timeout=10
        ) as conn:
            row = await (
                await conn.execute(
                    "select pg_try_advisory_lock(41302, hashtext(%s::uuid::text)) as owned",
                    (task_id,),
                )
            ).fetchone()
            if not row or not row["owned"]:
                raise TaskConflict(f"task {task_id} is already running")
            token = self._guard.set((task_id, conn))
            try:
                yield
            finally:
                self._guard.reset(token)

    @asynccontextmanager
    async def writer(self, task_id: str) -> AsyncIterator[psycopg.AsyncConnection[Any]]:
        # A disconnected driver must never silently reacquire a pooled writer.
        active = self._guard.get()
        if active is None:
            async with self._pool.connection() as conn:
                yield conn
            return
        owner, session = active
        if uuid.UUID(owner) != uuid.UUID(task_id) or session.closed:
            raise TaskConflict(f"lost ownership of task {task_id}")
        yield session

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
    async def create_task(
        self,
        goal: str,
        budget_tokens: int | None = None,
        spec: dict[str, Any] | None = None,
    ) -> TaskRow:
        row_id = str(uuid.uuid4())
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                """
                insert into tasks (id, goal, status, budget_tokens, spec)
                values (%s, %s, %s, %s, %s)
                returning id, goal, status, budget_tokens, created_at, updated_at, spec
                """,
                (row_id, goal, TaskStatus.CREATED.value, budget_tokens, Jsonb(spec or {})),
            )
            raw = await cursor.fetchone()
        if raw is None:  # pragma: no cover - returning 一定有一行
            raise RuntimeError("insert ... returning 没有返回行")
        return _task_from_row(_dict_row(raw))

    async def get_task(self, task_id: str) -> TaskRow | None:
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                """
                select id, goal, status, budget_tokens, created_at, updated_at, spec
                from tasks where id = %s
                """,
                (task_id,),
            )
            raw = await cursor.fetchone()
        return None if raw is None else _task_from_row(_dict_row(raw))

    async def newest_task(self) -> TaskRow | None:
        """最近创建的任务。

        demo 与证据脚本都要"等子进程把任务建出来"，靠 id 预生成做不到（id 在子进程里生成），
        所以这里按 created_at 倒序取一条；created_at 相同再按 id 兜底，保证顺序稳定。
        """
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                """
                select id, goal, status, budget_tokens, created_at, updated_at, spec
                from tasks order by created_at desc, id desc limit 1
                """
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
        *,
        task_status: TaskStatus | None = None,
        approval: ApprovalRequestWrite | None = None,
        reconciliation: ReconciliationWrite | None = None,
        expected_seq: int | None = None,
    ) -> int:
        """原子追加事件，并同步任务状态投影及可选审批行。

        seq 的连续性靠 pg_advisory_xact_lock(task_id)：同一任务的追加被串行化。
        事件、tasks.status 与审批行在同一事务里提交，避免崩溃留下"有审批请求事件、
        却没有可供 approve 命令操作的审批行"这类半状态。
        """
        if not isinstance(kind, EventKind):
            raise TypeError(f"kind 必须是 EventKind，收到 {type(kind).__name__}: {kind!r}")
        if approval is not None and kind is not EventKind.APPROVAL_REQUEST:
            raise ValueError("approval 只能与 APPROVAL_REQUEST 事件一起写入")
        if reconciliation is not None and (kind is not EventKind.NOTE or task_status is None):
            raise ValueError("核对台账更新需要核对事件和任务状态")
        async with self.writer(task_id) as conn, conn.transaction():
            await conn.execute(
                "select pg_advisory_xact_lock(hashtext(%s::uuid::text)::bigint)", (task_id,)
            )
            cursor = await conn.execute(
                "select coalesce(max(seq), 0) + 1 as next_seq from events where task_id = %s",
                (task_id,),
            )
            raw = await cursor.fetchone()
            if raw is None:  # pragma: no cover - 聚合查询一定有一行
                raise RuntimeError("seq 查询没有返回行")
            seq = int(_dict_row(raw)["next_seq"])
            if expected_seq is not None and seq != expected_seq + 1:
                raise TaskConflict(f"task {task_id}: expected {expected_seq}, found {seq - 1}")
            await conn.execute(
                """
                insert into events (task_id, seq, kind, payload, idem_key)
                values (%s, %s, %s, %s, %s)
                """,
                (task_id, seq, kind.value, Jsonb(payload), idem_key),
            )
            if task_status is not None:
                await conn.execute(
                    "update tasks set status = %s, updated_at = now() where id = %s",
                    (task_status.value, task_id),
                )
            if reconciliation is not None:
                await self._write_reconciliation(conn, task_id, reconciliation)
            if approval is not None:
                await conn.execute(
                    """
                    insert into approvals (id, task_id, seq, tool, args, risk, status, expires_at)
                    values (%s, %s, %s, %s, %s, %s, 'pending', %s)
                    """,
                    (
                        approval.approval_id,
                        task_id,
                        seq,
                        approval.tool,
                        Jsonb(approval.args),
                        approval.risk,
                        approval.expires_at,
                    ),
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
        async with self.writer(task_id) as conn:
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

    # ------------------------------------------------------------------ 副作用
    async def begin_effect(self, task_id: str, idem_key: str) -> bool:
        """登记"打算执行"。返回 True 表示这是第一次，可以放手去执行。

        返回 False 说明这个 idem_key 之前已经登记过——可能是上次跑到一半被杀，
        也可能是在重试。两种情况都不该盲目再执行一次。
        """
        async with self.writer(task_id) as conn:
            cursor = await conn.execute(
                """
                insert into effects (task_id, idem_key) values (%s, %s)
                on conflict (task_id, idem_key) do nothing
                """,
                (task_id, idem_key),
            )
            return cursor.rowcount == 1

    async def finish_effect(
        self, task_id: str, idem_key: str, result: Any, *, expected_version: int | None = None
    ) -> None:
        """补上 applied_at。`applied_at is null` 是故意的：重复调用不会改写时间戳，
        否则"到底什么时候真正生效"会被最后一次重试覆盖掉。"""
        async with self.writer(task_id) as conn:
            cursor = await conn.execute(
                """
                update effects set applied_at = now(), result = %s, version = version + 1
                where task_id = %s and idem_key = %s and applied_at is null
                  and (%s::bigint is null or version = %s)
                  and not retry_authorized
                """,
                (Jsonb(result), task_id, idem_key, expected_version, expected_version),
            )
            if expected_version is not None and cursor.rowcount != 1:
                raise TaskConflict(f"task {task_id}: effect receipt version changed")

    async def claim_effect_retry(
        self, task_id: str, idem_key: str, *, expected_version: int, requires_authorization: bool
    ) -> int:
        """在发起调用前提交新尝试并消耗写入重试授权。"""
        async with self.writer(task_id) as conn:
            cursor = await conn.execute(
                """
                update effects
                set intent_at = now(), version = version + 1, retry_authorized = false
                where task_id = %s and idem_key = %s and version = %s and applied_at is null
                  and (not %s or retry_authorized)
                """,
                (task_id, idem_key, expected_version, requires_authorization),
            )
            if cursor.rowcount != 1:
                raise TaskConflict(f"task {task_id}: effect retry version changed")
        return expected_version + 1

    async def _write_reconciliation(
        self,
        conn: psycopg.AsyncConnection[Any],
        task_id: str,
        change: ReconciliationWrite,
    ) -> None:
        cursor = await conn.execute(
            """
            update effects
            set applied_at = case when %s then now() else null end,
                result = %s, reconciliation = %s, version = version + 1, retry_authorized = %s
            where task_id = %s and idem_key = %s and version = %s and applied_at is null
            """,
            (
                change.applied,
                Jsonb(change.result) if change.applied else None,
                Jsonb(change.reconciliation) if change.reconciliation is not None else None,
                change.retry_authorized,
                task_id,
                change.idem_key,
                change.expected_version,
            ),
        )
        if cursor.rowcount != 1:
            raise TaskConflict(f"task {task_id}: effect reconciliation version changed")

    async def get_effect(self, task_id: str, idem_key: str) -> EffectRow | None:
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                """
                select task_id, idem_key, intent_at, applied_at, result, version,
                       retry_authorized, reconciliation
                from effects where task_id = %s and idem_key = %s
                """,
                (task_id, idem_key),
            )
            raw = await cursor.fetchone()
        return None if raw is None else _effect_from_row(_dict_row(raw))

    async def list_effects(self, task_id: str) -> list[EffectRow]:
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                """
                select task_id, idem_key, intent_at, applied_at, result, version,
                       retry_authorized, reconciliation
                from effects where task_id = %s order by intent_at
                """,
                (task_id,),
            )
            rows = await cursor.fetchall()
        return [_effect_from_row(_dict_row(row)) for row in rows]

    async def pending_effects(self, task_id: str) -> list[EffectRow]:
        """有 intent、没 applied 的行：恢复时唯一需要人（或 VERIFY）拍板的地方。"""
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                """
                select task_id, idem_key, intent_at, applied_at, result, version,
                       retry_authorized, reconciliation
                from effects where task_id = %s and applied_at is null order by intent_at
                """,
                (task_id,),
            )
            rows = await cursor.fetchall()
        return [_effect_from_row(_dict_row(row)) for row in rows]

    # ------------------------------------------------------------------ 审批
    async def request_approval(
        self,
        task_id: str,
        seq: int,
        tool: str,
        args: dict[str, Any],
        risk: str,
        expires_at: datetime,
        *,
        approval_id: str | None = None,
    ) -> ApprovalRow:
        """登记一次待审批。seq 由调用方传入，必须是 approval_request 事件的 seq。

        不在 store 里自己生成 seq：事件和审批行必须指向同一个点，否则恢复时无法
        判断"这条审批对应的是哪一次请求"。approval_id 允许调用方预先生成，是为了
        先把 id 写进事件 payload，再落库时保持一致。
        """
        row_id = approval_id or str(uuid.uuid4())
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                """
                insert into approvals (id, task_id, seq, tool, args, risk, status, expires_at)
                values (%s, %s, %s, %s, %s, %s, 'pending', %s)
                returning id, task_id, seq, tool, args, risk, status,
                          decided_by, decided_at, expires_at
                """,
                (row_id, task_id, seq, tool, Jsonb(args), risk, expires_at),
            )
            raw = await cursor.fetchone()
        if raw is None:  # pragma: no cover - returning 一定有一行
            raise RuntimeError("insert ... returning 没有返回行")
        return _approval_from_row(_dict_row(raw))

    async def get_approval(self, approval_id: str) -> ApprovalRow | None:
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                """
                select id, task_id, seq, tool, args, risk, status,
                       decided_by, decided_at, expires_at
                from approvals where id = %s
                """,
                (approval_id,),
            )
            raw = await cursor.fetchone()
        return None if raw is None else _approval_from_row(_dict_row(raw))

    async def pending_approval(self, task_id: str) -> ApprovalRow | None:
        """任务当前待决定的那条审批。正常流程里同一任务最多一条 pending。"""
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                """
                select id, task_id, seq, tool, args, risk, status,
                       decided_by, decided_at, expires_at
                from approvals
                where task_id = %s and status = 'pending'
                order by seq desc limit 1
                """,
                (task_id,),
            )
            raw = await cursor.fetchone()
        return None if raw is None else _approval_from_row(_dict_row(raw))

    async def decide_approval(
        self, approval_id: str, approved: bool, decided_by: str
    ) -> ApprovalRow:
        """把 pending 一次性改成 approved/rejected。

        更新条件里带 status = 'pending'，让数据库替我们做并发仲裁：两个终端同时
        approve，只有一个能更新到行，另一个会看到 0 行并收到明确的报错。
        """
        status = "approved" if approved else "rejected"
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                """
                update approvals
                set status = %s, decided_by = %s, decided_at = now()
                where id = %s and status = 'pending'
                returning id, task_id, seq, tool, args, risk, status,
                          decided_by, decided_at, expires_at
                """,
                (status, decided_by, approval_id),
            )
            raw = await cursor.fetchone()
        if raw is not None:
            return _approval_from_row(_dict_row(raw))
        existing = await self.get_approval(approval_id)
        if existing is None:
            raise ApprovalNotFound(f"没有这个审批：{approval_id}")
        raise ApprovalNotPending(
            f"审批 {approval_id} 已经是 {existing.status}（由 {existing.decided_by or '未知'} 决定），"
            "不能重复决定"
        )

    async def list_approvals(self, task_id: str) -> list[ApprovalRow]:
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                """
                select id, task_id, seq, tool, args, risk, status,
                       decided_by, decided_at, expires_at
                from approvals where task_id = %s order by seq
                """,
                (task_id,),
            )
            rows = await cursor.fetchall()
        return [_approval_from_row(_dict_row(row)) for row in rows]

    async def list_pending_approvals(self) -> list[ApprovalRow]:
        """所有"任务确实卡在 waiting_approval"的 pending 审批，供 harness pending 用。

        只按 approvals.status 过滤是不够的：任务可能已经被别的路径收尾，留下一条
        永远不会被消费的 pending 行；这里 join tasks 保证列出来的都能被 approve。
        """
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                """
                select a.id, a.task_id, a.seq, a.tool, a.args, a.risk, a.status,
                       a.decided_by, a.decided_at, a.expires_at
                from approvals a
                join tasks t on t.id = a.task_id
                where a.status = 'pending' and t.status = %s
                order by a.expires_at nulls last, a.seq
                """,
                (TaskStatus.WAITING_APPROVAL.value,),
            )
            rows = await cursor.fetchall()
        return [_approval_from_row(_dict_row(row)) for row in rows]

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


__all__ = [
    "ApprovalError",
    "ApprovalNotFound",
    "ApprovalNotPending",
    "ApprovalRow",
    "EffectRow",
    "EventRow",
    "Store",
    "TaskRow",
    "open_store",
]
