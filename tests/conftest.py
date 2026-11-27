"""pytest 公共夹具。

DB 测试的规矩：连不上 PostgreSQL 就 skip，并且明确写出跳过了什么。
"跳过"和"通过"在报告里必须一眼能分开——否则没有数据库的机器上也能得到一片绿。
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from collections.abc import AsyncIterator, Coroutine, Iterator
from typing import Any

import psycopg
import pytest
import pytest_asyncio

from harness.db import migrate
from harness.obs import _logger
from harness.store import Store, open_store
from harness.tools import builtin
from harness.tools.registry import REGISTRY, Tool

# 子进程（test_resume 起的 CLI）在 Windows 上写管道时默认用 GBK，而测试按 UTF-8
# 解码；不统一的话，所有中文断言都会变成乱码失败。setdefault 不覆盖用户显式设置。
os.environ.setdefault("PYTHONUTF8", "1")

# Windows 默认的 ProactorEventLoop 不支持 psycopg 的异步 socket 就绪检查。
# 不设这一行，所有 DB 用例都会在 10 秒后以 PoolTimeout 失败而不是通过。
if sys.platform == "win32":  # pragma: no cover - 平台相关
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

DEFAULT_DSN = "postgresql://harness:harness@127.0.0.1:5433/harness_test"


def _run_async[T](coro: Coroutine[Any, Any, T]) -> T:
    """与 cli._run_async 同款：SelectorEventLoop 才支持 psycopg 异步。"""
    return asyncio.run(coro, loop_factory=asyncio.SelectorEventLoop)


@pytest.fixture(autouse=True)
def _quiet_logs() -> Iterator[None]:
    """默认把 harness 日志压到 CRITICAL：运行时日志是好东西，但不该淹掉测试报告。

    需要看日志的用例（test_obs.py）自己调 configure()，不受这个夹具影响。
    """
    previous = _logger.level
    _logger.setLevel(logging.CRITICAL)
    try:
        yield
    finally:
        _logger.setLevel(previous)


def _admin_dsn(dsn: str) -> str:
    """把 DSN 的库名换成 postgres，用来建测试库。"""
    base, _, _ = dsn.rpartition("/")
    return f"{base}/postgres"


def _ensure_database(dsn: str) -> None:
    name = dsn.rsplit("/", 1)[-1].split("?")[0]
    with psycopg.connect(_admin_dsn(dsn), connect_timeout=2, autocommit=True) as conn:
        exists = conn.execute("select 1 from pg_database where datname = %s", (name,)).fetchone()
        if exists is None:
            conn.execute(f'create database "{name}"')


@pytest.fixture(scope="session")
def test_dsn() -> str:
    dsn = os.environ.get("HARNESS_TEST_DATABASE_URL") or DEFAULT_DSN
    try:
        _ensure_database(dsn)
    except psycopg.OperationalError as exc:
        pytest.skip(f"PostgreSQL 不可用（{exc.__class__.__name__}）：先 docker compose up -d db")
    _run_async(migrate(dsn))
    return dsn


@pytest_asyncio.fixture
async def store(test_dsn: str) -> AsyncIterator[Store]:
    instance = await open_store(test_dsn)
    # 每个用例都从空表开始：事件表只增不减，残留数据会让 seq 断言变成偶然通过。
    async with instance._pool.connection() as conn:
        await conn.execute(
            "truncate events, snapshots, artifacts, approvals, effects, tasks restart identity"
        )
    try:
        yield instance
    finally:
        await instance.aclose()


@pytest.fixture
def write_file_tool() -> Iterator[tuple[Tool, list[dict[str, Any]]]]:
    """临时顶替中风险 write_file，供审批测试使用。

    builtin 里有真的 write_file（真的写盘），这里用一个"只记调用、不落盘"的替身：
    审批测试关心的是"批准前有没有 tool_call"，不是文件内容，替身让测试不产生副作用。
    直接改 REGISTRY 而不是调 register（会撞名），同时把名字塞进 _REGISTERED，
    否则 cli 里的 register_builtin_tools() 会再注册一次并抛"already registered"。
    用完后恢复原值，避免污染同进程里的其他测试。
    """
    calls: list[dict[str, Any]] = []
    previous = REGISTRY.get("write_file")

    def handler(args: Any) -> dict[str, Any]:
        payload = dict(args)
        calls.append(payload)
        return {"path": payload["path"], "bytes": len(payload["content"].encode("utf-8"))}

    tool = Tool(
        name="write_file",
        description="测试用中风险写文件工具（不落盘）",
        params_schema={
            "type": "object",
            "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
            "required": ["path", "content"],
        },
        risk="medium",
        handler=handler,
    )
    already_marked = "write_file" in builtin._REGISTERED
    REGISTRY["write_file"] = tool
    builtin._REGISTERED.add("write_file")
    try:
        yield tool, calls
    finally:
        if previous is None:
            REGISTRY.pop("write_file", None)
        else:
            REGISTRY["write_file"] = previous
        if not already_marked:
            builtin._REGISTERED.discard("write_file")
