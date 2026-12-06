"""demo.py — 一条命令演一遍：跑到一半被强杀，然后从事件日志接着跑完。

为什么要有它：M2 的价值（崩溃恢复）在文档里只能用文字描述，而文字谁都能写。
评审和面试时最有说服力的是"你自己按一次回车，看见它被杀、被恢复、副作用只发生一次"。
所以这里不写死任何数字：报表里每个数都来自这一次真实运行，杀点也不靠 sleep 猜，
而是轮询事件表——`tool_call(sleep)` 出现了才动手，和 `tests/test_resume.py` 同一套判据。

演示用的是 mock provider：零成本、可复现，且 `sleep` 工具本来就没有真实副作用，
所以默认按 `--assume-applied` 处理待定副作用是安全的。真实副作用不能这么默认，
这一点在输出里会说清楚，免得看的人记住错的习惯。
"""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import Settings
from .fsm import EventKind, TaskStatus
from .llm import build_provider
from .runtime import DEFAULT_BUDGET_TOKENS, Runtime, TaskSpec
from .store import EffectRow, EventRow, Store

TASK_FILE = Path(__file__).resolve().parents[2] / "evals" / "tasks" / "task-002-resume.yaml"
KILL_TOOL = "sleep"
POLL_S = 0.05
START_TIMEOUT_S = 60.0
KILL_TIMEOUT_S = 30.0
DEMO_ATTEMPTS = 3


@dataclass(frozen=True, slots=True)
class DemoReport:
    """一次演示的实测数字。全部来自数据库，没有一个是写死的。"""

    task_id: str
    events_before_kill: int
    tool_calls_before_kill: int
    pending_before_resume: int
    replayed: int
    resume_ms: float | None
    cache_hit_rate: float | None
    status: TaskStatus
    effects: list[EffectRow]
    timeline: list[EventRow]


def _child_env(settings: Settings) -> dict[str, str]:
    """子进程必须和这次演示连同一个库、用同一套 provider 设置，否则杀的和恢复的不是一个任务。"""
    env = dict(os.environ)
    env["DATABASE_URL"] = settings.database_url
    env["HARNESS_PROVIDER"] = "mock"
    env["HARNESS_LOG_LEVEL"] = settings.log_level
    # Windows 下子进程 stdout 走管道时默认按 GBK 写，中文会变成乱码，解析也就跟着错。
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    return env


def _kill(proc: subprocess.Popen[str]) -> None:
    """强杀，不给它收尾的机会——演示的是断电/崩溃，不是优雅退出。

    Windows 没有 SIGKILL 语义：os.kill(pid, SIGKILL) 实际调用 TerminateProcess 之外还会
    先发 CTRL_C 事件，Python 子进程可能因此跑 finally。用 taskkill /F 才是真的没得商量。
    """
    if sys.platform == "win32":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
            check=False,
            capture_output=True,
        )
    else:
        proc.send_signal(signal.SIGKILL)


async def _wait_for_task(store: Store, before_id: str | None, timeout_s: float) -> str:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        row = await store.newest_task()
        if row is not None and row.id != before_id:
            return row.id
        await asyncio.sleep(POLL_S)
    raise RuntimeError(f"子进程 {timeout_s:.0f}s 内没有创建任务")


async def _wait_for_kill_tool(store: Store, task_id: str, timeout_s: float) -> bool:
    """等到"卡在 sleep 里"的那一刻：tool_call 已落库、tool_result 还没有。"""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        events = await store.list_events(task_id)
        if any(
            event.kind is EventKind.TOOL_CALL and event.payload.get("tool") == KILL_TOOL
            for event in events
        ):
            return True
        await asyncio.sleep(POLL_S)
    return False


Progress = Callable[[str], None]


