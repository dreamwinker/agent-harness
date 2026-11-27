"""m2_evidence.py — 一条命令产出 M2（崩溃恢复）的原始证据。

M2 的核心主张不是"能重启"，而是"杀掉进程之后能证明自己没有重做副作用、
没有重放跑偏"。这种东西没法靠嘴说，只能现场做一遍并留下原始输出，所以本脚本：

1. 应用迁移（真库）；
2. 跑全量 pytest（含 6 条真 taskkill 的恢复测试）；
3. 现场做一次恢复实验：起子进程跑到 sleep 中间 → taskkill /F → 查 effects →
   `resume --assume-applied` → 查状态/事件/副作用；
4. 把每一步的命令、返回码、耗时、原始输出，以及 resume_ms、缓存命中率、
   effects 行数写进 `docs/benchmarks/raw/<sha>-<utc>.json`。

任何一步失败（rc != 0、恢复后不是 succeeded、副作用行数不对）都会 exit 1：
证据脚本不允许"打了一大堆 JSON 但其实失败了"。
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import platform
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from harness.config import load_settings  # noqa: E402

TASK = ROOT / "evals" / "tasks" / "task-002-resume.yaml"
KILL_TIMEOUT_S = 60.0


def _run(cmd: list[str], *, env: dict[str, str], timeout: float = 900.0) -> dict[str, Any]:
    started = time.perf_counter()
    proc = subprocess.run(
        cmd,
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=timeout,
    )
    return {
        "cmd": " ".join(cmd),
        "returncode": proc.returncode,
        "duration_s": round(time.perf_counter() - started, 3),
        "stdout": proc.stdout,
        "stderr": proc.stderr,
    }


def _connect(dsn: str) -> psycopg.Connection[Any]:
    return psycopg.connect(dsn, autocommit=True, connect_timeout=5)


def _newest_task(dsn: str) -> str | None:
    with _connect(dsn) as conn:
        row = conn.execute("select id from tasks order by created_at desc limit 1").fetchone()
    return None if row is None else str(row[0])


def _wait_sleep_tool_call(dsn: str, task_id: str, timeout: float) -> float | None:
    """等到 sleep 的 tool_call 落库，返回等了多久；超时返回 None。

    此刻 handler 正在 sleep：intent 已写、applied_at 未写，正是最难的窗口。
    """
    started = time.perf_counter()
    deadline = started + timeout
    while time.perf_counter() < deadline:
        with _connect(dsn) as conn:
            row = conn.execute(
                "select 1 from events where task_id = %s and kind = 'tool_call' "
                "and payload->>'tool' = 'sleep' limit 1",
                (task_id,),
            ).fetchone()
        if row is not None:
            return round(time.perf_counter() - started, 3)
        time.sleep(0.02)
    return None


def _kill(pid: int) -> None:
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True, check=False)
    else:
        os.kill(pid, 9)


def _effects(dsn: str, task_id: str) -> list[dict[str, Any]]:
    with _connect(dsn) as conn:
        conn.row_factory = psycopg.rows.dict_row
        rows = conn.execute(
            "select idem_key, intent_at, applied_at, result from effects "
            "where task_id = %s order by intent_at",
            (task_id,),
        ).fetchall()
    return [
        {
            **dict(row),
            "intent_at": row["intent_at"].isoformat(),
            "applied_at": None if row["applied_at"] is None else row["applied_at"].isoformat(),
        }
        for row in rows
    ]


def _events(dsn: str, task_id: str) -> list[dict[str, Any]]:
    with _connect(dsn) as conn:
        conn.row_factory = psycopg.rows.dict_row
        rows = conn.execute(
            "select seq, kind, payload from events where task_id = %s order by seq", (task_id,)
        ).fetchall()
    return [dict(row) for row in rows]


def _status(dsn: str, task_id: str) -> str:
    with _connect(dsn) as conn:
        row = conn.execute("select status from tasks where id = %s", (task_id,)).fetchone()
    return "" if row is None else str(row[0])


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=ROOT, capture_output=True, text=True, encoding="utf-8"
    ).stdout.strip()


def _parse_resume(stdout: str) -> dict[str, Any]:
    info: dict[str, Any] = {}
    for line in stdout.splitlines():
        if "首条新事件耗时" in line:
            tail = line.rsplit("首条新事件耗时", 1)[1]
            number = tail.strip().split()[0]
            with contextlib.suppress(ValueError):
                info["resume_ms_reported"] = float(number)
        if "缓存命中率" in line:
            tail = line.rsplit("缓存命中率", 1)[1].strip().rstrip("%")
            with contextlib.suppress(ValueError):
                info["cache_hit_rate_reported"] = float(tail) / 100.0
        if line.startswith("status:"):
            info["status"] = line.split(":", 1)[1].strip()
        if line.startswith("events:"):
            parts = line.split()
            info["events"] = int(parts[1])
            info["steps"] = int(parts[3])
            info["tools"] = int(parts[5])
    return info


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="产出 M2 恢复证据")
    parser.add_argument("--out", default="docs/benchmarks/raw", help="原始 JSON 目录")
    parser.add_argument("--dsn", default=None, help="覆盖 DATABASE_URL")
    args = parser.parse_args(argv)

    settings = load_settings()
    dsn = args.dsn or settings.database_url
    env = dict(os.environ)
    env["DATABASE_URL"] = dsn
    env.setdefault("HARNESS_PROVIDER", "mock")

    steps: list[dict[str, Any]] = []
    failure: list[str] = []

    # 1) 迁移
    steps.append(_run([sys.executable, "-m", "harness.db", "migrate"], env=env))
    if steps[-1]["returncode"] != 0:
        failure.append("migrate")

    # 2) 全量测试（含真 taskkill 的恢复测试）
    steps.append(_run([sys.executable, "-m", "pytest", "-q"], env=env))
    if steps[-1]["returncode"] != 0:
        failure.append("pytest")

    # 3) 恢复实验
    experiment_started = time.perf_counter()
    before = _newest_task(dsn)
    child = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "harness.cli",
            "run",
            str(TASK),
            "--provider",
            "mock",
            "--mock-plan",
            "resume",
        ],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
    )
    task_id: str | None = None
    deadline = time.perf_counter() + KILL_TIMEOUT_S
    while time.perf_counter() < deadline and task_id is None:
        newest = _newest_task(dsn)
        if newest is not None and newest != before:
            task_id = newest
        else:
            time.sleep(0.02)

    waited = None if task_id is None else _wait_sleep_tool_call(dsn, task_id, KILL_TIMEOUT_S)
    kill_step: dict[str, Any] = {
        "cmd": f"harness run {TASK.relative_to(ROOT)} --provider mock --mock-plan resume  (子进程 pid 随后 taskkill /F)",
        "task_id": task_id,
        "waited_sleep_tool_call_s": waited,
    }
    if task_id is None or waited is None:
        kill_step["returncode"] = 1
        kill_step["stderr"] = "没等到 sleep 的 tool_call，实验不成立"
        kill_step["stdout"] = ""
        steps.append(kill_step)
        failure.append("kill")
    else:
        killed_at = time.perf_counter()
        _kill(child.pid)
        try:
            out, err = child.communicate(timeout=30)
        except subprocess.TimeoutExpired:  # pragma: no cover
            child.kill()
            out, err = child.communicate()
        kill_step.update(
            {
                "returncode": child.returncode,
                "stdout": out,
                "stderr": err,
                "kill_to_exit_s": round(time.perf_counter() - killed_at, 3),
                "status_after_kill": _status(dsn, task_id),
                "effects_after_kill": _effects(dsn, task_id),
            }
        )
        steps.append(kill_step)

        steps.append(
            _run(
                [sys.executable, "-m", "harness.cli", "resume", task_id, "--assume-applied"],
                env=env,
            )
        )
        if steps[-1]["returncode"] != 0:
            failure.append("resume")
        steps.append(_run([sys.executable, "-m", "harness.cli", "inspect", task_id], env=env))
        if steps[-1]["returncode"] != 0:
            failure.append("inspect")
        steps.append(
            _run([sys.executable, "-m", "harness.cli", "inspect", task_id, "--json"], env=env)
        )
        if steps[-1]["returncode"] != 0:
            failure.append("inspect_json")

    payload: dict[str, Any] = {
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "command": "python scripts/m2_evidence.py",
        "note": "重生成前请先 docker compose down -v && docker compose up -d db && 等 healthy；"
        "否则 migrate 那一步不是空库首次应用。",
        "git": {
            "sha": _git("rev-parse", "--short", "HEAD"),
            "commit_date": _git("log", "-1", "--format=%aI"),
        },
        "env": {
            "python": sys.version.split()[0],
            "platform": platform.platform(),
            "database_url": dsn.replace(settings.database_url, dsn) if args.dsn else "<默认>",
        },
        "steps": steps,
    }

    if not failure:
        task_id = str(kill_step["task_id"])
        events = _events(dsn, task_id)
        effects = _effects(dsn, task_id)
        resume_info = _parse_resume(str(steps[3]["stdout"]))
        summary = {
            "task_id": task_id,
            "status_after_resume": _status(dsn, task_id),
            "events": len(events),
            "seq_contiguous": [event["seq"] for event in events] == list(range(1, len(events) + 1)),
            "tool_calls": sum(1 for event in events if event["kind"] == "tool_call"),
            "effects": len(effects),
            "effects_unapplied": sum(1 for effect in effects if effect["applied_at"] is None),
            "reused_or_assumed": [
                {
                    "tool": event["payload"].get("tool"),
                    "reused": bool(event["payload"].get("reused")),
                    "assumed_applied": bool(event["payload"].get("assumed_applied")),
                }
                for event in events
                if event["kind"] == "tool_result"
            ],
            "resume_ms_reported": resume_info.get("resume_ms_reported"),
            "cache_hit_rate_reported": resume_info.get("cache_hit_rate_reported"),
            "experiment_wall_s": round(time.perf_counter() - experiment_started, 3),
        }
        payload["summary"] = summary
        if summary["status_after_resume"] != "succeeded":
            failure.append("status")
        if summary["effects_unapplied"] != 0:
            failure.append("effects_unapplied")
        if summary["tool_calls"] != 3:
            failure.append("tool_calls")
        if summary["cache_hit_rate_reported"] != 1.0:
            failure.append("cache_hit")

    out_dir = ROOT / args.out
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    target = out_dir / f"{payload['git']['sha']}-{stamp}.json"
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    sys.stdout.write(f"证据已写入 {target.relative_to(ROOT)}\n")
    if failure:
        sys.stderr.write(f"FAILED steps: {', '.join(failure)}\n")
        return 1
    summary = payload["summary"]
    sys.stdout.write(
        f"恢复成功：task {summary['task_id']}，事件 {summary['events']} 条，"
        f"工具调用 {summary['tool_calls']} 次，副作用 {summary['effects']} 行（未完成 0），"
        f"resume_ms={summary['resume_ms_reported']}，缓存命中率 {summary['cache_hit_rate_reported']}\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
