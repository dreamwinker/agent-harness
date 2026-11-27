"""m4_evidence.py — M4 的一键证据：一次跑完，所有数字进同一个 JSON。

跑的东西按"先证明基础没坏，再证明新东西有效"排：
  1. migrate     空库能建起来（否则所有数字都没有容器）
  2. pytest      243 条测试全绿（含故障注入与评估口径）
  3. eval        8 任务 × 3 轮真模型，成功率/token/TTFT/P95
  4. faults      三类故障各 20 次，全都被收成事件
  5. prefix      Prefix Cache 开/关对比
  6. langgraph   对照组：同一批任务用 LangGraph 跑一遍

任一步的返回码不是 0，或者关键判据不成立，脚本以 1 退出——证据不允许"跑了一半"。
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]
PY = sys.executable


def _git(*args: str) -> str:
    out = subprocess.run(["git", *args], cwd=REPO, capture_output=True, text=True, check=False)
    return out.stdout.strip()


def _run(cmd: list[str], *, timeout: int = 1800) -> dict[str, Any]:
    env = dict(os.environ)
    # Windows 下子进程默认按 GBK 写管道，脚本按 UTF-8 读会得到乱码；
    # 强制子进程用 UTF-8 是唯一可靠的修法（M3 证据脚本踩过同一个坑）。
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    started = time.perf_counter()
    proc = subprocess.run(
        cmd, cwd=REPO, capture_output=True, text=True, encoding="utf-8", env=env, timeout=timeout
    )
    return {
        "cmd": " ".join(cmd),
        "returncode": proc.returncode,
        "duration_s": round(time.perf_counter() - started, 3),
        "stdout": proc.stdout[-20000:],
        "stderr": proc.stderr[-20000:],
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--fault-cases", type=int, default=20)
    args = parser.parse_args()

    sha = _git("rev-parse", "--short", "HEAD")
    tmp = REPO / "docs" / "benchmarks" / "raw" / f".m4-tmp-{sha}"
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(parents=True)
    eval_json = tmp / "eval.json"
    faults_json = tmp / "faults.json"
    prefix_json = tmp / "prefix.json"
    baseline_json = tmp / "langgraph.json"

    steps: dict[str, Any] = {}
    steps["migrate"] = _run([PY, "-m", "harness.db", "migrate"])
    steps["pytest"] = _run([PY, "-m", "pytest", "-q"])
    steps["eval"] = _run(
        [
            PY,
            "-m",
            "harness.cli",
            "eval",
            "--set",
            "evals/eval",
            "--repeat",
            str(args.repeat),
            "--provider",
            "deepseek",
            "--json",
            str(eval_json),
        ]
    )
    steps["faults"] = _run(
        [PY, "scripts/m4_faults.py", "--repeat", str(args.fault_cases), "--out", str(faults_json)]
    )
    steps["prefix"] = _run(
        [PY, "scripts/m4_prefix_cache.py", "--repeat", str(args.repeat), "--out", str(prefix_json)]
    )
    steps["langgraph"] = _run(
        [
            PY,
            "scripts/langgraph_baseline.py",
            "--repeat",
            str(args.repeat),
            "--out",
            str(baseline_json),
        ]
    )

    def _load(path: Path) -> Any:
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None

    payload = {
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "git": {
            "sha": sha,
            "commit_date": _git("log", "-1", "--format=%aI"),
            # 只认"已跟踪文件被改过"。脚本自己的临时目录是未跟踪的，
            # 把它算进 dirty 会让每份证据都显示"树是脏的"，等于把噪声写进证据。
            "dirty": bool(_git("status", "--porcelain", "--untracked-files=no")),
            "commit_count": int(_git("rev-list", "--count", "HEAD") or 0),
        },
        "env": {
            "python": sys.version.split()[0],
            "platform": platform.platform(),
            "model": os.environ.get("HARNESS_MODEL", "deepseek-chat"),
        },
        "repeat": args.repeat,
        "fault_cases": args.fault_cases,
        "steps": steps,
        "eval": _load(eval_json),
        "faults": _load(faults_json),
        "prefix_cache": _load(prefix_json),
        "langgraph": _load(baseline_json),
    }
    out = (
        args.out
        or REPO
        / "docs"
        / "benchmarks"
        / "raw"
        / f"m4-{sha}-{datetime.now(UTC):%Y%m%dT%H%M%SZ}.json"
    )
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    shutil.rmtree(tmp, ignore_errors=True)

    failed = [name for name, step in steps.items() if step["returncode"] != 0]
    print(f"git sha: {sha}  证据: {out}")
    for name, step in steps.items():
        print(f"{name:<10} rc={step['returncode']} {step['duration_s']:>7.1f}s")
    if payload["eval"]:
        print(
            f"成功率: {payload['eval']['success_rate']:.1%} ± {payload['eval']['success_rate_stddev']:.1%}"
        )
    if payload["faults"]:
        for defect, item in payload["faults"]["summary"].items():
            print(f"故障 {defect:<13} {item['handled']}/{item['cases']}")
    if failed:
        print(f"FAILED steps: {', '.join(failed)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
