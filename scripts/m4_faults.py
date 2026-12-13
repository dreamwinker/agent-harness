"""m4_faults.py — 故障注入证据：三类故障各跑 N 次，统计"有没有被干净地收住"。

判据不是"没出错"——故障注入本来就是要出错。判据是：
  1. 进程没崩（每条都跑完了）；
  2. 事件日志里有且只有一条 error，且类型可辨认；
  3. 任务落在 failed，而不是 succeeded/waiting；
  4. 没有补一条假的 tool_result。

输出写到 docs/benchmarks/raw/m4-faults-<sha>-<utc>.json，供 m4-run.md 引用。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import platform
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from harness.faults import DEFECTS, faulty_provider, register_slow_tool
from harness.fsm import EventKind, TaskStatus
from harness.llm.mock import MockProvider
from harness.runtime import Runtime, TaskSpec
from harness.store import open_store

REPO = Path(__file__).resolve().parents[1]


def _git(*args: str) -> str:
    out = subprocess.run(
        ["git", *args],
        cwd=REPO,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    return out.stdout.strip()


def _spec(defect: str, index: int) -> TaskSpec:
    tools = ["slow_echo"] if defect == "tool_timeout" else ["echo"]
    return TaskSpec(
        id=f"fault-{defect}-{index + 1:02d}",
        goal="注入一次故障，观察运行时是否把它变成可审计的事件",
        budget_tokens=20000,
        max_steps=3,
        tools=tools,
    )


async def _one(defect: str, index: int) -> dict[str, Any]:
    store = await open_store(os.environ["DATABASE_URL"])
    try:
        if defect == "tool_timeout":
            register_slow_tool()
            provider: Any = MockProvider(script=(("slow_echo", {"sleep_s": 0.3}),), final_text="x")
        else:
            provider = faulty_provider(defect)
        started = time.perf_counter()
        result = await Runtime(store, provider, _spec(defect, index), model="deepseek-chat").run()
        duration_s = time.perf_counter() - started
        events = await store.list_events(result.task_id)
        errors = [e for e in events if e.kind is EventKind.ERROR]
        kinds = [e.kind for e in events]
        error = errors[0].payload if errors else {}
        return {
            "index": index + 1,
            "task_id": result.task_id,
            "status": result.status.value,
            "duration_s": round(duration_s, 3),
            "events": len(events),
            "error_type": error.get("type"),
            "error_message": error.get("message"),
            "has_tool_result": EventKind.TOOL_RESULT in kinds,
            # 干净收住 = failed + 恰好一条 error + 没伪造 tool_result
            "handled": (
                result.status is TaskStatus.FAILED
                and len(errors) == 1
                and EventKind.TOOL_RESULT not in kinds
            ),
        }
    finally:
        await store.aclose()


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repeat", type=int, default=20, help="每类故障跑多少次")
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args()

    results: dict[str, list[dict[str, Any]]] = {defect: [] for defect in DEFECTS}
    for defect in DEFECTS:
        if defect == "tool_timeout":
            # 压低上限，否则 20 次 × 60 秒 = 20 分钟
            os.environ["HARNESS_TOOL_TIMEOUT_S"] = "0.1"
        for index in range(args.repeat):
            results[defect].append(await _one(defect, index))

    summary = {
        defect: {
            "cases": len(rows),
            "handled": sum(1 for row in rows if row["handled"]),
            "rate": round(sum(1 for row in rows if row["handled"]) / len(rows), 4),
            "error_types": sorted({str(row["error_type"]) for row in rows}),
        }
        for defect, rows in results.items()
    }

    sha = _git("rev-parse", "--short", "HEAD")
    payload = {
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "git": {
            "sha": sha,
            "commit_date": _git("log", "-1", "--format=%aI"),
            "dirty": bool(_git("status", "--porcelain")),
        },
        "env": {
            "python": sys.version.split()[0],
            "platform": platform.platform(),
            "database_url": os.environ.get("DATABASE_URL", ""),
        },
        "repeat": args.repeat,
        "summary": summary,
        "cases": results,
    }
    out = args.out or REPO / "docs" / "benchmarks" / "raw" / f"m4-faults-{sha}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    for defect, item in summary.items():
        print(f"{defect:<14} {item['handled']}/{item['cases']}  {item['error_types']}")
    print(f"写入: {out}")

    failed = [defect for defect, item in summary.items() if item["handled"] != item["cases"]]
    if failed:
        print(f"FAILED defects: {', '.join(failed)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main(), loop_factory=asyncio.SelectorEventLoop))
