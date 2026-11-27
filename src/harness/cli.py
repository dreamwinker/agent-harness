"""cli.py — 命令行入口。

三个命令对应三种"人要做的事"：把库准备好（init）、跑一次任务（run）、
事后看懂发生了什么（inspect）。没有第四种。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Coroutine
from dataclasses import replace
from pathlib import Path
from typing import Any

import psycopg
import typer
from psycopg_pool import PoolTimeout

from . import __version__
from .config import load_settings
from .db import migrate
from .fsm import EventKind, TaskStatus
from .llm import build_provider
from .llm.provider import ProviderError
from .obs import configure, redact
from .runtime import RunResult, Runtime, TaskSpec
from .store import EventRow, Store, TaskRow, open_store

app = typer.Typer(add_completion=False, help="受控研发 Agent 执行框架（M1）")

DB_UNREACHABLE = (psycopg.OperationalError, PoolTimeout)


def _run_async[T](coro: Coroutine[Any, Any, T]) -> T:
    """同步入口跑异步逻辑，固定用 SelectorEventLoop。

    Windows 默认的 ProactorEventLoop 不支持 psycopg 的异步 socket 就绪检查，
    直接用 asyncio.run() 会得到 "Psycopg cannot use the 'ProactorEventLoop'"，
    再等 10 秒以 PoolTimeout 收场。Selector 在三个平台上都成立（Linux 上本来就是它），
    所以这里不按平台分支。
    """
    return asyncio.run(coro, loop_factory=asyncio.SelectorEventLoop)


def _db_hint(exc: BaseException) -> str:
    """连不上库时给人一句能照做的事，而不是一条 psycopg 堆栈。"""
    return (
        f"连不上数据库（{type(exc).__name__}: {exc}）\n"
        f"  - 起来了吗：docker compose up -d db 然后等 docker compose ps 显示 healthy\n"
        f"  - 地址对不对：DATABASE_URL 默认 postgresql://harness:harness@127.0.0.1:5433/harness"
    )


@app.callback()
def _root() -> None:
    """有 callback 才能让子命令在无子命令时也显示帮助。"""


@app.command()
def version() -> None:
    """打印版本号。"""
    typer.echo(__version__)


@app.command()
def init(dsn: str | None = typer.Option(None, "--dsn", help="覆盖 DATABASE_URL")) -> None:
    """应用数据库迁移（与 `python -m harness.db migrate` 等价）。"""
    try:
        applied = _run_async(migrate(dsn))
    except DB_UNREACHABLE as exc:
        typer.echo(_db_hint(exc), err=True)
        raise typer.Exit(code=3) from exc
    typer.echo("applied: " + ", ".join(applied) if applied else "already up to date")


@app.command()
def run(
    task: Path = typer.Argument(..., exists=True, dir_okay=False, readable=True, help="任务 YAML"),
    provider: str | None = typer.Option(None, "--provider", help="mock|deepseek，覆盖环境变量"),
    budget: int | None = typer.Option(None, "--budget", min=1, help="覆盖 token 预算"),
    max_steps: int | None = typer.Option(None, "--max-steps", min=1, help="覆盖步数上限"),
) -> None:
    """跑一次任务，输出 task_id 与终态。"""
    settings = load_settings()
    configure(settings.log_level)

    spec = TaskSpec.from_yaml(task)
    if budget is not None:
        spec = replace(spec, budget_tokens=budget)
    if max_steps is not None:
        spec = replace(spec, max_steps=max_steps)
    name = (provider or settings.provider).lower()
    if name == "deepseek":
        # 提前失败：M1 没有真实 provider，别让用户以为 key 不对。
        settings.require_api_key()

    async def _run() -> RunResult:
        store: Store = await open_store(settings.database_url)
        try:
            runtime = Runtime(store, build_provider(name), spec, model=settings.model)
            return await runtime.run()
        finally:
            await store.aclose()

    try:
        result = _run_async(_run())
    except DB_UNREACHABLE as exc:
        typer.echo(_db_hint(exc), err=True)
        raise typer.Exit(code=3) from exc
    except ProviderError as exc:
        typer.echo(f"provider 不可用: {exc}", err=True)
        raise typer.Exit(code=2) from exc

    typer.echo(f"task_id: {result.task_id}")
    typer.echo(f"status:  {result.status.value}")
    typer.echo(
        f"events:  {result.events}  steps: {result.step_no}  "
        f"tools: {result.tool_calls}  tokens: {result.tokens_used}"
    )
    if result.answer:
        typer.echo(f"answer:  {redact(result.answer)}")
    if result.status is not TaskStatus.SUCCEEDED:
        raise typer.Exit(code=1)


@app.command()
def inspect(
    task_id: str = typer.Argument(..., help="run 打印出来的 task_id"),
    as_json: bool = typer.Option(False, "--json", help="输出原始事件 JSON"),
    limit: int = typer.Option(200, "--limit", min=1, help="最多显示多少条事件"),
) -> None:
    """按 seq 打印任务时间线（事件是唯一真相，这里只读事件）。"""
    settings = load_settings()
    configure(settings.log_level)

    async def _load() -> tuple[TaskRow | None, list[EventRow], tuple[int, dict[str, Any]] | None]:
        store: Store = await open_store(settings.database_url)
        try:
            return (
                await store.get_task(task_id),
                await store.list_events(task_id),
                await store.latest_snapshot(task_id),
            )
        finally:
            await store.aclose()

    try:
        task_row, events, snapshot = _run_async(_load())
    except DB_UNREACHABLE as exc:
        typer.echo(_db_hint(exc), err=True)
        raise typer.Exit(code=3) from exc
    if task_row is None:
        typer.echo(f"没有这个任务: {task_id}", err=True)
        raise typer.Exit(code=1)

    if as_json:
        typer.echo(
            json.dumps(
                {
                    "task": {
                        "id": task_row.id,
                        "goal": task_row.goal,
                        "status": task_row.status.value,
                        "budget_tokens": task_row.budget_tokens,
                        "created_at": task_row.created_at.isoformat(),
                    },
                    "snapshot": None
                    if snapshot is None
                    else {"seq": snapshot[0], "state": snapshot[1]},
                    "events": [
                        {
                            "seq": event.seq,
                            "kind": event.kind.value,
                            "payload": event.payload,
                            "idem_key": event.idem_key,
                            "created_at": event.created_at.isoformat(),
                        }
                        for event in events
                    ],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return

    typer.echo(f"task   {task_row.id}")
    typer.echo(f"status {task_row.status.value}   budget {task_row.budget_tokens or '-'}")
    typer.echo(f"goal   {redact(task_row.goal)}")
    if snapshot is not None:
        typer.echo(f"latest snapshot @ seq {snapshot[0]} ({snapshot[1].get('anchor', '?')})")
    typer.echo("")
    for event in events[:limit]:
        typer.echo(f"{event.seq:>3}  {event.kind.value:<17} {redact(_summarize(event))}")
    if len(events) > limit:
        typer.echo(f"... 还有 {len(events) - limit} 条，用 --limit 放大")


def _summarize(event: EventRow) -> str:
    payload = event.payload
    match event.kind:
        case EventKind.PHASE_ENTER:
            return f"-> {payload.get('phase')}"
        case EventKind.LLM_REQUEST:
            return f"{payload.get('model')} messages={payload.get('messages_len')}"
        case EventKind.LLM_RESPONSE:
            head = f"{payload.get('stop_reason')} tokens={payload.get('tokens_in')}/{payload.get('tokens_out')}"
            if payload.get("tool_name"):
                head += f" tool={payload['tool_name']} args={json.dumps(payload.get('tool_args'), ensure_ascii=False)}"
            if payload.get("text"):
                head += f" text={payload['text']}"
            return head
        case EventKind.TOOL_CALL:
            return f"{payload.get('tool')}({json.dumps(payload.get('args'), ensure_ascii=False)})"
        case EventKind.TOOL_RESULT:
            return (
                f"{payload.get('tool')} -> {json.dumps(payload.get('result'), ensure_ascii=False)}"
            )
        case EventKind.NOTE:
            decision = payload.get("decision")
            if decision:
                return f"decision={decision} reason={payload.get('reason')}"
            return str(payload.get("message", ""))
        case EventKind.ERROR:
            return f"{payload.get('type')}: {payload.get('message')}"
        case _:
            return json.dumps(payload, ensure_ascii=False)


if __name__ == "__main__":
    app()
