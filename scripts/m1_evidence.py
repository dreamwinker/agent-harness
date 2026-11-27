#!/usr/bin/env python
"""m1_evidence.py — 一条命令产出 M1 的可核对证据。

为什么要有这个脚本：README 与 docs/benchmarks 里每个数字都必须能追到
"哪条命令、哪次提交、哪份原始输出"。手工复制粘贴时人会不自觉地把数字修好看，
所以把四件事串成一次可重跑的执行，并把原始 stdout 一起落盘。

用法：
    python scripts/m1_evidence.py                # 输出到 docs/benchmarks/raw/
    python scripts/m1_evidence.py --out /tmp/x

产出：
    <out>/<sha>-<utc时间>.json   原始数据（含每条命令的 stdout/stderr/耗时）
    stdout                       人读摘要（ASCII 为主，避免 Windows 控制台乱码）

任何一步返回非零，脚本就以 1 退出——宁可没有数字，也不要错数字。
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import subprocess
import sys
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DSN = "postgresql://harness:harness@localhost:5433/harness"


def _run(cmd: list[str], *, timeout: float = 900.0) -> dict[str, Any]:
    env = dict(os.environ)
    env.setdefault("PYTHONIOENCODING", "utf-8")
    started = time.perf_counter()
    try:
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
        stdout, stderr, code = proc.stdout, proc.stderr, proc.returncode
    except subprocess.TimeoutExpired as exc:
        stdout = exc.stdout or ""
        stderr = (exc.stderr or "") + f"\n[timeout after {timeout}s]"
        code = -1
    return {
        "cmd": " ".join(cmd),
        "returncode": code,
        "duration_s": round(time.perf_counter() - started, 3),
        "stdout": stdout,
        "stderr": stderr,
    }


def _git(*args: str) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=ROOT, capture_output=True, text=True, encoding="utf-8"
    )
    return proc.stdout.strip()


def _db_version(dsn: str) -> str:
    try:
        import psycopg

        with psycopg.connect(dsn, connect_timeout=3) as conn:
            row = conn.execute("select version()").fetchone()
        return str(row[0]) if row else "unknown"
    except Exception as exc:  # 证据收集不该把主流程带崩，记下原因即可
        return f"unavailable: {type(exc).__name__}: {exc}"


def _counter(pairs: list[str]) -> dict[str, int]:
    return dict(sorted(Counter(pairs).items()))


def _coverage_summary(path: Path) -> dict[str, Any]:
    """把 coverage 的 JSON 折成几个数字；解析失败不是致命问题，记原因就行。"""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        files = {
            name.split("harness")[-1].lstrip("\\/").replace("\\", "/") or name: round(
                data["summary"]["percent_covered"], 1
            )
            for name, data in payload["files"].items()
        }
        return {
            "total_percent": round(payload["totals"]["percent_covered"], 1),
            "by_module": dict(sorted(files.items())),
        }
    except (OSError, KeyError, TypeError, json.JSONDecodeError) as exc:
        return {"error": f"{type(exc).__name__}: {exc}"}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default="docs/benchmarks/raw", help="原始证据目录")
    parser.add_argument("--task", default="evals/tasks/task-001.yaml")
    parser.add_argument("--dsn", default=os.environ.get("DATABASE_URL", DEFAULT_DSN))
    args = parser.parse_args(argv)

    sha = _git("rev-parse", "--short", "HEAD")
    commit_date = _git("log", "-1", "--format=%aI")
    now = datetime.now(UTC)
    stamp = now.strftime("%Y%m%dT%H%M%SZ")

    steps: dict[str, dict[str, Any]] = {}
    steps["migrate"] = _run([sys.executable, "-m", "harness.db", "migrate"])
    steps["pytest"] = _run([sys.executable, "-m", "pytest", "-q"])

    # 覆盖率跑第二遍（约 6 秒）：把数字留在证据里，而不是靠人记
    cov_json = ROOT / ".coverage.json"
    steps["coverage"] = _run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "--cov=harness",
            "--cov-branch",
            f"--cov-report=json:{cov_json}",
            "--cov-report=term",
        ]
    )

    run = _run([sys.executable, "-m", "harness.cli", "run", args.task, "--provider", "mock"])
    steps["run"] = run
    task_id = ""
    for line in run["stdout"].splitlines():
        if line.startswith("task_id:"):
            task_id = line.split(":", 1)[1].strip()

    if task_id:
        steps["inspect"] = _run([sys.executable, "-m", "harness.cli", "inspect", task_id])
        steps["inspect_json"] = _run(
            [sys.executable, "-m", "harness.cli", "inspect", task_id, "--json"]
        )

    failures = [name for name, step in steps.items() if step["returncode"] != 0]

    evidence: dict[str, Any] = {
        "generated_at": now.isoformat(),
        "git_sha": sha,
        "commit_date": commit_date,
        "task_file": args.task,
        "task_id": task_id,
        "environment": {
            "python": sys.version.split()[0],
            "platform": platform.platform(),
            "database": _db_version(args.dsn),
        },
        "steps": steps,
        "failures": failures,
    }

    if "inspect_json" in steps:
        try:
            payload = json.loads(steps["inspect_json"]["stdout"])
            events = payload["events"]
            evidence["summary"] = {
                "task_status": payload["task"]["status"],
                "events": len(events),
                "seq_contiguous": [e["seq"] for e in events] == list(range(1, len(events) + 1)),
                "kinds": _counter([e["kind"] for e in events]),
                "phases": _counter(
                    [e["payload"]["phase"] for e in events if e["kind"] == "phase_enter"]
                ),
                "has_snapshot": payload.get("snapshot") is not None,
            }
        except (KeyError, TypeError, json.JSONDecodeError) as exc:
            evidence["summary_error"] = f"{type(exc).__name__}: {exc}"

    evidence["coverage"] = _coverage_summary(cov_json)
    cov_json.unlink(missing_ok=True)

    print(f"git {sha} ({commit_date})")
    db_line = evidence["environment"]["database"].splitlines()[0]
    print(f"python {evidence['environment']['python']}  db {db_line[:80]}")
    for name, step in steps.items():
        print(f"  {name:<12} rc={step['returncode']:<3} {step['duration_s']:>6.2f}s")
    cov = evidence["coverage"]
    if "total_percent" in cov:
        print(f"coverage {cov['total_percent']}%  {cov['by_module']}")

    # 只把全绿的运行落进 raw/：那个目录是"可引用的证据"，不是排查日志。
    # 失败时把 rc 和 stderr 留在终端，修复后重跑。
    if failures:
        for name in failures:
            tail = steps[name]["stderr"].strip().splitlines()[-3:]
            print(f"--- {name} stderr ---\n" + "\n".join(tail), file=sys.stderr)
        print(f"FAILED steps: {', '.join(failures)}（证据未落盘）", file=sys.stderr)
        return 1

    out_dir = Path(args.out)
    if not out_dir.is_absolute():
        out_dir = ROOT / out_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{sha}-{stamp}.json"
    path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    summary = evidence.get("summary", {})
    if summary:
        print(
            f"task {task_id} status={summary['task_status']} events={summary['events']} "
            f"seq_contiguous={summary['seq_contiguous']} snapshot={summary['has_snapshot']}"
        )
        print(f"kinds  {summary['kinds']}")
        print(f"phases {summary['phases']}")
    print(f"evidence -> {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
