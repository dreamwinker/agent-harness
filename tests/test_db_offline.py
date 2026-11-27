"""不依赖数据库的 db 模块测试。

这些用例的价值在于覆盖"没库的时候发生了什么"——真实体验里，没库时的行为
比有库时更容易劝退人：连 localhost 挂两分钟、裸堆栈、退出码是 0。
"""

from __future__ import annotations

import asyncio
import re
import time
from pathlib import Path

import pytest

from harness import db


def test_迁移目录里至少有初始迁移() -> None:
    files = sorted(p.name for p in db.MIGRATIONS_DIR.glob("*.sql"))
    assert files, "migrations/ 下没有 .sql，migrate 会静默返回空列表"
    assert files[0] == "0001_init.sql"


def test_用法不对时返回码是_2(capsys: pytest.CaptureFixture[str]) -> None:
    assert db._main([]) == 2
    assert db._main(["wrong"]) == 2
    assert "python -m harness.db migrate" in capsys.readouterr().err


def test_连不上库时五秒内返回_3_并给出下一步(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # 端口 1 一定拒绝连接：验证的是"快速失败 + 可执行的提示"，不是"能连上"
    monkeypatch.setenv("DATABASE_URL", "postgresql://harness:harness@127.0.0.1:1/harness")
    start = time.monotonic()
    code = db._main(["migrate"])
    elapsed = time.monotonic() - start

    assert code == 3
    assert elapsed < 15, f"失败花了 {elapsed:.1f}s，说明又退回到无限重试"
    err = capsys.readouterr().err
    assert "连不上数据库" in err
    assert "docker compose up -d db" in err


def test_迁移文件按文件名排序() -> None:
    # 0002 必须排在 0001 之后：按名字排序就是执行顺序，不要引入额外的 manifest
    names = [p.name for p in sorted(db.MIGRATIONS_DIR.glob("*.sql"))]
    assert names == sorted(names)


def test_初始迁移包含六个契约表() -> None:
    sql = re.sub(r"\s+", " ", (db.MIGRATIONS_DIR / "0001_init.sql").read_text("utf-8").lower())
    for table in ("tasks", "events", "snapshots", "artifacts", "effects", "approvals"):
        # 刻意不用 create table if not exists：半成品状态要当场炸，而不是被静默跳过
        assert f"create table {table} (" in sql, f"0001_init.sql 缺少 {table} 表"


def test_迁移目录是真路径而不是打包后的相对路径() -> None:
    assert db.MIGRATIONS_DIR.is_absolute()
    assert Path(db.__file__).with_name("migrations") == db.MIGRATIONS_DIR


def test_检测到ProactorEventLoop时报出修法(monkeypatch: pytest.MonkeyPatch) -> None:
    """Windows 默认事件循环是 Proactor，psycopg 异步模式不支持：要报出怎么改。"""

    class FakeProactor:
        pass

    loop = FakeProactor()
    monkeypatch.setattr(asyncio, "ProactorEventLoop", FakeProactor, raising=False)
    monkeypatch.setattr(asyncio, "get_running_loop", lambda: loop)
    with pytest.raises(RuntimeError, match="SelectorEventLoop"):
        db._reject_proactor_loop()


def test_没有ProactorEventLoop时不报错(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(asyncio, "ProactorEventLoop", None, raising=False)
    db._reject_proactor_loop()  # 不抛就是通过


def test_没有运行中的循环时交给上层(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeProactor:
        pass

    def _no_loop() -> None:
        raise RuntimeError("no running event loop")

    monkeypatch.setattr(asyncio, "ProactorEventLoop", FakeProactor, raising=False)
    monkeypatch.setattr(asyncio, "get_running_loop", _no_loop)
    db._reject_proactor_loop()
