"""cli.py — 命令行入口。

命令对应人要做的事：把库准备好（init）、跑一次任务（run）、
事后看懂发生了什么（inspect）、给中高风险工具一个明确的决定（approve）、
看还有哪些任务在等人（pending）、中断之后接着跑（resume）、
量一次成功率（eval），以及不读文档也能看懂的现场演示（demo）。
审批不是后台自动完成的动作，所以它必须有自己的一等命令，而不是藏在 resume 的某个参数里。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import platform
import subprocess
import sys
import uuid
from collections.abc import Coroutine
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg
import typer
from psycopg_pool import PoolTimeout

from . import __version__
from .artifacts import ReplayDivergence
from .config import Settings, load_settings
from .db import migrate
from .demo import render_report, run_demo
from .eval import evaluate, load_rubrics, load_specs, render_table, verdict
from .execution.identity import protocol_version
from .fsm import EventKind, ReconciliationDecision, TaskStatus
from .llm import build_provider
from .llm.provider import ProviderError
from .obs import configure, redact
from .reconciliation import Reconciler, ReconciliationError, ReconciliationView
from .replay import replay
from .runtime import DEFAULT_BUDGET_TOKENS, ResumeError, RunResult, Runtime, TaskSpec
from .store import ApprovalError, ApprovalRow, EventRow, Store, TaskConflict, TaskRow, open_store

app = typer.Typer(add_completion=False, help="受控研发 Agent 执行框架：可中断、可恢复、可审计")

DB_UNREACHABLE = (psycopg.OperationalError, PoolTimeout)


def _eval_provenance(task_set: Path) -> dict[str, Any]:
    """给原始评测 JSON 加上代码与任务集指纹，避免脏工作区结果被误认成提交版。"""
    repo_root = Path(__file__).resolve().parents[2]

    def _git(*args: str) -> str:
        try:
            result = subprocess.run(
                ["git", *args],
                cwd=repo_root,
                capture_output=True,
                check=False,
                encoding="utf-8",
                timeout=3,
            )
        except (OSError, subprocess.TimeoutExpired):
            return ""
        return result.stdout.strip() if result.returncode == 0 else ""

    def _digest(paths: list[Path], *, base: Path) -> str:
        hasher = hashlib.sha256()
        for path in sorted(paths):
            hasher.update(path.relative_to(base).as_posix().encode("utf-8"))
            hasher.update(b"\0")
            hasher.update(path.read_bytes())
            hasher.update(b"\0")
        return hasher.hexdigest()

    task_files = sorted(task_set.glob("*.yaml"))
    evaluator_files = [
        repo_root / "src" / "harness" / name for name in ("cli.py", "eval.py", "runtime.py")
    ]
    evaluator_files.extend(
        [
            repo_root / "src" / "harness" / "llm" / "provider.py",
            repo_root / "src" / "harness" / "llm" / "deepseek.py",
        ]
    )
    evaluator_files = [path for path in evaluator_files if path.is_file()]
    status = _git("status", "--porcelain", "--untracked-files=all")
    return {
        "git_commit": _git("rev-parse", "HEAD") or None,
        "git_dirty": bool(status),
        "task_count": len(task_files),
        "task_set_sha256": _digest(task_files, base=task_set),
        "evaluator_sha256": _digest(evaluator_files, base=repo_root),
        "python": sys.version.split()[0],
        "platform": platform.platform(),
    }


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


def _waiting_hint(task_id: str) -> None:
    typer.echo(f"任务在等待审批：运行 harness approve {task_id} --yes 批准，或 --no 拒绝。")


def _print_result(result: RunResult, *, with_resume: bool) -> None:
    """run/resume/approve 共用的结果打印；恢复那一行只有真正恢复过才出现。"""
    typer.echo(f"task_id: {result.task_id}")
    typer.echo(f"status:  {result.status.value}")
    typer.echo(
        f"events:  {result.events}  steps: {result.step_no}  "
        f"tools: {result.tool_calls}  tokens: {result.tokens_used}"
    )
    if with_resume and result.resume_ms is not None:
        typer.echo(
            f"恢复:    重放 {result.replayed} 条事件，首条新事件耗时 {result.resume_ms:.0f} ms，"
            f"重放键校验率 {(result.cache_hit_rate or 0.0):.2%}"
        )
    if result.answer:
        typer.echo(f"answer:  {redact(result.answer)}")
    if result.status is TaskStatus.WAITING_RECONCILIATION:
        typer.echo(f"写入结果待核对。运行 harness reconcile {result.task_id} 查看待核对操作。")


async def _resume_task(task_id: str, settings: Settings, *, assume_applied: bool) -> RunResult:
    """按库里保存的输入恢复任务；resume 与 approve 共用这一条路径。

    不能给 approve 单独写一份恢复逻辑：两份实现一旦漂移，就会出现
    "approve 后跑不起来、手动 resume 却可以"这种只在现场才发现的差异。
    """
    store: Store = await open_store(settings.database_url)
    try:
        row = await store.get_task(task_id)
        if row is None:
            raise ResumeError(f"没有这个任务: {task_id}")
        spec = TaskSpec.from_stored(row.spec or {}) or TaskSpec(
            id=row.id,
            goal=row.goal,
            budget_tokens=row.budget_tokens or DEFAULT_BUDGET_TOKENS,
        )
        stored = row.spec or {}
        opts = stored.get("provider_opts")
        opts = opts if isinstance(opts, dict) else {}
        provider_name = str(stored.get("provider") or settings.provider).lower()
        # 从 spec 里恢复的是"当初用的是哪套工具"，真实 provider 需要它来组 function schema；
        # mock 不需要，所以这里只在 deepseek 分支用到。
        built = build_provider(
            provider_name,
            mock_plan=str(opts.get("mock_plan") or "default"),
            settings=settings,
            tools=spec.tools,
        )
        params = stored.get("params")
        runtime = Runtime(
            store,
            built,
            spec,
            model=str(stored.get("model") or settings.model),
            params=params if isinstance(params, dict) else None,
        )
        return await runtime.resume(task_id, assume_applied=assume_applied)
    finally:
        await store.aclose()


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
    mock_plan: str = typer.Option(
        "default",
        "--mock-plan",
        help="mock 剧本：default|resume|approval（approval 第一步是中风险写文件）",
    ),
) -> None:
    """跑一次任务，输出 task_id 与状态；需要审批时停在 waiting_approval。"""
    settings = load_settings()
    configure(settings.log_level)

    spec = TaskSpec.from_yaml(task)
    if budget is not None:
        spec = replace(spec, budget_tokens=budget)
    if max_steps is not None:
        spec = replace(spec, max_steps=max_steps)
    name = (provider or settings.provider).lower()

    try:
        # 密钥缺失在 build_provider 里就抛，早于建库连接：别让用户以为是数据库问题。
        built = build_provider(name, mock_plan=mock_plan, settings=settings, tools=spec.tools)
    except ProviderError as exc:
        typer.echo(f"provider 不可用: {exc}", err=True)
        raise typer.Exit(code=2) from exc

    async def _run() -> RunResult:
        store: Store = await open_store(settings.database_url)
        try:
            runtime = Runtime(
                store,
                built,
                spec,
                model=settings.model,
                provider_opts={"mock_plan": mock_plan} if name == "mock" else None,
            )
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
    except TaskConflict as exc:
        typer.echo(f"任务推进冲突：{exc}", err=True)
        raise typer.Exit(code=1) from exc

    _print_result(result, with_resume=False)
    if result.status is TaskStatus.WAITING_APPROVAL:
        _waiting_hint(result.task_id)
    if result.status is not TaskStatus.SUCCEEDED:
        raise typer.Exit(code=1)


@app.command()
def resume(
    task_id: str = typer.Argument(..., help="要恢复的 task_id"),
    dry_run: bool = typer.Option(False, "--dry-run", help="只重放与体检，不写任何事件"),
    assume_applied: bool = typer.Option(
        False, "--assume-applied", help="仅旧版任务可将未确认的副作用视为已生效"
    ),
) -> None:
    """从事件日志恢复一个中断的任务，并继续跑到终态。

    恢复时不读 yaml：输入以 `tasks.spec` 为准，否则重建出的 llm_request 与原来不等价，
    幂等键全变、缓存全不命中——那不是恢复，是重跑。
    """
    settings = load_settings()
    configure(settings.log_level)

    def _dry() -> int:
        async def _report() -> dict[str, Any]:
            store: Store = await open_store(settings.database_url)
            try:
                row = await store.get_task(task_id)
                if row is None:
                    raise ResumeError(f"没有这个任务: {task_id}")
                if assume_applied and protocol_version(row.spec) == 2:
                    raise ResumeError(
                        "v2 任务不能使用 --assume-applied，请使用 harness reconcile 核对回执"
                    )
                spec = TaskSpec.from_stored(row.spec or {}) or TaskSpec(
                    id=row.id,
                    goal=row.goal,
                    budget_tokens=row.budget_tokens or DEFAULT_BUDGET_TOKENS,
                )
                data = await replay(store, task_id, goal=row.goal, budget_tokens=spec.budget_tokens)
                pending = await store.pending_effects(task_id)
                return {
                    "status": row.status.value,
                    "events": data.event_count,
                    "last_seq": data.last_seq,
                    "snapshot_seq": data.snapshot_seq,
                    "phase": data.state.phase.value if data.state.phase else "none",
                    "llm_requests": data.llm_requests,
                    "tool_calls": data.tool_calls,
                    "cache_hit_rate": data.cache_hit_rate,
                    "pending_effects": [effect.idem_key for effect in pending],
                }
            finally:
                await store.aclose()

        try:
            data = _run_async(_report())
        except DB_UNREACHABLE as exc:
            typer.echo(_db_hint(exc), err=True)
            return 3
        except ReplayDivergence as exc:
            typer.echo(f"重放对不上：{exc}", err=True)
            return 1
        except ResumeError as exc:
            typer.echo(str(exc), err=True)
            return 1
        typer.echo(f"task     {task_id}")
        typer.echo(f"status   {data['status']}")
        typer.echo(f"events   {data['events']}（最后 seq {data['last_seq']}）")
        typer.echo(f"phase    {data['phase']}   snapshot@{data['snapshot_seq']}")
        typer.echo(
            f"重放     llm_request {data['llm_requests']} 次 / tool_call {data['tool_calls']} 次，"
            f"重放键校验率 {data['cache_hit_rate']:.2%}"
        )
        if data["pending_effects"]:
            typer.echo(
                f"待定副作用 {len(data['pending_effects'])} 个（v2 只读可重试，未知写入须核对）"
            )
            for key in data["pending_effects"]:
                typer.echo(f"  - {key}")
        typer.echo("dry-run：没有写入任何事件。")
        return 0

    if dry_run:
        raise typer.Exit(code=_dry())

    async def _resume() -> RunResult:
        return await _resume_task(task_id, settings, assume_applied=assume_applied)

    try:
        result = _run_async(_resume())
    except DB_UNREACHABLE as exc:
        typer.echo(_db_hint(exc), err=True)
        raise typer.Exit(code=3) from exc
    except (ReplayDivergence, ResumeError, TaskConflict) as exc:
        typer.echo(f"无法恢复：{exc}", err=True)
        raise typer.Exit(code=1) from exc

    _print_result(result, with_resume=True)
    if result.status is TaskStatus.WAITING_APPROVAL:
        _waiting_hint(result.task_id)
    if result.status is not TaskStatus.SUCCEEDED:
        raise typer.Exit(code=1)


@app.command()
def reconcile(
    task_id: str = typer.Argument(..., help="等待写入核对的 task_id"),
    operation: str | None = typer.Option(None, "--operation", help="预览显示的业务操作键"),
    decision: ReconciliationDecision | None = typer.Option(
        None, "--decision", help="显式提交核对判断。省略时只读预览"
    ),
    actor: str | None = typer.Option(None, "--actor", help="核对操作者"),
    evidence: str | None = typer.Option(None, "--evidence", help="外部证据引用或人工核对依据"),
    expected_seq: int | None = typer.Option(None, "--expected-seq", min=1, help="预览显示的 seq"),
    prior_request_inactive: bool = typer.Option(
        False, "--prior-request-inactive", help="确认旧请求没有生效、已失效且不会迟到写入"
    ),
    receipt_file: Path | None = typer.Option(
        None, "--receipt", exists=True, dir_okay=False, readable=True, help="外部系统的回执 JSON"
    ),
) -> None:
    """预览待核对写入或提交核对判断。任务可由后续 resume 推进。"""
    try:
        task_id = str(uuid.UUID(task_id))
    except ValueError as exc:
        typer.echo("无法核对：task_id 不是合法 UUID。", err=True)
        raise typer.Exit(code=2) from exc
    if decision is None:
        if any((actor, evidence, expected_seq, prior_request_inactive, receipt_file)):
            typer.echo("提交核对资料需要明确指定 --decision。", err=True)
            raise typer.Exit(code=2)
    elif not operation or not actor or not evidence or expected_seq is None:
        typer.echo("提交核对需要 --operation、--actor、--evidence 和 --expected-seq。", err=True)
        raise typer.Exit(code=2)
    receipt = None
    if receipt_file is not None:
        try:
            receipt = json.loads(receipt_file.read_text(encoding="utf-8-sig"))
            if not isinstance(receipt, dict):
                raise ValueError("回执应为 JSON 对象")
        except (OSError, ValueError) as exc:
            typer.echo("无法读取外部回执 JSON。", err=True)
            raise typer.Exit(code=2) from exc
    settings = load_settings()
    configure(settings.log_level)

    async def _reconcile() -> ReconciliationView:
        store = await open_store(settings.database_url)
        try:
            service = Reconciler(store)
            if decision is None:
                return await service.preview(task_id, operation)
            assert operation is not None and actor is not None and evidence is not None
            assert expected_seq is not None
            return await service.decide(
                task_id,
                operation,
                expected_seq=expected_seq,
                decision=decision,
                actor=actor,
                evidence=evidence,
                prior_request_inactive=prior_request_inactive,
                receipt=receipt,
            )
        finally:
            await store.aclose()

    try:
        result = _run_async(_reconcile())
    except DB_UNREACHABLE as exc:
        typer.echo(_db_hint(exc), err=True)
        raise typer.Exit(code=3) from exc
    except (ReconciliationError, TaskConflict) as exc:
        typer.echo(f"无法核对：{redact(str(exc))}", err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(f"task_id: {result.task_id}")
    typer.echo(f"status: {result.status.value}")
    typer.echo(f"operation: {redact(result.operation_id)}")
    typer.echo(f"seq: {result.seq}")
    typer.echo(f"effect_version: {result.effect_version}")
    if result.decision is not None:
        typer.echo(f"decision: {result.decision.value}")
    if decision is None:
        typer.echo("只读预览。请核实外部证据后使用 --decision 和该预览的 seq 提交判断。")


@app.command()
def approve(
    task_id: str = typer.Argument(..., help="等待审批的 task_id"),
    yes: bool = typer.Option(False, "--yes", help="批准这次工具调用"),
    no: bool = typer.Option(False, "--no", help="拒绝这次工具调用"),
    by: str = typer.Option("cli", "--by", help="把决定记在谁名下"),
    no_resume: bool = typer.Option(
        False, "--no-resume", help="只记录决定，不立刻恢复任务（之后再手动 resume）"
    ),
) -> None:
    """批准或拒绝等待中的中高风险工具；默认顺手把任务跑完。"""
    if yes == no:
        typer.echo("必须且只能给一个：--yes 或 --no。", err=True)
        raise typer.Exit(code=2)
    # task_id 是 uuid 列：不做这一步校验，psycopg 会抛 InvalidTextRepresentation，
    # 人看到的是数据库报错而不是"这个 id 不对"。
    try:
        uuid.UUID(task_id)
    except ValueError as exc:
        typer.echo(f"无法审批：task_id 不是合法 UUID：{task_id}", err=True)
        raise typer.Exit(code=1) from exc
    settings = load_settings()
    configure(settings.log_level)

    async def _decide() -> ApprovalRow:
        store: Store = await open_store(settings.database_url)
        try:
            row = await store.get_task(task_id)
            if row is None:
                raise ApprovalError(f"没有这个任务：{task_id}")
            if row.status is not TaskStatus.WAITING_APPROVAL:
                raise ApprovalError(
                    f"任务 {task_id} 当前状态是 {row.status.value}，不在等待审批，没有可批准的动作"
                )
            pending = await store.pending_approval(task_id)
            if pending is None:
                raise ApprovalError(
                    f"任务 {task_id} 在等待审批，但找不到 pending 的审批行；"
                    "可能已经被决定过，用 harness pending 复查"
                )
            if pending.expires_at is not None and pending.expires_at <= datetime.now(UTC):
                raise ApprovalError(
                    f"审批已过期（expires_at={pending.expires_at.isoformat()}），不能执行；"
                    "请重新发起任务"
                )
            return await store.decide_approval(pending.id, yes, by)
        finally:
            await store.aclose()

    try:
        decision = _run_async(_decide())
    except DB_UNREACHABLE as exc:
        typer.echo(_db_hint(exc), err=True)
        raise typer.Exit(code=3) from exc
    except (ApprovalError, TaskConflict) as exc:
        typer.echo(f"无法审批：{exc}", err=True)
        raise typer.Exit(code=1) from exc

    verdict = "已批准" if yes else "已拒绝"
    typer.echo(f"task_id:  {decision.task_id}")
    typer.echo(f"approval: {decision.id}")
    typer.echo(f"decision: {verdict}  tool: {decision.tool}（risk {decision.risk}）")
    typer.echo(f"by:       {decision.decided_by or by}")
    if no_resume:
        typer.echo("决定已记录；任务未恢复（--no-resume）。")
        return

    try:
        result = _run_async(_resume_task(task_id, settings, assume_applied=False))
    except DB_UNREACHABLE as exc:
        typer.echo(_db_hint(exc), err=True)
        raise typer.Exit(code=3) from exc
    except (ReplayDivergence, ResumeError, ProviderError, TaskConflict) as exc:
        typer.echo(f"决定已记录，但恢复失败：{exc}", err=True)
        raise typer.Exit(code=1) from exc

    _print_result(result, with_resume=True)
    if not yes:
        # 拒绝的预期终态就是 failed；决定本身成功了，不该再用退出码惩罚操作者。
        typer.echo("已按拒绝收尾：工具没有执行。")
        return
    if result.status is TaskStatus.WAITING_APPROVAL:
        _waiting_hint(task_id)  # 批准后又遇到下一个中高风险工具
    if result.status is not TaskStatus.SUCCEEDED:
        raise typer.Exit(code=1)


@app.command()
def pending() -> None:
    """列出所有停在 waiting_approval、等着人决定的任务。"""
    settings = load_settings()
    configure(settings.log_level)

    async def _list() -> list[tuple[ApprovalRow, TaskRow]]:
        store: Store = await open_store(settings.database_url)
        try:
            rows: list[tuple[ApprovalRow, TaskRow]] = []
            for approval in await store.list_pending_approvals():
                task = await store.get_task(approval.task_id)
                if task is not None:
                    rows.append((approval, task))
            return rows
        finally:
            await store.aclose()

    try:
        rows = _run_async(_list())
    except DB_UNREACHABLE as exc:
        typer.echo(_db_hint(exc), err=True)
        raise typer.Exit(code=3) from exc
    if not rows:
        typer.echo("没有等待审批的任务。")
        return

    now = datetime.now(UTC)
    typer.echo(f"等待审批的任务：{len(rows)} 个")
    for approval, task in rows:
        goal = task.goal if len(task.goal) <= 40 else task.goal[:40] + "…"
        expires = "-" if approval.expires_at is None else approval.expires_at.isoformat()
        suffix = (
            "（已过期）" if approval.expires_at is not None and approval.expires_at <= now else ""
        )
        typer.echo(f"- {task.id}")
        typer.echo(f"  goal: {goal}")
        typer.echo(f"  tool: {approval.tool}  risk: {approval.risk}  expires_at: {expires}{suffix}")


@app.command()
def eval(
    task_set: Path = typer.Option(
        Path("evals/eval"), "--set", help="任务集目录（读其中的 *.yaml）"
    ),
    repeat: int = typer.Option(3, "--repeat", min=1, help="同一批任务重复几轮"),
    provider: str | None = typer.Option(None, "--provider", help="mock|deepseek，覆盖环境变量"),
    out: Path | None = typer.Option(None, "--json", help="把原始数字写成 JSON"),
) -> None:
    """在同一批任务上重复跑，报成功率、token、TTFT 与 P95 时长。

    不做任何"最好一次"的挑选：每轮每任务都跑，失败的也算进分母。
    """
    settings = load_settings()
    configure(settings.log_level)
    name = (provider or settings.provider).lower()
    try:
        specs = load_specs(task_set)
        rubrics = load_rubrics(task_set)
    except (ValueError, OSError) as exc:
        typer.echo(f"任务集不可用: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    if rubrics and name == "mock":
        typer.echo(
            "内容评测集不能使用 mock provider；mock 只验证 harness 流程，不代表模型回答能力。",
            err=True,
        )
        raise typer.Exit(code=2)
    try:
        built = build_provider(
            name, settings=settings, tools=sorted({t for s in specs for t in s.tools})
        )
    except ProviderError as exc:
        typer.echo(f"provider 不可用: {exc}", err=True)
        raise typer.Exit(code=2) from exc

    async def _eval() -> Any:
        store: Store = await open_store(settings.database_url)
        try:
            return await evaluate(
                store, built, specs, model=settings.model, repeat=repeat, rubrics=rubrics
            )
        finally:
            await store.aclose()

    try:
        report = _run_async(_eval())
    except DB_UNREACHABLE as exc:
        typer.echo(_db_hint(exc), err=True)
        raise typer.Exit(code=3) from exc

    typer.echo(f"任务集: {task_set}  任务数: {len(specs)}  重复: {repeat}  模型: {name}")
    typer.echo(render_table(report))
    typer.echo("")
    typer.echo(verdict(report))
    if report.quality_rate is not None and report.quality_stddev is not None:
        typer.echo(
            "内容通过率: "
            f"{report.quality_rate:.1%} ± {report.quality_stddev:.1%} "
            f"（确定性 rubric；{len(report.runs)} 次判分）"
        )
        categories = report.to_dict()["categories"]
        if categories:
            typer.echo("按类别内容通过率:")
            for category, counts in sorted(categories.items()):
                passed = int(counts["passed"])
                total = int(counts["runs"])
                rate = float(counts["pass_rate"])
                typer.echo(f"  {category}: {passed}/{total} ({rate:.1%})")
    typer.echo(f"token 合计: {report.tokens_total}  墙钟: {report.wall_s:.1f}s")
    if report.ttft_mean_ms is not None:
        typer.echo(f"TTFT 均值: {report.ttft_mean_ms:.0f} ms")
    failures = [r for r in report.runs if not r.success]
    if failures:
        typer.echo(f"失败样本: {len(failures)} 条（已计入分母，未剔除）")
        for run in failures[:5]:
            typer.echo(f"  - {run.spec_id} #{run.repeat}: {run.status} {run.error or ''}".rstrip())

    if out is not None:
        payload = {
            "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "provider": name,
            "model": settings.model,
            "task_set": str(task_set),
            "provenance": _eval_provenance(task_set),
            **report.to_dict(),
        }
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        typer.echo(f"原始数字已写入: {out}")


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


@app.command()
def demo(
    attempts: int = typer.Option(3, "--attempts", min=1, max=5, help="抓不到杀点就重来，最多几次"),
) -> None:
    """跑一次"跑到一半被强杀、再从事件日志接着跑完"，并把过程打给你看。

    这不是模拟：真的起子进程、真的 taskkill /F、真的从库里读完事件再续跑。
    看的人应该能当场判断三件事——杀点发生在工具执行中、恢复靠事件重放、副作用没有重复。
    """
    settings = load_settings()
    configure(settings.log_level)

    def show_progress(message: str) -> None:
        typer.echo("")
        typer.echo(message)

    async def _demo() -> Any:
        store: Store = await open_store(settings.database_url)
        try:
            return await run_demo(store, settings, attempts=attempts, progress=show_progress)
        finally:
            await store.aclose()

    try:
        report = _run_async(_demo())
    except DB_UNREACHABLE as exc:
        typer.echo(_db_hint(exc), err=True)
        raise typer.Exit(code=3) from exc
    except (RuntimeError, ResumeError, ReplayDivergence) as exc:
        typer.echo(f"演示没跑成：{exc}", err=True)
        raise typer.Exit(code=1) from exc

    for line in render_report(report, summarize=_summarize):
        typer.echo(redact(line))
    typer.echo("")
    typer.echo("这次演示用 mock provider，恢复时按新版协议重试被中断的只读 sleep 调用。")
    if report.status is not TaskStatus.SUCCEEDED:
        raise typer.Exit(code=1)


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
            head = (
                f"{payload.get('tool')} -> {json.dumps(payload.get('result'), ensure_ascii=False)}"
            )
            for flag in ("reused", "assumed_applied", "uncertain"):
                if payload.get(flag):
                    head += f"  [{flag}]"
            if reconciliation := payload.get("reconciliation"):
                head += f"  source={reconciliation['source']} event={reconciliation['seq']}"
            return head
        case EventKind.APPROVAL_REQUEST:
            return (
                f"{payload.get('tool')} risk={payload.get('risk')} "
                f"approval={payload.get('approval_id')} expires={payload.get('expires_at')}"
            )
        case EventKind.APPROVAL_DECISION:
            return f"approved={payload.get('approved')} by={payload.get('decided_by')}"
        case EventKind.NOTE:
            if pending := payload.get("reconciliation_required"):
                return f"待核对 operation={pending['operation_id']} reason={pending['reason']}"
            if record := payload.get("reconciliation"):
                return (
                    f"核对 operation={record['operation_id']} decision={record['decision']}"
                    f" by={record['actor']} evidence={record['evidence']}"
                )
            decision = payload.get("decision")
            if decision:
                return f"decision={decision} reason={payload.get('reason')}"
            return str(payload.get("message", ""))
        case EventKind.ERROR:
            return f"{payload.get('type')}: {payload.get('message')}"


if __name__ == "__main__":
    app()