async def _attempt(
    store: Store, settings: Settings, progress: Progress | None = None
) -> DemoReport | None:
    """跑一次"起子进程 → 等到窗口 → 强杀 → 恢复"。窗口没抓住返回 None（调用方重试）。"""
    before = await store.newest_task()
    before_id = before.id if before is not None else None
    cmd = [
        sys.executable,
        "-m",
        "harness.cli",
        "run",
        str(TASK_FILE),
        "--provider",
        "mock",
        "--mock-plan",
        "resume",
    ]
    if progress is not None:
        progress("[1/5] 启动真实子进程，运行确定性的 mock 多步任务。")
    # 起进程在 Windows 上要几十毫秒，直接放在事件循环里会让轮询线程跟着停一下；
    # 丢给线程池，等待窗口的那段轮询才是连续的。
    proc = await asyncio.to_thread(
        subprocess.Popen,
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_child_env(settings),
    )
    try:
        task_id = await _wait_for_task(store, before_id, START_TIMEOUT_S)
        if progress is not None:
            progress(f"[2/5] 任务已写入 PostgreSQL：{task_id}。等待 sleep 工具调用进入事件日志。")
        if not await _wait_for_kill_tool(store, task_id, START_TIMEOUT_S):
            if progress is not None:
                progress("没有观察到目标工具调用；本次不作为有效演示，准备重试。")
            return None
        if progress is not None:
            progress("[3/5] 已观察到 tool_call(sleep) 落库；现在强制终止子进程，不执行清理逻辑。")
        _kill(proc)
    finally:
        try:
            proc.wait(timeout=KILL_TIMEOUT_S)
        except subprocess.TimeoutExpired:  # pragma: no cover - 兜底
            proc.kill()

    events = await store.list_events(task_id)
    pending = await store.pending_effects(task_id)
    if not pending:
        # 杀晚了一点点：副作用已经 applied，恢复会走"正常续跑"，演示的重点（可疑副作用）就没了。
        if progress is not None:
            progress("子进程已终止，但工具副作用已完成；本次不算有效演示，准备重试。")
        return None
    if progress is not None:
        progress(
            f"[4/5] 子进程已终止；数据库确认 {len(events)} 条事件、{len(pending)} 个副作用只有 intent，"
            "尚无 applied_at。暂停 1 秒后从检查点恢复。"
        )
    await asyncio.sleep(1.0)

    row = await store.get_task(task_id)
    assert row is not None
    spec = TaskSpec.from_stored(row.spec or {}) or TaskSpec(
        id=row.id,
        goal=row.goal,
        budget_tokens=row.budget_tokens or DEFAULT_BUDGET_TOKENS,
    )
    stored = row.spec or {}
    opts = stored.get("provider_opts")
    opts = opts if isinstance(opts, dict) else {}
    provider = build_provider(
        str(stored.get("provider") or "mock"),
        mock_plan=str(opts.get("mock_plan") or "resume"),
        settings=settings,
        tools=spec.tools,
    )
    params = stored.get("params")
    runtime = Runtime(
        store,
        provider,
        spec,
        model=str(stored.get("model") or settings.model),
        params=params if isinstance(params, dict) else None,
    )
    if progress is not None:
        progress("[5/5] 调用 Runtime.resume：从已保存事件重放，不重新请求已缓存的模型决策。")
    result = await runtime.resume(task_id, assume_applied=True)
    if progress is not None:
        progress(
            f"恢复完成：status={result.status.value}，重放 {result.replayed} 条事件，"
            f"工具调用总数 {result.tool_calls}。下面核对时间线和副作用记录。"
        )
    return DemoReport(
        task_id=task_id,
        events_before_kill=len(events),
        tool_calls_before_kill=sum(1 for e in events if e.kind is EventKind.TOOL_CALL),
        pending_before_resume=len(pending),
        replayed=result.replayed,
        resume_ms=result.resume_ms,
        cache_hit_rate=result.cache_hit_rate,
        status=result.status,
        effects=await store.list_effects(task_id),
        timeline=await store.list_events(task_id),
    )


async def run_demo(
    store: Store,
    settings: Settings,
    *,
    attempts: int = DEMO_ATTEMPTS,
    progress: Progress | None = None,
) -> DemoReport:
    """最多试 `attempts` 次，直到真的抓到"intent 已写、applied 未写"的窗口。"""
    for attempt in range(1, attempts + 1):
        report = await _attempt(store, settings, progress=progress)
        if report is not None:
            return report
        if attempt < attempts and progress is not None:
            progress(f"第 {attempt} 次没抓住工具执行中的窗口（杀晚了），重来。")
    raise RuntimeError(f"连续 {attempts} 次都没能在工具执行中杀掉进程")


def render_report(report: DemoReport, *, summarize: Any) -> list[str]:
    """把一次演示压成几行给人看的东西。`summarize` 由调用方注入（cli 里已有同款摘要）。"""
    lines = [
        f"task      {report.task_id}",
        f"杀之前    {report.events_before_kill} 条事件，其中 tool_call {report.tool_calls_before_kill} 次",
        f"刚杀完    {report.pending_before_resume} 个副作用只有 intent、没有 applied_at",
        f"恢复      重放 {report.replayed} 条事件"
        + (f"，首条新事件 {report.resume_ms:.0f} ms" if report.resume_ms is not None else "")
        + (
            f"，缓存命中率 {report.cache_hit_rate:.2%}" if report.cache_hit_rate is not None else ""
        ),
        f"终态      {report.status.value}，共 {len(report.timeline)} 条事件",
        "",
        "副作用（每个 idem_key 只应该有一行）：",
    ]
    tool_calls = [event for event in report.timeline if event.kind is EventKind.TOOL_CALL]
    duplicate_idem_keys = len(tool_calls) - len({event.idem_key for event in tool_calls})
    lines.insert(
        -2, f"工具调用核对  共 {len(tool_calls)} 次，重复 idem_key {duplicate_idem_keys} 次"
    )
    for effect in report.effects:
        state = "applied" if effect.applied_at is not None else "pending"
        result = effect.result if isinstance(effect.result, dict) else {}
        assumed = (
            "（本次演示按 --assume-applied 视为已生效）" if result.get("assumed_applied") else ""
        )
        lines.append(f"  {effect.idem_key[:28]}…  {state}{assumed}")
    lines.append("")
    lines.append("时间线（seq / kind / 摘要）：")
    for event in report.timeline:
        lines.append(f"  {event.seq:>3}  {event.kind.value:<17} {summarize(event)}")
    return lines
