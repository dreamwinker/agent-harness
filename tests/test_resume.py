"""test_resume.py — 真的把进程杀掉，再看它能不能接着跑。

这里的"崩溃"不是模拟：起一个子进程跑任务，等它在 sleep 工具里（intent 已写、
applied_at 未写）时用 taskkill /F 杀掉，然后 resume。跨进程、跨连接池、
跨事件循环——只有这样才能证明恢复逻辑没有偷偷依赖内存里的东西。

新版恢复重试被中断的只读调用，并拒绝 `--assume-applied`。
旧版任务继续遵循原有的恢复语义，包含默认失败和明确指定 assume 两条路径。
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import psycopg
import pytest

pytestmark = [pytest.mark.db, pytest.mark.e2e]

TASK_FILE = Path(__file__).resolve().parents[1] / "evals" / "tasks" / "task-002-resume.yaml"
PYTHON = sys.executable
KILL_TIMEOUT_S = 30.0


def _env(test_dsn: str) -> dict[str, str]:
    env = dict(os.environ)
    env["DATABASE_URL"] = test_dsn
    env["HARNESS_PROVIDER"] = "mock"
    env["HARNESS_LOG_LEVEL"] = "WARNING"
    return env


def _cli(
    args: list[str], test_dsn: str, *, timeout: float = 120.0
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [PYTHON, "-m", "harness.cli", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_env(test_dsn),
        timeout=timeout,
    )


def _newest_task_id(test_dsn: str) -> str | None:
    with psycopg.connect(test_dsn, autocommit=True) as conn:
        row = conn.execute("select id from tasks order by created_at desc limit 1").fetchone()
    return None if row is None else str(row[0])


def _wait_for_sleep_tool_call(test_dsn: str, task_id: str, timeout: float = KILL_TIMEOUT_S) -> bool:
    """轮询到 sleep 的意图已经提交且回执尚未写入。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with psycopg.connect(test_dsn, autocommit=True) as conn:
            row = conn.execute(
                "select 1 from events e join effects f using(task_id, idem_key) "
                "where e.task_id = %s and e.kind = 'tool_call' "
                "and e.payload->>'tool' = 'sleep' and f.applied_at is null limit 1",
                (task_id,),
            ).fetchone()
        if row is not None:
            return True
        time.sleep(0.05)
    return False


def _kill(pid: int) -> None:
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True, check=False)
    else:
        os.kill(pid, 9)


