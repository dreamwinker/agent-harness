"""tests/test_eval.py — 评估口径的测试。

指标算错比测不出更糟：一个错的成功率会被写进 README，然后被拿去面试。
所以这里逐条钉住"均值/标准差/分位数/成功率"的定义与边界。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from harness.eval import (
    EvalReport,
    RunMetrics,
    evaluate,
    load_specs,
    mean,
    percentile,
    render_table,
    stdev,
    verdict,
)
from harness.llm.mock import MockProvider
from harness.runtime import TaskSpec

REPO = Path(__file__).resolve().parents[1]


def test_均值与样本标准差() -> None:
    assert mean([1.0, 2.0, 3.0]) == 2.0
    assert mean([]) == 0.0
    # 样本标准差（ddof=1）：[1,2,3] 的方差是 1，标准差也是 1
    assert stdev([1.0, 2.0, 3.0]) == pytest.approx(1.0)
    # 单个样本没有可估计的波动
    assert stdev([5.0]) == 0.0
    assert stdev([]) == 0.0


def test_分位数按线性插值() -> None:
    assert percentile([], 0.95) == 0.0
    assert percentile([3.0], 0.95) == 3.0
    assert percentile([1.0, 2.0, 3.0, 4.0], 0.5) == pytest.approx(2.5)
    assert percentile([1.0, 2.0, 3.0, 4.0], 0.95) == pytest.approx(3.85)
    assert percentile([4.0, 1.0, 3.0, 2.0], 0.0) == 1.0  # 输入顺序不影响


def test_任务集读取按文件名排序() -> None:
    specs = load_specs(REPO / "evals" / "eval")
    assert len(specs) >= 8
    assert [s.id for s in specs] == sorted(s.id for s in specs)


def test_任务集目录不存在时报错(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="不是目录"):
        load_specs(tmp_path / "nope")


def test_空目录报错(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match=r"没有 \.yaml"):
        load_specs(tmp_path)


def test_表格与结论包含关键数字() -> None:
    runs = [
        RunMetrics(
            spec_id="t1",
            task_id="id1",
            repeat=0,
            success=True,
            status="succeeded",
            duration_s=1.5,
            tokens_in=100,
            tokens_out=20,
            steps=4,
            tool_calls=3,
            events=35,
        )
    ]
    tasks = [
        type(
            "S",
            (),
            {
                "spec_id": "t1",
                "runs": 1,
                "successes": 1,
                "tokens_mean": 120.0,
                "ttft_mean_ms": 300.0,
                "duration_p95_s": 1.5,
                "success_rate": 1.0,
            },
        )()
    ]
    report = EvalReport(
        runs=runs,
        tasks=tasks,  # type: ignore[arg-type]
        success_rate=1.0,
        success_rate_stddev=0.0,
        per_repeat_rates=[1.0],
        tokens_total=120,
        ttft_mean_ms=300.0,
        duration_p95_s=1.5,
        wall_s=2.0,
        repeat=1,
    )
    table = render_table(report)
    assert "t1" in table
    assert "120" in table
    assert "300" in table
    assert "100.0%" in verdict(report)


async def test_evaluate_用确定性provider跑两轮() -> None:
    from test_runtime import FakeStore, spec

    store = FakeStore()
    specs = [spec(id="eval-x")]
    report = await evaluate(store, MockProvider(), specs, model="mock-model", repeat=2)
    assert len(report.runs) == 2
    assert report.success_rate == 1.0
    assert report.per_repeat_rates == [1.0, 1.0]
    assert report.success_rate_stddev == 0.0
    assert report.tokens_total > 0
    assert all(run.events >= 5 for run in report.runs)
    # mock 没有 TTFT：不能把 None 当成 0 混进平均
    assert report.ttft_mean_ms is None
    assert report.tasks[0].tokens_mean > 0


async def test_evaluate_失败样本计入分母() -> None:
    from test_runtime import FakeStore

    store = FakeStore()
    impossible = TaskSpec(id="eval-bad", goal="预算只够一次请求", budget_tokens=1, max_steps=3)
    report = await evaluate(store, MockProvider(), [impossible], model="mock-model", repeat=2)
    assert len(report.runs) == 2
    assert report.success_rate == 0.0
    assert all(run.status == "failed" for run in report.runs)
    assert all(run.error is None for run in report.runs)  # 不是异常，是"跑完了但没成功"
