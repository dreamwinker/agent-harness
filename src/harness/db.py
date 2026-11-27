"""db.py — 连接池与迁移执行。

负责：建/取连接池、按文件名顺序应用 migrations/*.sql、记录已应用版本。
不负责：事务边界的选择（那是 store 的职责）、重试与超时策略。

`python -m harness.db migrate` 是 AGENTS.md §9 指定的入口，因此本模块可被执行。
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from .config import load_settings

MIGRATIONS_DIR = Path(__file__).with_name("migrations")


def _reject_proactor_loop() -> None:
    """Windows 上默认的 ProactorEventLoop 不支持 psycopg 的异步 socket 就绪检查。

    不拦截的话，症状是"连不上库 + 10 秒后 PoolTimeout"，极难往事件循环上想。
    这里直接把原因和修法说出来（cli/_run_async 与 tests/conftest.py 都用 SelectorEventLoop）。
    """
    proactor = getattr(asyncio, "ProactorEventLoop", None)
    if proactor is None:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:  # 没有运行中的循环，交给上层
        return
    if isinstance(loop, proactor):
        raise RuntimeError(
            "psycopg 异步模式不支持 ProactorEventLoop：请用 "
            "asyncio.run(coro, loop_factory=asyncio.SelectorEventLoop)"
        )


async def make_pool(dsn: str, *, max_size: int = 8) -> AsyncConnectionPool:
    """建一个已打开的连接池。

    row_factory=dict_row 在这里统一设置：store 里所有 SQL 都按列名取字段，
    比位置索引抗"多查一列"的改动。

    池由调用方持有并负责 close（Store 就是这么做的），所以这里不是全局单例：
    测试要连 harness_test 库，全局池会让两条 DSN 互相串。
    """
    _reject_proactor_loop()
    pool: AsyncConnectionPool = AsyncConnectionPool(
        dsn,
        min_size=1,
        max_size=max_size,
        kwargs={"row_factory": dict_row},
        # open=False：构造即打开在 dev 模式下会触发告警，且拿不到 open 的异常点。
        open=False,
        timeout=10,
    )
    await pool.open()
    await pool.wait(timeout=10)
    return pool


async def migrate(dsn: str | None = None) -> list[str]:
    """按文件名顺序应用迁移，返回本次新应用的版本列表（幂等）。"""
    conninfo = dsn or load_settings().database_url
    applied: list[str] = []
    async with await psycopg.AsyncConnection.connect(
        conninfo, autocommit=True, connect_timeout=5
    ) as conn:
        await conn.execute(
            """
            create table if not exists schema_migrations (
              version    text primary key,
              applied_at timestamptz not null default now()
            )
            """
        )
        cursor = await conn.execute("select version from schema_migrations")
        done = {row[0] for row in await cursor.fetchall()}
        for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
            if path.name in done:
                continue
            sql = path.read_text(encoding="utf-8")
            async with conn.transaction():
                # 两个 migrate 同时跑时，只有一个能拿到锁；另一个进来时上面的 done 已过期，
                # 所以这里必须重新检查一次，否则会对同一版本重复执行 DDL。
                await conn.execute("select pg_advisory_xact_lock(hashtext('harness.migrate'))")
                current = await (
                    await conn.execute(
                        "select 1 from schema_migrations where version = %s", (path.name,)
                    )
                ).fetchone()
                if current is not None:
                    continue
                await conn.execute(sql)
                await conn.execute(
                    "insert into schema_migrations (version) values (%s)", (path.name,)
                )
            applied.append(path.name)
    return applied


def _main(argv: list[str]) -> int:
    if not argv or argv[0] != "migrate":
        sys.stderr.write("用法: python -m harness.db migrate\n")
        return 2
    try:
        applied = asyncio.run(migrate(), loop_factory=asyncio.SelectorEventLoop)
    except psycopg.OperationalError as exc:
        sys.stderr.write(
            f"连不上数据库: {exc}\n"
            "先 docker compose up -d db 并等 docker compose ps 显示 healthy，"
            "或检查 DATABASE_URL（默认 postgresql://harness:harness@127.0.0.1:5433/harness）\n"
        )
        return 3
    if applied:
        sys.stdout.write("applied: " + ", ".join(applied) + "\n")
    else:
        sys.stdout.write("already up to date\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
