"""ops_report.py — 一次体检，回答"现在有没有东西坏了"。

没有接 Prometheus：这个项目单机、单库、个人用，装一套监控栈的复杂度会超过被监控的系统。
所以监控做成"一条命令 + 一堆 SQL"，每个检查都对应一句人能读懂的话，坏了返回非 0。

用法：
    python scripts/ops_report.py                    # 用 DATABASE_URL
    python scripts/ops_report.py --stale-minutes 5   # 改"多久没动静算卡住"的阈值
退出码：0 = 没发现问题（可能有提示）；1 = 至少一项判为异常。
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

import psycopg


@dataclass(frozen=True, slots=True)
class Finding:
    level: str  # "ok" | "warn" | "error"
    check: str
    detail: str


def _short(value: object, width: int = 8) -> str:
    """uuid 行回来是 UUID 对象，切片要先转字符串。"""
    return str(value)[:width]


def _scalar(conn: psycopg.Connection, sql: str, params: Sequence[object] = ()) -> object:
    row = conn.execute(sql, params).fetchone()
    return None if row is None else row[0]


def collect(conn: psycopg.Connection, *, stale_minutes: int) -> list[Finding]:
    findings: list[Finding] = []

    total = _scalar(conn, "select count(*) from tasks")
    findings.append(Finding("ok", "任务总数", f"{total}"))

    rows = conn.execute(
        "select status::text, count(*) from tasks group by status order by status"
    ).fetchall()
    findings.append(
        Finding(
            "ok", "按状态", ", ".join(f"{status}={count}" for status, count in rows) or "（空库）"
        )
    )

    # 进程被杀之后任务会停在 running。判断"卡住"不能用 updated_at（它只在状态变化时更新），
    # 要看最后一条事件的年龄——事件是唯一真相，没新事件就是没进展。
    running_stale = conn.execute(
        """
        select t.id, t.created_at, coalesce(max(e.created_at), t.created_at) as last_event
        from tasks t left join events e on e.task_id = t.id
        where t.status = 'running'
        group by t.id, t.created_at
        having coalesce(max(e.created_at), t.created_at) < now() - make_interval(mins => %s)
        order by last_event
        """,
        (stale_minutes,),
    ).fetchall()
    if running_stale:
        detail = "; ".join(
            f"{_short(task_id)}… 最后活动 {last_event:%Y-%m-%d %H:%M}"
            for task_id, _, last_event in running_stale
        )
        findings.append(Finding("error", f"卡在 running 超过 {stale_minutes} 分钟", detail))
    else:
        findings.append(Finding("ok", "没有卡住的 running 任务", ""))

    pending_approvals = conn.execute(
        """
        select id, task_id, tool, expires_at from approvals
        where status = 'pending' order by expires_at
        """
    ).fetchall()
    if pending_approvals:
        overdue = [row for row in pending_approvals if row[3] < datetime.now(UTC)]
        detail = ", ".join(f"{_short(row[1])}…/{row[2]}" for row in pending_approvals)
        findings.append(
            Finding(
                "error" if overdue else "warn",
                "等待人工审批",
                f"{len(pending_approvals)} 个：{detail}"
                + (f"（其中 {len(overdue)} 个已过期）" if overdue else ""),
            )
        )
    else:
        findings.append(Finding("ok", "没有等待审批的任务", ""))

    pending_effects = conn.execute(
        "select task_id, idem_key from effects where applied_at is null order by intent_at"
    ).fetchall()
    if pending_effects:
        detail = ", ".join(
            f"{_short(task_id)}…/{_short(key, 12)}…" for task_id, key in pending_effects
        )
        findings.append(
            Finding(
                "warn",
                "副作用只有 intent 没有 applied",
                f"{len(pending_effects)} 个（默认不重跑，等人判断）：{detail}",
            )
        )
    else:
        findings.append(Finding("ok", "没有待定副作用", ""))

    diverged = conn.execute(
        """
        select task_id, created_at from events
        where kind = 'error' and payload ->> 'type' = 'ReplayDivergence'
        order by created_at desc limit 5
        """
    ).fetchall()
    if diverged:
        detail = ", ".join(
            f"{_short(task_id)}…@{created_at:%m-%d %H:%M}" for task_id, created_at in diverged
        )
        findings.append(
            Finding("error", "重放对不上（ReplayDivergence）", f"最近 {len(diverged)} 次：{detail}")
        )
    else:
        findings.append(Finding("ok", "没有重放分歧", ""))

    # seq 必须从 1 严格连续。缺口意味着并发写事件时锁没生效，或者有人绕过 append_event 直接插。
    gaps = conn.execute(
        """
        select task_id, count(*) as n, min(seq), max(seq) from events
        group by task_id
        having max(seq) <> count(*) or min(seq) <> 1
        order by task_id limit 5
        """
    ).fetchall()
    if gaps:
        detail = ", ".join(
            f"{_short(task_id)}… 共 {n} 条但 seq 到 {hi}" for task_id, n, _, hi in gaps
        )
        findings.append(Finding("error", "事件 seq 不连续", detail))
    else:
        findings.append(Finding("ok", "所有任务的 seq 都从 1 连续", ""))

    failed = conn.execute(
        """
        select task_id, payload ->> 'type', payload ->> 'message' from events
        where kind = 'error' order by created_at desc limit 5
        """
    ).fetchall()
    if failed:
        detail = "; ".join(
            f"{_short(task_id)}… {kind}: {(message or '')[:60]}"
            for task_id, kind, message in failed
        )
        findings.append(Finding("warn", "最近的 error 事件", detail))
    else:
        findings.append(Finding("ok", "没有 error 事件", ""))

    counts = conn.execute(
        "select (select count(*) from events), (select count(*) from artifacts), (select count(*) from snapshots)"
    ).fetchone()
    assert counts is not None
    findings.append(
        Finding("ok", "库体积", f"events={counts[0]} artifacts={counts[1]} snapshots={counts[2]}")
    )
    return findings


def render(findings: Sequence[Finding]) -> str:
    mark = {"ok": "OK  ", "warn": "WARN", "error": "ERR "}
    width = max(len(f.check) for f in findings)
    lines = [f"{mark[f.level]}  {f.check:<{width}}  {f.detail}".rstrip() for f in findings]
    bad = sum(1 for f in findings if f.level == "error")
    warns = sum(1 for f in findings if f.level == "warn")
    lines.append("")
    lines.append(f"结论：{bad} 项异常，{warns} 项提醒")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="agent-harness 体检")
    parser.add_argument("--dsn", default=os.environ.get("DATABASE_URL"))
    parser.add_argument("--stale-minutes", type=int, default=10)
    args = parser.parse_args(argv)
    if not args.dsn:
        print("需要 DATABASE_URL 或 --dsn", file=sys.stderr)
        return 2

    try:
        with psycopg.connect(args.dsn, autocommit=True, connect_timeout=5) as conn:
            findings = collect(conn, stale_minutes=args.stale_minutes)
    except psycopg.OperationalError as exc:
        print(f"连不上数据库：{exc}\n  先 docker compose up -d db，等 healthy", file=sys.stderr)
        return 3

    print(render(findings))
    return 1 if any(f.level == "error" for f in findings) else 0


if __name__ == "__main__":
    raise SystemExit(main())
