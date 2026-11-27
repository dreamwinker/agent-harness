"""m3_evidence.py — 一条命令产出 M3（审批闸门 + 沙箱隔离）的原始证据。

M3 的主张有两半，两半都不靠嘴说：

1. **中高风险工具没有人的批准就不执行**。所以现场跑一个第一步就要写文件的
   任务，`run` 必须停在 waiting_approval，而且此时事件里**不能有 tool_call**；
   然后 `approve --yes`，同一个任务继续跑完。
2. **能执行代码的破坏半径被收在容器里**。这四条（断网、只读挂载、内存上限、
   越界写）由 `tests/test_sandbox.py` 真跑容器验证，本脚本单独再跑一次该文件，
   把每条用例的名字与结果记进证据里。

每一步的命令、返回码、耗时、原始输出写进 `docs/benchmarks/raw/<sha>-<utc>.json`。
任何一步不符合预期（run 没停住、停住前出现了 tool_call、批准后没 succeeded、
写了两次文件、沙箱用例没全过）都 exit 1：证据脚本不允许"打了一大堆 JSON 但其实失败了"。
"""

from __future__ import annotations

import argparse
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

TASK = ROOT / "evals" / "tasks" / "task-003-approval.yaml"
SANDBOX_TESTS = ROOT / "tests" / "test_sandbox.py"
WRITTEN_FILE = ROOT / "runs" / "workspace" / "approval-demo.txt"

# 子 agent 那条主张（"只许交带证据的结论，且主上下文增量 ≤800 token"）不需要真模型
# 也能验：喂一份没 evidence 的摘要必须被拒，喂一份结论超长的合法摘要必须被裁到
# 预算内且证据条数不变。这段代码就是证据步骤本身，读的人可以照着重跑。
SUBAGENT_DEMO = r"""
import json, sys
sys.path.insert(0, r"{src}")
from harness.subagent import InvalidSummary, estimate_tokens, pack_summary, validate_summary

result = {}
# 1) 没有证据的结论：必须被拒，而不是被当成"模型说它改好了"
bad = {"conclusion": "我改好了", "evidence": [], "pending": []}
try:
    validate_summary(bad)
    result["bad_summary"] = "accepted"
except InvalidSummary as exc:
    result["bad_summary"] = type(exc).__name__
    result["bad_summary_message"] = str(exc)

# 2) 合法但装不下的摘要：压缩后必须 ≤800 token，且 evidence 一条都不能少
long_conclusion = "结论：" + ("这一步做了很多事。" * 100)[:990]
good = {
    "conclusion": long_conclusion,
    "evidence": [
        {
            "claim": f"第 {i} 条断言：" + "证据链完整" * 30,
            "source": f"event:tool_result:{i}",
            "quote": "原始输出片段" * 30,
        }
        for i in range(1, 11)
    ],
    "pending": ["把 --assume-applied 的语义写进文档"],
}
packed = pack_summary(validate_summary(good))
parsed = json.loads(packed)
result["packed_tokens"] = estimate_tokens(packed)
result["packed_chars"] = len(packed)
result["packed_evidence_count"] = len(parsed["evidence"])
result["conclusion_chars_after"] = len(parsed["conclusion"])
result["conclusion_chars_before"] = len(long_conclusion)
result["quote_chars_after"] = max((len(e.get("quote", "")) for e in parsed["evidence"]), default=0)
result["quote_chars_before"] = len(good["evidence"][0]["quote"])
print(json.dumps(result, ensure_ascii=False))
"""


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


def _task_id_from(stdout: str) -> str | None:
    for line in stdout.splitlines():
        if line.startswith("task_id:"):
            return line.split(":", 1)[1].strip()
    return None


def _status(dsn: str, task_id: str) -> str:
    with _connect(dsn) as conn:
        row = conn.execute("select status from tasks where id = %s", (task_id,)).fetchone()
    return "" if row is None else str(row[0])


