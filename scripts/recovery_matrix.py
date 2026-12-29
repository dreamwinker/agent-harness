"""Run process-crash recovery trials against PostgreSQL and an independent receipt ledger.

This is an evidence runner, not a unit test. Every row is written from an observed
worker exit, PostgreSQL state, and the receipt service's SQLite ledger. Unsupported
or failed trials remain in the JSON output and make the command return non-zero.
"""

# The standalone runner adds its sibling package to sys.path before project imports.
# ruff: noqa: E402

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import platform
import subprocess
import sys
import time
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from scripts.receipt_service import ReceiptClient

from harness.fsm import TaskStatus
from harness.llm.mock import MockProvider
from harness.reconciliation import Reconciler
from harness.runtime import Runtime, TaskSpec
from harness.store import Store
from harness.tools.registry import Tool, register

CHECKPOINTS = {
    "intent": "after_intent",
    "external_receipt": "after_external_receipt",
    "effect_saved": "after_effect_saved",
}


def _task_spec(task_id: str) -> TaskSpec:
    return TaskSpec(
        id=task_id,
        goal="Write one approved business receipt and report its operation id.",
        budget_tokens=20000,
        max_steps=2,
        tools=("receipt_write",),
    )


def _register_receipt_tool(base_url: str) -> None:
    from harness.tools.registry import REGISTRY

    if "receipt_write" in REGISTRY:
        del REGISTRY["receipt_write"]

    def write(args: Any) -> dict[str, Any]:
        client = ReceiptClient(base_url)
        return client.write(str(args["operation_id"]), {"amount": int(args["amount"])})

    register(
        Tool(
            name="receipt_write",
            description="Apply one business operation using its stable operation id.",
            params_schema={
                "type": "object",
                "properties": {
                    "operation_id": {"type": "string"},
                    "amount": {"type": "integer"},
                },
                "required": ["operation_id", "amount"],
                "additionalProperties": False,
            },
            risk="medium",
            handler=write,
            side_effect="write",
            operation_key=lambda args: str(args["operation_id"]),
            implementation_version="recovery-matrix-v1",
            resource_scope="sqlite-receipt-ledger",
        )
    )


def _checkpoint(path: Path, payload: dict[str, Any]) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    while True:
        time.sleep(0.1)


async def _worker(args: argparse.Namespace) -> int:
    dsn = os.environ["DATABASE_URL"]
    base_url = args.receipt_url
    _register_receipt_tool(base_url)
    store = await Store.connect(dsn)
    try:
        if args.start_gate is not None:
            args.ready_file.write_text(str(os.getpid()), encoding="utf-8")
            while not args.start_gate.exists():  # noqa: ASYNC110
                await asyncio.sleep(0.02)
        original_begin = store.begin_effect
        original_finish = store.finish_effect

        async def begin(task_id: str, key: str) -> bool:
            first = await original_begin(task_id, key)
            if first and args.stop_at == "after_intent":
                _checkpoint(args.ready_file, {"task_id": task_id, "point": args.stop_at})
            return first

        async def finish(
            task_id: str,
            key: str,
            result: Any,
            *,
            expected_version: int | None = None,
        ) -> None:
            await original_finish(task_id, key, result, expected_version=expected_version)
            if args.stop_at == "after_effect_saved":
                _checkpoint(args.ready_file, {"task_id": task_id, "point": args.stop_at})

        store.begin_effect = begin  # type: ignore[method-assign]
        store.finish_effect = finish  # type: ignore[method-assign]

        # External-write boundary is deterministic: the independent service has
        # committed its SQLite transaction before this signal is emitted.
        if args.stop_at == "after_external_receipt":
            from harness.tools.registry import REGISTRY

            tool = REGISTRY["receipt_write"]
            old_handler = tool.handler

            def pausing_handler(values: Any) -> dict[str, Any]:
                result = old_handler(values)
                _checkpoint(
                    args.ready_file,
                    {"task_id": args.task_id, "point": args.stop_at, "receipt": result},
                )
                return result

            REGISTRY["receipt_write"] = replace(tool, handler=pausing_handler)

        runtime = Runtime(
            store,
            MockProvider(
                script=(("receipt_write", {"operation_id": args.operation_id, "amount": 1}),)
            ),
            _task_spec(args.task_id),
            model="evidence-mock",
        )
        result = await runtime.resume(args.task_id)
        print(json.dumps({"task_id": result.task_id, "status": result.status.value}))
        return 0
    finally:
        await store.aclose()


