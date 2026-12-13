"""Start a real-provider task and kill it while the harmless sleep tool is in flight."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

import psycopg

ROOT = Path(__file__).resolve().parents[1]
TASK = ROOT / "evals" / "real_demo" / "interruption.yaml"
TASK_ID_FILE = Path(tempfile.gettempdir()) / "agent-harness-real-recovery-task-id.txt"


def main() -> int:
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        print("DATABASE_URL must point to an isolated PostgreSQL database", file=sys.stderr)
        return 2

    started_at = datetime.now(UTC)
    log_dir = Path(tempfile.gettempdir()) / "agent-harness-real-recovery"
    log_dir.mkdir(parents=True, exist_ok=True)
    stdout_path = log_dir / "run.stdout.log"
    stderr_path = log_dir / "run.stderr.log"
    command = [
        sys.executable,
        "-m",
        "harness.cli",
        "run",
        str(TASK),
        "--provider",
        "deepseek",
    ]
    with (
        stdout_path.open("w", encoding="utf-8") as stdout,
        stderr_path.open("w", encoding="utf-8") as stderr,
    ):
        child = subprocess.Popen(command, cwd=ROOT, stdout=stdout, stderr=stderr)
        print("[1/3] Started a real DeepSeek task; waiting for its persisted sleep call.")
        deadline = time.monotonic() + 90
        task_id: str | None = None
        try:
            with psycopg.connect(dsn, autocommit=True) as conn:
                while time.monotonic() < deadline:
                    if child.poll() is not None:
                        print(
                            "The task exited before the recovery point; inspect the isolated DB "
                            "and captured logs.",
                            file=sys.stderr,
                        )
                        return 1
                    row = conn.execute(
                        "select id from tasks where spec->>'id' = %s and created_at >= %s "
                        "order by created_at desc limit 1",
                        ("real-demo-interruption", started_at),
                    ).fetchone()
                    if row is not None:
                        task_id = str(row[0])
                        call = conn.execute(
                            "select 1 from events where task_id = %s and kind = 'tool_call' "
                            "and payload->>'tool' = 'sleep' limit 1",
                            (task_id,),
                        ).fetchone()
                        pending = conn.execute(
                            "select count(*) from effects where task_id = %s "
                            "and applied_at is null",
                            (task_id,),
                        ).fetchone()
                        if call is not None and pending is not None and int(pending[0]) == 1:
                            break
                    time.sleep(0.1)
                else:
                    raise TimeoutError("the real model did not persist the required sleep call")

                # The tool sleeps for ten seconds; leave a clear in-flight interval before killing.
                time.sleep(1.0)
                print(
                    f"[2/3] tool_call(sleep) and one pending intent are in PostgreSQL; "
                    f"force-stopping PID {child.pid}."
                )
                if sys.platform == "win32":
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(child.pid)],
                        capture_output=True,
                        check=False,
                    )
                else:
                    child.kill()
                child.wait(timeout=10)

                pending_after_kill = conn.execute(
                    "select count(*) from effects where task_id = %s and applied_at is null",
                    (task_id,),
                ).fetchone()
                if pending_after_kill is None or int(pending_after_kill[0]) != 1:
                    print("Expected one unresolved intent after the kill.", file=sys.stderr)
                    return 1

        except (OSError, psycopg.Error, TimeoutError, subprocess.TimeoutExpired) as exc:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=10)
            print(f"Recovery setup failed: {type(exc).__name__}", file=sys.stderr)
            return 1

    assert task_id is not None
    TASK_ID_FILE.write_text(task_id, encoding="ascii")
    print(f"[3/3] Process stopped. task_id={task_id}; applied_at is still NULL.")
    print("Next: run resume --dry-run, verify this is the harmless sleep tool, then resolve it.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