def _events(dsn: str, task_id: str) -> list[dict[str, Any]]:
    with _connect(dsn) as conn:
        conn.row_factory = psycopg.rows.dict_row
        rows = conn.execute(
            "select seq, kind, payload, idem_key from events where task_id = %s order by seq",
            (task_id,),
        ).fetchall()
    return [dict(row) for row in rows]


def _approvals(dsn: str, task_id: str) -> list[dict[str, Any]]:
    with _connect(dsn) as conn:
        conn.row_factory = psycopg.rows.dict_row
        rows = conn.execute(
            "select id, seq, tool, args, risk, status, decided_by, decided_at, expires_at "
            "from approvals where task_id = %s order by seq",
            (task_id,),
        ).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        item["id"] = str(item["id"])
        for key in ("decided_at", "expires_at"):
            value = item[key]
            item[key] = None if value is None else value.isoformat()
        out.append(item)
    return out


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=ROOT, capture_output=True, text=True, encoding="utf-8"
    ).stdout.strip()


def _file_state() -> dict[str, Any]:
    """写到磁盘上的那个文件到底存在几次、内容是什么、什么时候写的。

    审批闸门最容易被"看起来对了"骗过：事件里只有一次 tool_call，但 handler
    可能被执行了两次。所以除了事件，还要看磁盘上的东西。
    """
    if not WRITTEN_FILE.exists():
        return {"path": str(WRITTEN_FILE.relative_to(ROOT)), "exists": False}
    stat = WRITTEN_FILE.stat()
    return {
        "path": str(WRITTEN_FILE.relative_to(ROOT)),
        "exists": True,
        "bytes": stat.st_size,
        "mtime": datetime.fromtimestamp(stat.st_mtime, tz=UTC).isoformat(timespec="seconds"),
        "content": WRITTEN_FILE.read_text(encoding="utf-8"),
    }


def _summarize(events: list[dict[str, Any]]) -> dict[str, Any]:
    kinds: dict[str, int] = {}
    phases: list[str] = []
    for event in events:
        kinds[event["kind"]] = kinds.get(event["kind"], 0) + 1
        if event["kind"] == "phase_enter":
            phases.append(str(event["payload"].get("phase")))
    approval_request_seqs = [e["seq"] for e in events if e["kind"] == "approval_request"]
    tool_call_seqs = [e["seq"] for e in events if e["kind"] == "tool_call"]
    decision_seqs = [e["seq"] for e in events if e["kind"] == "approval_decision"]
    return {
        "events": len(events),
        "seq_contiguous": [e["seq"] for e in events] == list(range(1, len(events) + 1)),
        "kinds": kinds,
        "phases": phases,
        "approval_request_seqs": approval_request_seqs,
        "approval_decision_seqs": decision_seqs,
        "tool_call_seqs": tool_call_seqs,
        # 批准之后的每一次工具调用都必须晚于审批决定；这条比"事件顺序看起来对"更硬。
        "all_tool_calls_after_decision": (
            None
            if not tool_call_seqs or not decision_seqs
            else min(tool_call_seqs) > min(decision_seqs)
        ),
    }


