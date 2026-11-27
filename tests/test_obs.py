"""test_obs.py — 脱敏与单行日志。

断言的是行为不是实现：日志必须是"一行合法 JSON"，密钥形态必须被抹掉。
"""

from __future__ import annotations

import json
import logging

import pytest

from harness.obs import _logger, configure, log, redact


@pytest.mark.parametrize(
    "raw",
    [
        "sk-abcdef123456",
        "Bearer sk-abcdef123456",
        '{"api_key": "abcdef123456"}',
        "api_key=abcdef123456",
        '{"secret": "hunter2"}',
        '{"authorization": "Bearer abcdef123456"}',
        "password=hunter2",
    ],
)
def test_密钥形态被抹掉(raw: str) -> None:
    out = redact(raw)
    assert "abcdef123456" not in out
    assert "hunter2" not in out
    assert "***" in out


def test_json日志里authorization整段被抹() -> None:
    line = json.dumps({"event": "call", "headers": {"authorization": "Bearer abcdef123456"}})
    out = redact(line)
    assert "Bearer" not in out
    assert "abcdef123456" not in out
    # 键还在：排查时要知道"这个字段存在但被抹了"
    assert "authorization" in out


def test_普通文本不被改动() -> None:
    text = "task_id=abc kind=phase_enter phase=plan"
    assert redact(text) == text


def test_log_输出单行json(capsys: pytest.CaptureFixture[str]) -> None:
    configure("INFO")
    log("event.test", task_id="t1", payload={"a": [1, 2]})
    captured = capsys.readouterr()
    lines = [line for line in captured.err.splitlines() if line.strip()]
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record["event"] == "event.test"
    assert record["task_id"] == "t1"
    assert record["payload"] == {"a": [1, 2]}


def test_log_不会因为不可序列化而抛(capsys: pytest.CaptureFixture[str]) -> None:
    configure("INFO")

    class Weird:
        def __repr__(self) -> str:
            return "<weird>"

    log("event.weird", obj=Weird())
    record = json.loads(capsys.readouterr().err.strip().splitlines()[-1])
    assert record["obj"] == "<weird>"


def test_log_在日志里也脱敏(capsys: pytest.CaptureFixture[str]) -> None:
    configure("INFO")
    log("event.leak", api_key="abcdef123456")
    assert "abcdef123456" not in capsys.readouterr().err


def test_configure_重复调用不叠加handler() -> None:
    configure("INFO")
    configure("DEBUG")
    assert len(_logger.handlers) == 1
    assert _logger.level == logging.DEBUG
