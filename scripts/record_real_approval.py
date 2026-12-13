"""Run an approval-gated real-provider file write in the configured isolated workspace."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TASK = ROOT / "evals" / "real_demo" / "approval-write.yaml"
HARNESS = ROOT / ".venv" / "Scripts" / "harness.exe"
TASK_ID_FILE = Path(tempfile.gettempdir()) / "agent-harness-real-approval-task-id.txt"
EXPECTED_CONTENT = "written after human approval"


def _run(args: list[str]) -> int:
    result = subprocess.run(
        [str(HARNESS), *args],
        cwd=ROOT,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    return result.returncode


def _task_id() -> str:
    task_id = TASK_ID_FILE.read_text(encoding="ascii").strip()
    if not re.fullmatch(r"[0-9a-f-]{36}", task_id):
        raise ValueError("invalid saved task id")
    return task_id


def main(argv: list[str]) -> int:
    if len(argv) != 1 or argv[0] not in {"start", "pending", "approve", "inspect", "verify"}:
        print("usage: record_real_approval.py start|pending|approve|inspect|verify")
        return 2

    stage = argv[0]
    if stage == "start":
        result = subprocess.run(
            [str(HARNESS), "run", str(TASK), "--provider", "deepseek"],
            cwd=ROOT,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            check=False,
        )
        if result.stdout:
            print(result.stdout, end="")
        if result.stderr:
            print(result.stderr, end="", file=sys.stderr)
        if result.returncode != 0:
            return result.returncode
        match = re.search(r"(?m)^task_id:\s*([0-9a-f-]{36})\s*$", result.stdout)
        if match is None or "status:  waiting_approval" not in result.stdout:
            print("The real model did not stop at the expected approval gate.", file=sys.stderr)
            return 1
        TASK_ID_FILE.write_text(match.group(1), encoding="ascii")
        return 0

    if stage == "pending":
        return _run(["pending"])

    if stage == "approve":
        return _run(["approve", _task_id(), "--yes", "--by", "demo-reviewer"])

    if stage == "inspect":
        return _run(["inspect", _task_id()])

    workspace = os.environ.get("HARNESS_WORKSPACE")
    if not workspace:
        print("HARNESS_WORKSPACE must point to a disposable workspace", file=sys.stderr)
        return 2
    target = Path(workspace) / "approval-proof.txt"
    if not target.is_file():
        print("approval-proof.txt was not written", file=sys.stderr)
        return 1
    content = target.read_text(encoding="utf-8")
    if content != EXPECTED_CONTENT:
        print("The approved file content did not match the requested content", file=sys.stderr)
        return 1
    print(f"verified: {target} ({len(content.encode('utf-8'))} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