def _sandbox_cases(stdout: str) -> list[dict[str, str]]:
    """从 pytest -rA 的简短汇总里抠出"哪条用例过了"。"""
    cases: list[dict[str, str]] = []
    for line in stdout.splitlines():
        stripped = line.strip()
        for verdict in ("PASSED", "FAILED", "ERROR", "SKIPPED"):
            prefix = f"{verdict} "
            if stripped.startswith(prefix):
                cases.append({"verdict": verdict.lower(), "test": stripped[len(prefix) :]})
                break
    return cases


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="产出 M3 审批与沙箱证据")
    parser.add_argument("--out", default="docs/benchmarks/raw", help="原始 JSON 目录")
    parser.add_argument("--dsn", default=None, help="覆盖 DATABASE_URL")
    args = parser.parse_args(argv)

    settings = load_settings()
    dsn = args.dsn or settings.database_url
    env = dict(os.environ)
    env["DATABASE_URL"] = dsn
    env.setdefault("HARNESS_PROVIDER", "mock")
    # 子进程的 stdout 是管道，Windows 下 Python 默认按 GBK 编码写；本脚本按 UTF-8 读，
    # 不显式指定就会把中文用例名读成一串替换字符（第一次跑就是这么翻车的）。
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"

    steps: list[dict[str, Any]] = []
    failure: list[str] = []

    # 0) 先把上次留下的演示文件删掉：否则"文件存在"根本不是这次写的。
    WRITTEN_FILE.unlink(missing_ok=True)

    # 1) 迁移
    steps.append(_run([sys.executable, "-m", "harness.db", "migrate"], env=env))
    if steps[-1]["returncode"] != 0:
        failure.append("migrate")

    # 2) 全量测试
    steps.append(_run([sys.executable, "-m", "pytest", "-q"], env=env))
    if steps[-1]["returncode"] != 0:
        failure.append("pytest")

    # 3) 沙箱四条隔离用例单独跑一遍，取用例名与结果
    steps.append(_run([sys.executable, "-m", "pytest", str(SANDBOX_TESTS), "-q", "-rA"], env=env))
    sandbox_cases = _sandbox_cases(str(steps[-1]["stdout"]))
    steps[-1]["cases"] = sandbox_cases
    if steps[-1]["returncode"] != 0:
        failure.append("sandbox_tests")
    # 四条隔离用例必须都在：少一条就说明"能拦住"只拦住了其中一部分。
    for keyword in ("断网", "只读", "内存", "越界"):
        if not any(keyword in case["test"] for case in sandbox_cases):
            failure.append(f"sandbox_case_missing:{keyword}")

    # 4) 子 agent 摘要闸门：没证据的要被拒，超长结论要被裁进 800 token 且证据不丢
    steps.append(
        _run(
            [
                sys.executable,
                "-c",
                SUBAGENT_DEMO.replace("{src}", str(ROOT / "src")),
            ],
            env=env,
        )
    )
    subagent: dict[str, Any] = {}
    if steps[-1]["returncode"] != 0:
        failure.append("subagent_demo")
    else:
        try:
            subagent = json.loads(str(steps[-1]["stdout"]).strip().splitlines()[-1])
        except (ValueError, IndexError):
            failure.append("subagent_demo_output")
        steps[-1]["result"] = subagent
        if subagent.get("bad_summary") != "InvalidSummary":
            failure.append("subagent_missing_evidence_accepted")
        if subagent.get("packed_tokens", 10**9) > 800:
            failure.append("subagent_over_budget")
        if subagent.get("packed_evidence_count") != 10:
            failure.append("subagent_evidence_dropped")

    # 5) 跑到审批闸门就停：这一步不允许有任何 tool_call
    steps.append(
        _run(
            [
                sys.executable,
                "-m",
                "harness.cli",
                "run",
                str(TASK),
                "--provider",
                "mock",
                "--mock-plan",
                "approval",
            ],
            env=env,
        )
    )
    task_id = _task_id_from(str(steps[-1]["stdout"]))
    steps[-1]["task_id"] = task_id
    run_step = steps[-1]
    waiting_status = "" if task_id is None else _status(dsn, task_id)
    steps[-1]["status_after_run"] = waiting_status
    if task_id is None or waiting_status != "waiting_approval":
        failure.append("run_did_not_wait")

    if task_id is not None:
        before = {
            "status": waiting_status,
            "events": len(_events(dsn, task_id)),
            "approvals": _approvals(dsn, task_id),
            "summary": _summarize(_events(dsn, task_id)),
            "written_file_before_approval": _file_state(),
        }
        # 闸门真正要证明的是这一条：批准之前工具一次都没执行。
        if before["summary"]["tool_call_seqs"]:
            failure.append("tool_call_before_approval")
        if before["written_file_before_approval"]["exists"]:
            failure.append("file_written_before_approval")

        steps.append(_run([sys.executable, "-m", "harness.cli", "inspect", task_id], env=env))
        if steps[-1]["returncode"] != 0:
            failure.append("inspect_waiting")
        steps.append(
            _run([sys.executable, "-m", "harness.cli", "inspect", task_id, "--json"], env=env)
        )
        if steps[-1]["returncode"] != 0:
            failure.append("inspect_waiting_json")
        steps.append(_run([sys.executable, "-m", "harness.cli", "pending"], env=env))
        if steps[-1]["returncode"] != 0:
            failure.append("pending")

        # 5) 人点一下「批准」，任务自己跑完
        approve_started = time.perf_counter()
        steps.append(
            _run(
                [
                    sys.executable,
                    "-m",
                    "harness.cli",
                    "approve",
                    task_id,
                    "--yes",
                    "--by",
                    "m3-evidence",
                ],
                env=env,
            )
        )
        steps[-1]["wall_s"] = round(time.perf_counter() - approve_started, 3)
        if steps[-1]["returncode"] != 0:
            failure.append("approve")

        steps.append(_run([sys.executable, "-m", "harness.cli", "inspect", task_id], env=env))
        if steps[-1]["returncode"] != 0:
            failure.append("inspect_after")
        steps.append(
            _run([sys.executable, "-m", "harness.cli", "inspect", task_id, "--json"], env=env)
        )
        if steps[-1]["returncode"] != 0:
            failure.append("inspect_after_json")
    else:
        before = {}

    payload: dict[str, Any] = {
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "command": "python scripts/m3_evidence.py",
        "note": "重生成前请先 docker compose down -v && docker compose up -d db && 等 healthy；"
        "否则 migrate 那一步不是空库首次应用。每次运行前脚本会先删掉演示文件，"
        "这样'文件存在'只能来自本次批准后的执行。",
        "git": {
            "sha": _git("rev-parse", "--short", "HEAD"),
            "commit_date": _git("log", "-1", "--format=%aI"),
        },
        "env": {
            "python": sys.version.split()[0],
            "platform": platform.platform(),
        },
        "steps": steps,
        "gate": before,
    }

    if task_id is not None:
        events = _events(dsn, task_id)
        approvals = _approvals(dsn, task_id)
        summary = {
            "task_id": task_id,
            "status": _status(dsn, task_id),
            "events": len(events),
            **_summarize(events),
            "approvals": len(approvals),
            "approval_status": [row["status"] for row in approvals],
            "approval_tool": [row["tool"] for row in approvals],
            "approval_risk": [row["risk"] for row in approvals],
            "decided_by": [row["decided_by"] for row in approvals],
            "tool_calls": len([e for e in events if e["kind"] == "tool_call"]),
            "tool_result_reused": [
                bool(e["payload"].get("reused")) for e in events if e["kind"] == "tool_result"
            ],
            "written_file": _file_state(),
            "sandbox_cases": sandbox_cases,
            "sandbox_passed": sum(1 for case in sandbox_cases if case["verdict"] == "passed"),
            "sandbox_failed": sum(
                1 for case in sandbox_cases if case["verdict"] in {"failed", "error"}
            ),
            "subagent": subagent,
        }
        payload["summary"] = summary
        if summary["status"] != "succeeded":
            failure.append("final_status")
        if summary["tool_calls"] != 3:
            failure.append("tool_calls")
        if summary["approval_status"] != ["approved"]:
            failure.append("approval_status")
        if summary["written_file"].get("content") != "approved by human":
            failure.append("written_file")
        if summary["tool_result_reused"] and any(summary["tool_result_reused"]):
            failure.append("tool_result_reused")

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
        f"审批闸门：run 停在 {run_step['status_after_run']}，批准前 tool_call "
        f"{len(payload['gate']['summary']['tool_call_seqs'])} 次、文件未写；"
        f"批准后 succeeded，tool_call {summary['tool_calls']} 次，"
        f"沙箱用例 {summary['sandbox_passed']} passed / {summary['sandbox_failed']} failed，"
        f"摘要 {summary['subagent'].get('packed_tokens')} token、证据 "
        f"{summary['subagent'].get('packed_evidence_count')} 条\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