def _kill_during_sleep_once(test_dsn: str, *, legacy: bool) -> str | None:
    """杀一次。窗口没抓住（杀晚了一点、副作用已经 applied）时返回 None。"""
    before = _newest_task_id(test_dsn)
    entrypoint = ["-m", "harness.cli"]
    if legacy:
        # 只给本测试子进程指定旧协议。新版 CLI 的 run 保持默认创建 v2 任务。
        entrypoint = [
            "-c",
            "import harness.runtime as runtime; runtime.CURRENT_PROTOCOL_VERSION = 1; "
            "from harness.cli import app; app()",
        ]
    child = subprocess.Popen(
        [
            PYTHON,
            *entrypoint,
            "run",
            str(TASK_FILE),
            "--provider",
            "mock",
            "--mock-plan",
            "resume",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_env(test_dsn),
    )
    try:
        task_id = None
        deadline = time.monotonic() + KILL_TIMEOUT_S
        while time.monotonic() < deadline and task_id is None:
            task_id = _newest_task_id(test_dsn)
            if task_id == before:
                task_id = None
                time.sleep(0.02)
        assert task_id is not None, "子进程没有创建任务"
        assert _wait_for_sleep_tool_call(test_dsn, task_id), "没等到 sleep 的 tool_call"
        _kill(child.pid)
    finally:
        try:
            child.wait(timeout=10)
        except subprocess.TimeoutExpired:  # pragma: no cover - 极端情况下兜底
            child.kill()

    # 只有"intent 已写、applied_at 未写"才算抓住了窗口。负载高时可能杀晚一点点，
    # 那时工具已经返回，恢复路径会走"正常续跑"而不是"可疑副作用"，用例的前提就不成立。
    pending = [e for e in _effects(test_dsn, task_id) if e["applied_at"] is None]
    return task_id if pending else None


def _kill_during_sleep(test_dsn: str, *, attempts: int = 3, legacy: bool = False) -> str:
    """起子进程跑到 sleep 中间，然后强杀，返回 task_id。

    抓住窗口才算成功；没抓住就换个新任务重来，而不是让断言随机失败——
    这个用例要测的是恢复语义，不是调度器的运气。
    """
    for attempt in range(1, attempts + 1):
        task_id = _kill_during_sleep_once(test_dsn, legacy=legacy)
        if task_id is not None:
            return task_id
        print(f"第 {attempt} 次没抓住 sleep 窗口（杀晚了一点），重来")
    raise AssertionError(f"连续 {attempts} 次都没能在工具执行中杀掉进程")


def _task_row(test_dsn: str, task_id: str) -> dict[str, Any]:
    with psycopg.connect(test_dsn, autocommit=True) as conn:
        conn.row_factory = psycopg.rows.dict_row
        row = conn.execute("select * from tasks where id = %s", (task_id,)).fetchone()
    assert row is not None
    return dict(row)


def _effects(test_dsn: str, task_id: str) -> list[dict[str, Any]]:
    with psycopg.connect(test_dsn, autocommit=True) as conn:
        conn.row_factory = psycopg.rows.dict_row
        rows = conn.execute(
            "select * from effects where task_id = %s order by intent_at", (task_id,)
        ).fetchall()
    return [dict(r) for r in rows]


def _events(test_dsn: str, task_id: str) -> list[dict[str, Any]]:
    with psycopg.connect(test_dsn, autocommit=True) as conn:
        conn.row_factory = psycopg.rows.dict_row
        rows = conn.execute(
            "select * from events where task_id = %s order by seq", (task_id,)
        ).fetchall()
    return [dict(r) for r in rows]


def test_杀在sleep中间时副作用停在intent(test_dsn: str) -> None:
    task_id = _kill_during_sleep(test_dsn)

    assert _task_row(test_dsn, task_id)["status"] == "running"
    effects = _effects(test_dsn, task_id)
    assert len(effects) == 3  # echo / add / sleep 各一行
    pending = [e for e in effects if e["applied_at"] is None]
    assert len(pending) == 1
    assert pending[0]["result"] is None


def test_v1默认resume不重跑可疑副作用而是失败(test_dsn: str) -> None:
    task_id = _kill_during_sleep(test_dsn, legacy=True)

    result = _cli(["resume", task_id], test_dsn)

    assert result.returncode == 1, result.stdout + result.stderr
    assert _task_row(test_dsn, task_id)["status"] == "failed"
    effects = _effects(test_dsn, task_id)
    sleep_effect = next(e for e in effects if e["applied_at"] is None)
    assert sleep_effect["result"] is None  # 没有被"顺手补上"
    events = _events(test_dsn, task_id)
    assert any(e["kind"] == "tool_result" and e["payload"].get("uncertain") is True for e in events)
    assert any(
        e["kind"] == "note"
        and e["payload"].get("decision") == "give_up"
        and e["payload"].get("reason") == "uncertain_effect"
        for e in events
    )
    # 关键：resume 之后没有多出一次 tool_call（没有重跑）。
    assert sum(1 for e in events if e["kind"] == "tool_call") == 3


def test_v1_assume_applied后resume能跑完且重放键校验通过(test_dsn: str) -> None:
    task_id = _kill_during_sleep(test_dsn, legacy=True)
    before = len(_events(test_dsn, task_id))

    result = _cli(["resume", task_id, "--assume-applied"], test_dsn)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "status:  succeeded" in result.stdout
    assert "重放键校验率 100.00%" in result.stdout, result.stdout
    # 恢复必须继续用当初那套 mock 剧本（spec.provider_opts），
    # 换成默认剧本就会出现"同一条历史续出不同终稿"，那是隐蔽的非确定性。
    assert "崩溃后恢复并跑完剩余步骤" in result.stdout, result.stdout
    # resume_ms 必须真的被量出来，而且小于 30 秒。
    line = next(line for line in result.stdout.splitlines() if "首条新事件耗时" in line)
    ms = float(line.split("耗时")[1].split("ms")[0].strip())
    assert 0 < ms < 30_000, line

    effects = _effects(test_dsn, task_id)
    assert len(effects) == 3
    assert all(e["applied_at"] is not None for e in effects)
    events = _events(test_dsn, task_id)
    assert len(events) > before
    assert [e["seq"] for e in events] == list(range(1, len(events) + 1))
    assert any(
        e["kind"] == "tool_result" and e["payload"].get("assumed_applied") is True for e in events
    )
    assert _task_row(test_dsn, task_id)["status"] == "succeeded"


def test_v2恢复重试只读调用且事件重放状态一致(test_dsn: str) -> None:
    import asyncio

    from harness.replay import replay
    from harness.store import Store

    task_id = _kill_during_sleep(test_dsn)
    result = _cli(["resume", task_id], test_dsn)
    assert result.returncode == 0, result.stdout + result.stderr
    events = _events(test_dsn, task_id)
    assert [event["payload"]["tool"] for event in events if event["kind"] == "tool_call"] == [
        "echo",
        "add",
        "sleep",
    ]
    assert sum(bool(event["payload"].get("effect_retry_started")) for event in events) == 1
    assert all(effect["applied_at"] is not None for effect in _effects(test_dsn, task_id))

    async def _check() -> None:
        store = await Store.connect(test_dsn)
        try:
            row = await store.get_task(task_id)
            assert row is not None
            report = await replay(store, task_id, goal=row.goal, budget_tokens=row.budget_tokens)
            assert report.cache_hit_rate == 1.0
            assert report.state.status.value == "succeeded"
        finally:
            await store.aclose()

    asyncio.run(_check(), loop_factory=asyncio.SelectorEventLoop)


def test_v2拒绝assume_applied且不改任务(test_dsn: str) -> None:
    task_id = _kill_during_sleep(test_dsn)
    before = _events(test_dsn, task_id)

    for flags in ([], ["--dry-run"]):
        result = _cli(["resume", task_id, "--assume-applied", *flags], test_dsn)
        assert result.returncode == 1
        assert "harness reconcile" in result.stderr
    assert _events(test_dsn, task_id) == before
    assert _task_row(test_dsn, task_id)["status"] == "running"


def test_dry_run只读不写(test_dsn: str) -> None:
    task_id = _kill_during_sleep(test_dsn)
    before = len(_events(test_dsn, task_id))

    result = _cli(["resume", task_id, "--dry-run"], test_dsn)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "dry-run：没有写入任何事件。" in result.stdout
    assert "待定副作用" in result.stdout
    assert len(_events(test_dsn, task_id)) == before
    assert _task_row(test_dsn, task_id)["status"] == "running"


def test_终态任务不能恢复(test_dsn: str) -> None:
    run = _cli(["run", str(TASK_FILE.with_name("task-001.yaml")), "--provider", "mock"], test_dsn)
    assert run.returncode == 0, run.stdout + run.stderr
    task_id = run.stdout.split("task_id:")[1].split()[0]

    result = _cli(["resume", task_id], test_dsn)

    assert result.returncode == 1
    assert "不需要恢复" in result.stderr
