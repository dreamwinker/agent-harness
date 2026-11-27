"""test_cli.py — approve/pending 与 run 的审批入口。

CLI 是人工介入的唯一入口，所以这里测的是"人能不能看懂、能不能退回"，
而不是再测一遍 runtime 的审批状态机。
"""

from __future__ import annotations

from pathlib import Path

import psycopg
import pytest
from typer.testing import CliRunner, Result

from harness.cli import app

pytestmark = pytest.mark.db

TASK_FILE = Path(__file__).resolve().parents[1] / "evals/tasks/task-003-approval.yaml"


def _output(result: Result) -> str:
    # click 8.2 之后 stderr 单独保存；旧版混在 output 里。两边都看，断言才不挑版本。
    return result.output + getattr(result, "stderr", "")


def _task_id(result: Result) -> str:
    for line in _output(result).splitlines():
        if line.startswith("task_id:"):
            return line.split(":", 1)[1].strip()
    raise AssertionError(f"输出里没有 task_id：{_output(result)}")


def _run_to_waiting(runner: CliRunner, task_file: Path = TASK_FILE) -> str:
    result = runner.invoke(app, ["run", str(task_file), "--mock-plan", "approval"])
    assert result.exit_code == 1, _output(result)
    assert "waiting_approval" in _output(result)
    return _task_id(result)


def test_帮助里能看到审批命令() -> None:
    result = CliRunner().invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "approve" in result.output
    assert "pending" in result.output


def test_批准后自动恢复跑完(
    store: object, test_dsn: str, monkeypatch: pytest.MonkeyPatch, write_file_tool: object
) -> None:
    del store, write_file_tool
    monkeypatch.setenv("DATABASE_URL", test_dsn)
    runner = CliRunner()
    task_id = _run_to_waiting(runner)

    listed = runner.invoke(app, ["pending"])
    assert listed.exit_code == 0, _output(listed)
    text = _output(listed)
    assert task_id in text
    assert "write_file" in text
    assert "medium" in text
    assert "expires_at:" in text

    approved = runner.invoke(app, ["approve", task_id, "--yes", "--by", "测试员"])
    assert approved.exit_code == 0, _output(approved)
    approved_text = _output(approved)
    assert "已批准" in approved_text
    assert "测试员" in approved_text
    assert "succeeded" in approved_text
    # 默认自动 resume，恢复那一行要真的出现，证明不是只改了库里的状态。
    assert "重放" in approved_text

    again = runner.invoke(app, ["approve", task_id, "--yes"])
    assert again.exit_code == 1
    assert "无法审批" in _output(again)
    assert "Traceback" not in _output(again)


def test_拒绝后收尾为failed(
    store: object, test_dsn: str, monkeypatch: pytest.MonkeyPatch, write_file_tool: object
) -> None:
    del store, write_file_tool
    monkeypatch.setenv("DATABASE_URL", test_dsn)
    runner = CliRunner()
    task_id = _run_to_waiting(runner)

    rejected = runner.invoke(app, ["approve", task_id, "--no", "--by", "测试员"])
    assert rejected.exit_code == 0, _output(rejected)
    text = _output(rejected)
    assert "已拒绝" in text
    assert "failed" in text
    assert "已按拒绝收尾" in text
    assert "Traceback" not in text


def test_no_resume只记录决定(
    store: object, test_dsn: str, monkeypatch: pytest.MonkeyPatch, write_file_tool: object
) -> None:
    del store, write_file_tool
    monkeypatch.setenv("DATABASE_URL", test_dsn)
    runner = CliRunner()
    task_id = _run_to_waiting(runner)

    recorded = runner.invoke(app, ["approve", task_id, "--yes", "--no-resume"])
    assert recorded.exit_code == 0, _output(recorded)
    assert "决定已记录" in _output(recorded)

    resumed = runner.invoke(app, ["resume", task_id])
    assert resumed.exit_code == 0, _output(resumed)
    assert "succeeded" in _output(resumed)


def test_过期审批不能执行(
    store: object, test_dsn: str, monkeypatch: pytest.MonkeyPatch, write_file_tool: object
) -> None:
    del store, write_file_tool
    monkeypatch.setenv("DATABASE_URL", test_dsn)
    runner = CliRunner()
    task_id = _run_to_waiting(runner)

    # 直接把 expires_at 拨到过去：等 24 小时不是测试该干的事。
    with psycopg.connect(test_dsn, autocommit=True) as conn:
        conn.execute(
            "update approvals set expires_at = now() - interval '1 minute' "
            "where task_id = %s and status = 'pending'",
            (task_id,),
        )

    listed = runner.invoke(app, ["pending"])
    assert listed.exit_code == 0
    assert "（已过期）" in _output(listed)

    approved = runner.invoke(app, ["approve", task_id, "--yes"])
    assert approved.exit_code == 1
    assert "审批已过期" in _output(approved)
    assert "Traceback" not in _output(approved)


def test_无任务或无pending时给人话(
    store: object, test_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    del store
    monkeypatch.setenv("DATABASE_URL", test_dsn)
    runner = CliRunner()

    missing = runner.invoke(app, ["approve", "00000000-0000-0000-0000-000000000000", "--yes"])
    assert missing.exit_code == 1
    assert "无法审批" in _output(missing)
    assert "没有这个任务" in _output(missing)
    assert "Traceback" not in _output(missing)

    invalid = runner.invoke(app, ["approve", "not-a-uuid", "--yes"])
    assert invalid.exit_code == 1
    assert "不是合法 UUID" in _output(invalid)
    assert "Traceback" not in _output(invalid)

    both = runner.invoke(app, ["approve", "no-such-task", "--yes", "--no"])
    assert both.exit_code == 2
    assert "--yes" in _output(both)