def _spawn_worker(
    task_id: str,
    operation_id: str,
    receipt_url: str,
    *,
    stop_at: str | None = None,
    ready_file: Path | None = None,
    start_gate: Path | None = None,
) -> subprocess.Popen[str]:
    command = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--worker",
        "--task-id",
        task_id,
        "--operation-id",
        operation_id,
        "--receipt-url",
        receipt_url,
    ]
    if stop_at is not None:
        command.extend(["--stop-at", stop_at, "--ready-file", str(ready_file)])
    if start_gate is not None:
        command.extend(["--start-gate", str(start_gate), "--ready-file", str(ready_file)])
    return subprocess.Popen(
        command,
        cwd=REPO,
        env=os.environ.copy(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


async def _create_approved_task(dsn: str, base_url: str, label: str, operation_id: str) -> str:
    _register_receipt_tool(base_url)
    store = await Store.connect(dsn)
    try:
        runtime = Runtime(
            store,
            MockProvider(script=(("receipt_write", {"operation_id": operation_id, "amount": 1}),)),
            _task_spec(label),
            model="evidence-mock",
        )
        result = await runtime.run()
        if result.status is not TaskStatus.WAITING_APPROVAL:
            raise RuntimeError(f"task did not wait for approval: {result.status.value}")
        task_id = result.task_id
        rows = await store.list_approvals(task_id)
        if not rows:
            raise RuntimeError("approval request has no PostgreSQL approval row")
        await store.decide_approval(rows[-1].id, True, "recovery-matrix")
        return task_id
    finally:
        await store.aclose()


async def _resume_pair(dsn: str, base_url: str, task_id: str, op_id: str) -> list[dict[str, Any]]:
    gate = REPO / "docs" / "benchmarks" / "raw" / f"resume-gate-{uuid.uuid4().hex}.go"
    ready = [gate.with_suffix(f".{index}.ready") for index in (1, 2)]
    procs = [
        _spawn_worker(task_id, op_id, base_url, ready_file=ready[index - 1], start_gate=gate)
        for index in (1, 2)
    ]
    deadline = time.perf_counter() + 30
    while time.perf_counter() < deadline and not all(path.exists() for path in ready):  # noqa: ASYNC110
        await asyncio.sleep(0.02)
    if not all(path.exists() for path in ready):
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
        await asyncio.gather(
            *(asyncio.to_thread(proc.communicate, timeout=5) for proc in procs),
            return_exceptions=True,
        )
        for path in [gate, *ready]:
            path.unlink(missing_ok=True)
        raise RuntimeError("two recovery workers did not reach the release barrier")
    gate.touch()
    try:
        outputs = await asyncio.gather(
            *(asyncio.to_thread(proc.communicate, timeout=60) for proc in procs)
        )
    except Exception:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
        await asyncio.gather(
            *(asyncio.to_thread(proc.communicate, timeout=5) for proc in procs),
            return_exceptions=True,
        )
        for path in [gate, *ready]:
            path.unlink(missing_ok=True)
        raise
    for path in [gate, *ready]:
        path.unlink(missing_ok=True)
    rows = []
    for proc, (stdout, stderr) in zip(procs, outputs, strict=True):
        status = None
        if stdout.strip():
            with contextlib.suppress(json.JSONDecodeError):
                status = json.loads(stdout.strip().splitlines()[-1]).get("status")
        rows.append(
            {
                "pid": proc.pid,
                "return_code": proc.returncode,
                "status": status,
                "error": None
                if proc.returncode == 0
                else (stderr.strip()[-1000:] or f"exit {proc.returncode}"),
            }
        )
    return rows


async def _one_trial(dsn: str, base_url: str, window: str) -> dict[str, Any]:
    task_id = f"matrix-{window}-{uuid.uuid4().hex[:12]}"
    operation_id = f"op-{task_id}"
    ready = REPO / "docs" / "benchmarks" / "raw" / f"checkpoint-{uuid.uuid4().hex}.json"
    started = time.perf_counter()
    try:
        task_id = await _create_approved_task(dsn, base_url, task_id, operation_id)
        proc = _spawn_worker(
            task_id,
            operation_id,
            base_url,
            stop_at=CHECKPOINTS[window],
            ready_file=ready,
        )
        deadline = time.perf_counter() + 30
        # Polling the filesystem is the synchronization protocol with the child.
        while time.perf_counter() < deadline and not ready.exists() and proc.poll() is None:  # noqa: ASYNC110
            await asyncio.sleep(0.05)
        if not ready.exists():
            if proc.poll() is None:
                proc.kill()
            stdout, stderr = proc.communicate(timeout=2)
            raise RuntimeError(
                f"worker missed checkpoint; rc={proc.returncode}; {stderr[-1000:]} {stdout[-200:]}"
            )
        try:
            checkpoint = json.loads(ready.read_text(encoding="utf-8"))
        finally:
            proc.kill()
            proc.communicate(timeout=5)
        ready.unlink(missing_ok=True)

        receipt_client = ReceiptClient(base_url)
        receipt = receipt_client.lookup(operation_id)
        store = await Store.connect(dsn)
        try:
            effects = await store.list_effects(task_id)
            pending_effect = any(effect.applied_at is None for effect in effects)
            decision = None
            recovery_status_before_decision = None
            if pending_effect:
                settle_runtime = Runtime(
                    store,
                    MockProvider(
                        script=(("receipt_write", {"operation_id": operation_id, "amount": 1}),)
                    ),
                    _task_spec(task_id),
                    model="evidence-mock",
                )
                settled = await settle_runtime.resume(task_id)
                recovery_status_before_decision = settled.status.value
                view = await Reconciler(store).preview(task_id, operation_id=operation_id)
                if receipt is not None:
                    decision = "applied"
                    evidence = f"receipt:{receipt['receipt_id']}"
                else:
                    decision = "retry"
                    evidence = "receipt-ledger:operation-absent;crashed-worker-terminated"
                reconciled = await Reconciler(store).decide(
                    task_id,
                    operation_id,
                    expected_seq=view.seq,
                    decision=decision,
                    actor="recovery-matrix",
                    evidence=evidence,
                    prior_request_inactive=(receipt is None),
                    receipt=receipt,
                )
                reconciliation_seq = reconciled.seq
            else:
                reconciliation_seq = None
            pair = await _resume_pair(dsn, base_url, task_id, operation_id)
            final_task = await store.get_task(task_id)
            events = await store.list_events(task_id)
            effects = await store.list_effects(task_id)
        finally:
            await store.aclose()
        stats = receipt_client.stats()
        applied_count = sum(1 for op in stats["operations"] if op["operation_id"] == operation_id)
        business_requests = sum(
            1 for request in stats["request_log"] if request["operation_id"] == operation_id
        )
        expected_receipt = window != "intent"
        expected_decision = (
            None if window == "effect_saved" else "applied" if expected_receipt else "retry"
        )
        pair_successes = sum(
            1 for row in pair if row["return_code"] == 0 and row["status"] == "succeeded"
        )
        pair_other = [
            row for row in pair if not (row["return_code"] == 0 and row["status"] == "succeeded")
        ]
        pair_loser_explained = len(pair_other) == 1 and any(
            marker in (pair_other[0]["error"] or "") for marker in ("TaskConflict", "ResumeError")
        )
        decision_matches_receipt = (
            bool(receipt) == expected_receipt and decision == expected_decision
        )
        correctly_waited = (
            recovery_status_before_decision == "waiting_reconciliation"
            if window != "effect_saved"
            else recovery_status_before_decision is None
        )
        no_duplicate_or_pending = (
            business_requests == 1
            and applied_count == 1
            and len(effects) == 1
            and not any(effect.applied_at is None for effect in effects)
            and sum(1 for event in events if event.kind.value == "tool_result") == 1
        )
        concurrent_recovery_valid = pair_successes == 1 and pair_loser_explained
        # The controlled flow requests once for the write and once for the final answer.
        # Any third request after the injected crash would mean the saved decision was not reused.
        model_reuse_valid = sum(1 for event in events if event.kind.value == "llm_request") == 2
        ok = (
            final_task is not None
            and final_task.status is TaskStatus.SUCCEEDED
            and decision_matches_receipt
            and correctly_waited
            and no_duplicate_or_pending
            and concurrent_recovery_valid
            and model_reuse_valid
        )
        return {
            "window": window,
            "task_id": task_id,
            "operation_id": operation_id,
            "checkpoint": checkpoint,
            "receipt_found_at_crash": receipt is not None,
            "decision": decision,
            "recovery_status_before_decision": recovery_status_before_decision,
            "wait_behavior_valid": correctly_waited,
            "entered_reconciliation": recovery_status_before_decision == "waiting_reconciliation",
            "decision_matches_receipt": decision_matches_receipt,
            "reconciliation_seq": reconciliation_seq,
            "resume_pair": pair,
            "task_status": None if final_task is None else final_task.status.value,
            "event_count": len(events),
            "model_request_events": sum(1 for event in events if event.kind.value == "llm_request"),
            "tool_result_events": sum(1 for event in events if event.kind.value == "tool_result"),
            "effect_rows": len(effects),
            "pending_effects": sum(1 for effect in effects if effect.applied_at is None),
            "business_request_count": business_requests,
            "business_applied_count": applied_count,
            "no_duplicate_or_pending": no_duplicate_or_pending,
            "model_reuse_valid": model_reuse_valid,
            "concurrent_recovery_valid": concurrent_recovery_valid,
            "elapsed_s": round(time.perf_counter() - started, 3),
            "ok": ok,
            "error": None,
        }
    except Exception as exc:
        if ready.exists():
            ready.unlink(missing_ok=True)
        return {
            "window": window,
            "task_id": task_id,
            "operation_id": operation_id,
            "elapsed_s": round(time.perf_counter() - started, 3),
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
        }


async def _run(args: argparse.Namespace) -> int:
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        raise RuntimeError("DATABASE_URL is required; refusing to use an implicit database")
    if args.repeat < 1:
        raise ValueError("--repeat must be positive")
    base_url = args.receipt_url
    store = await Store.connect(dsn)
    try:
        await store.ping()
    finally:
        await store.aclose()

    cases = []
    for window in args.windows:
        for index in range(args.repeat):
            row = await _one_trial(dsn, base_url, window)
            row["index"] = index + 1
            cases.append(row)
            print(f"{window} {index + 1}/{args.repeat}: {'PASS' if row['ok'] else 'FAIL'}")

    summary = {
        window: {
            "n": sum(1 for row in cases if row["window"] == window),
            "completed": sum(1 for row in cases if row["window"] == window and row["ok"]),
            "entered_reconciliation": sum(
                1 for row in cases if row["window"] == window and row.get("entered_reconciliation")
            ),
            "errors": sum(1 for row in cases if row["window"] == window and row.get("error")),
        }
        for window in args.windows
    }
    git_head, git_status = await asyncio.gather(
        asyncio.to_thread(
            subprocess.run,
            ["git", "rev-parse", "HEAD"],
            cwd=REPO,
            capture_output=True,
            text=True,
        ),
        asyncio.to_thread(
            subprocess.run,
            ["git", "status", "--porcelain"],
            cwd=REPO,
            capture_output=True,
            text=True,
        ),
    )
    payload = {
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "git_head": git_head.stdout.strip(),
        "git_dirty": bool(git_status.stdout.strip()),
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "database": "DATABASE_URL (redacted)",
        "repeat_per_window": args.repeat,
        "receipt_service": base_url,
        "summary": summary,
        "cases": cases,
    }
    output = (
        args.out
        or REPO
        / "docs"
        / "benchmarks"
        / "raw"
        / f"recovery-matrix-{datetime.now(UTC):%Y%m%dT%H%M%SZ}.json"
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Evidence: {output}")
    return 0 if all(row["ok"] for row in cases) else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeat", type=int, default=10)
    parser.add_argument(
        "--windows", nargs="+", choices=tuple(CHECKPOINTS), default=list(CHECKPOINTS)
    )
    parser.add_argument(
        "--receipt-url", default=os.environ.get("RECEIPT_URL", "http://127.0.0.1:8765")
    )
    parser.add_argument("--out", type=Path)
    parser.add_argument("--worker", action="store_true")
    parser.add_argument("--task-id", default="")
    parser.add_argument("--operation-id", default="")
    parser.add_argument("--stop-at", choices=tuple(CHECKPOINTS.values()))
    parser.add_argument("--ready-file", type=Path)
    parser.add_argument("--start-gate", type=Path)
    args = parser.parse_args()
    if args.worker:
        return asyncio.run(_worker(args), loop_factory=asyncio.SelectorEventLoop)
    return asyncio.run(_run(args), loop_factory=asyncio.SelectorEventLoop)


if __name__ == "__main__":
    raise SystemExit(main())
