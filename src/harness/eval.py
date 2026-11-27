"""eval.py — 把"跑一遍"变成"跑一遍并报数"。

指标只有四个，因为只有这四个能被真实测出来、且最能说明问题：

  success_rate   同一批任务重复 N 轮，每轮的成功率取均值与样本标准差。
                 标准差放在这里不是为了好看：它回答"这次 80% 是必然还是运气"。
  tokens/次      单任务端到端 token（输入+输出）。成本口径。
  TTFT           首个 token 的延迟（毫秒）。流式 provider 才有；mock 没有这个数。
  P95 时长       端到端耗时的 95 分位。均值会被一两个慢样本带偏。

刻意不做的事：不重试失败样本、不挑任务、不剔除超时。剔除样本等于给自己
刷分，而这份报告的唯一用途就是让人相信（或不相信）这套框架。
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .llm.provider import Provider, ProviderError
from .runtime import RunResult, Runtime, TaskSpec
from .store import Store


@dataclass(frozen=True, slots=True)
class RunMetrics:
    """一次任务运行的原始测量值。字段全部来自事件，不来自估算。"""

    spec_id: str
    task_id: str
    repeat: int
    success: bool
    status: str
    duration_s: float
    tokens_in: int
    tokens_out: int
    steps: int
    tool_calls: int
    events: int
    ttft_ms: list[int] = field(default_factory=list)
    cache_hit_tokens: int = 0
    error: str | None = None


@dataclass(frozen=True, slots=True)
class TaskSummary:
    spec_id: str
    runs: int
    successes: int
    tokens_mean: float
    ttft_mean_ms: float | None
    duration_p95_s: float

    @property
    def success_rate(self) -> float:
        return self.successes / self.runs if self.runs else 0.0


@dataclass(frozen=True, slots=True)
class EvalReport:
    runs: list[RunMetrics]
    tasks: list[TaskSummary]
    success_rate: float
    success_rate_stddev: float
    per_repeat_rates: list[float]
    tokens_total: int
    ttft_mean_ms: float | None
    duration_p95_s: float
    wall_s: float
    repeat: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "repeat": self.repeat,
            "success_rate": round(self.success_rate, 4),
            "success_rate_stddev": round(self.success_rate_stddev, 4),
            "per_repeat_rates": [round(r, 4) for r in self.per_repeat_rates],
            "tokens_total": self.tokens_total,
            "ttft_mean_ms": self.ttft_mean_ms,
            "duration_p95_s": round(self.duration_p95_s, 3),
            "wall_s": round(self.wall_s, 3),
            "tasks": [
                {
                    "spec_id": t.spec_id,
                    "runs": t.runs,
                    "successes": t.successes,
                    "success_rate": round(t.success_rate, 4),
                    "tokens_mean": round(t.tokens_mean, 1),
                    "ttft_mean_ms": t.ttft_mean_ms,
                    "duration_p95_s": round(t.duration_p95_s, 3),
                }
                for t in self.tasks
            ],
            "runs": [
                {
                    "spec_id": r.spec_id,
                    "task_id": r.task_id,
                    "repeat": r.repeat,
                    "success": r.success,
                    "status": r.status,
                    "duration_s": round(r.duration_s, 3),
                    "tokens_in": r.tokens_in,
                    "tokens_out": r.tokens_out,
                    "tokens": r.tokens_in + r.tokens_out,
                    "steps": r.steps,
                    "tool_calls": r.tool_calls,
                    "events": r.events,
                    "ttft_ms": r.ttft_ms,
                    "cache_hit_tokens": r.cache_hit_tokens,
                    "error": r.error,
                }
                for r in self.runs
            ],
        }


def mean(values: list[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def stdev(values: list[float]) -> float:
    """样本标准差（ddof=1）。n<2 时没有可估计的波动，返回 0。"""
    if len(values) < 2:
        return 0.0
    mu = mean(values)
    return math.sqrt(sum((v - mu) ** 2 for v in values) / (len(values) - 1))


def percentile(values: list[float], p: float) -> float:
    """线性插值分位数。空输入返回 0，避免调用方到处判空。"""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * p
    low = math.floor(position)
    high = math.ceil(position)
    if low == high:
        return ordered[low]
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def load_specs(directory: Path) -> list[TaskSpec]:
    """按文件名排序读任务集。排序是为了让两次运行的输出可以逐行对照。"""
    if not directory.is_dir():
        raise ValueError(f"不是目录: {directory}")
    files = sorted(directory.glob("*.yaml"))
    if not files:
        raise ValueError(f"目录里没有 .yaml 任务: {directory}")
    return [TaskSpec.from_yaml(path) for path in files]


async def _run_once(
    store: Store, provider: Provider, spec: TaskSpec, *, model: str, repeat: int
) -> RunMetrics:
    started = time.perf_counter()
    error: str | None = None
    result: RunResult | None = None
    runtime = Runtime(store, provider, spec, model=model)
    try:
        result = await runtime.run()
    except ProviderError as exc:
        # provider 失败在 Runtime 里已经落成 error 事件，但 build/初始化阶段的失败
        # 走不到那里；两种情况都记成"这一轮失败"，不重试、不隐藏。
        error = f"{type(exc).__name__}: {exc}"
    duration_s = time.perf_counter() - started

    if result is None:
        return RunMetrics(
            spec_id=spec.id,
            task_id="",
            repeat=repeat,
            success=False,
            status="error",
            duration_s=duration_s,
            tokens_in=0,
            tokens_out=0,
            steps=0,
            tool_calls=0,
            events=0,
            error=error,
        )

    events = await store.list_events(result.task_id)
    ttft: list[int] = []
    cache_hits = 0
    tokens_in = 0
    tokens_out = 0
    for event in events:
        if event.kind != "llm_response":
            continue
        payload = event.payload
        tokens_in += int(payload.get("tokens_in") or 0)
        tokens_out += int(payload.get("tokens_out") or 0)
        if isinstance(payload.get("ttft_ms"), int):
            ttft.append(int(payload["ttft_ms"]))
        cache_hits += int(payload.get("cache_hit_tokens") or 0)
    return RunMetrics(
        spec_id=spec.id,
        task_id=result.task_id,
        repeat=repeat,
        success=result.status.value == "succeeded",
        status=result.status.value,
        duration_s=duration_s,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        steps=result.step_no,
        tool_calls=result.tool_calls,
        events=result.events,
        ttft_ms=ttft,
        cache_hit_tokens=cache_hits,
        error=error,
    )


async def evaluate(
    store: Store,
    provider: Provider,
    specs: list[TaskSpec],
    *,
    model: str,
    repeat: int = 3,
) -> EvalReport:
    """跑 repeat 轮 × 每个任务一次，返回可直接写进文档的数字。"""
    if repeat < 1:
        raise ValueError("repeat 至少为 1")
    started = time.perf_counter()
    runs: list[RunMetrics] = []
    for index in range(repeat):
        for spec in specs:
            runs.append(await _run_once(store, provider, spec, model=model, repeat=index))

    per_repeat_rates = []
    for index in range(repeat):
        batch = [r for r in runs if r.repeat == index]
        per_repeat_rates.append(sum(1 for r in batch if r.success) / len(batch) if batch else 0.0)

    tasks: list[TaskSummary] = []
    for spec in specs:
        batch = [r for r in runs if r.spec_id == spec.id]
        flat_ttft = [value for r in batch for value in r.ttft_ms]
        tasks.append(
            TaskSummary(
                spec_id=spec.id,
                runs=len(batch),
                successes=sum(1 for r in batch if r.success),
                tokens_mean=mean([float(r.tokens_in + r.tokens_out) for r in batch]),
                ttft_mean_ms=mean([float(v) for v in flat_ttft]) if flat_ttft else None,
                duration_p95_s=percentile([r.duration_s for r in batch], 0.95),
            )
        )

    all_ttft = [value for r in runs for value in r.ttft_ms]
    return EvalReport(
        runs=runs,
        tasks=tasks,
        success_rate=mean(per_repeat_rates),
        success_rate_stddev=stdev(per_repeat_rates),
        per_repeat_rates=per_repeat_rates,
        tokens_total=sum(r.tokens_in + r.tokens_out for r in runs),
        ttft_mean_ms=mean([float(v) for v in all_ttft]) if all_ttft else None,
        duration_p95_s=percentile([r.duration_s for r in runs], 0.95),
        wall_s=time.perf_counter() - started,
        repeat=repeat,
    )


def render_table(report: EvalReport) -> str:
    """给人看的表。列宽按内容算，避免长任务名把表撑歪。"""
    header = ("任务", "成功", "次数", "tokens/次", "TTFT(ms)", "P95(s)")
    rows = [header]
    for task in report.tasks:
        ttft = "—" if task.ttft_mean_ms is None else f"{task.ttft_mean_ms:.0f}"
        rows.append(
            (
                task.spec_id,
                f"{task.successes}/{task.runs}",
                str(task.runs),
                f"{task.tokens_mean:.0f}",
                ttft,
                f"{task.duration_p95_s:.2f}",
            )
        )
    widths = [max(len(row[i]) for row in rows) for i in range(len(header))]
    lines = []
    for index, row in enumerate(rows):
        lines.append("  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)))
        if index == 0:
            lines.append("  ".join("-" * widths[i] for i in range(len(header))))
    return "\n".join(lines)


def verdict(report: EvalReport) -> str:
    """一句话结论。把标准差也写出来：只报均值会掩盖不稳定性。"""
    pct = report.success_rate * 100
    sd = report.success_rate_stddev * 100
    return f"成功率 {pct:.1f}% ± {sd:.1f}%（{report.repeat} 轮；样本标准差）"


__all__ = [
    "EvalReport",
    "RunMetrics",
    "TaskSummary",
    "evaluate",
    "load_specs",
    "mean",
    "percentile",
    "render_table",
    "stdev",
    "verdict",
]
