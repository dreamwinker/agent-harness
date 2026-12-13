"""tests/test_eval.py — 评估口径的测试。

指标算错比测不出更糟：一个错的成功率会被写进 README，然后被拿去面试。
所以这里逐条钉住"均值/标准差/分位数/成功率"的定义与边界。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from harness.cli import _eval_provenance, app
from harness.eval import (
    EvalReport,
    EvalRubric,
    RunMetrics,
    evaluate,
    load_rubrics,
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


def test_软件研发评测集有多类别和独立评分规则() -> None:
    directory = REPO / "evals" / "software_review"
    specs = load_specs(directory)
    rubrics = load_rubrics(directory)
    assert len(specs) >= 24
    assert set(spec.id for spec in specs) == set(rubrics)
    assert len({rubric.category for rubric in rubrics.values()}) >= 4


def test_评测证据包含任务集和评测代码指纹() -> None:
    evidence = _eval_provenance(REPO / "evals" / "software_review")
    assert evidence["task_count"] == 24
    assert len(evidence["task_set_sha256"]) == 64
    assert len(evidence["evaluator_sha256"]) == 64
    assert evidence["git_commit"]
    assert isinstance(evidence["git_dirty"], bool)


def test_内容评测集拒绝mock_provider() -> None:
    result = CliRunner().invoke(
        app,
        ["eval", "--set", str(REPO / "evals" / "software_review"), "--provider", "mock"],
    )
    assert result.exit_code == 2
    assert "不能使用 mock provider" in result.output


def test_rubric_要求每个概念组至少命中一个同义表达() -> None:
    rubric = EvalRubric(
        category="async",
        difficulty="basic",
        required_groups=(("asyncio.sleep", "异步休眠"), ("事件循环", "event loop")),
    )
    assert rubric.grade("应改用 asyncio.sleep，让事件循环保持可调度。") == []
    assert rubric.grade("使用 asyncio.sleep 替代 time.sleep。") == ["事件循环 / event loop"]


def test_rubric_可以要求真实工具调用() -> None:
    rubric = EvalRubric(
        category="repository_analysis",
        difficulty="intermediate",
        required_groups=(("幂等", "idempotent"),),
        required_tools=("read_file",),
    )
    assert rubric.grade("这个写入操作需要幂等键。", ["read_file"]) == []
    assert rubric.grade("这个写入操作需要幂等键。", []) == ["调用工具 read_file"]


def test_rubric_忽略Markdown强调和代码格式() -> None:
    rubric = EvalRubric(
        category="recovery",
        difficulty="basic",
        required_groups=(("默认不重跑",),),
    )
    assert rubric.grade("恢复时应**默认不重跑**。") == []


def test_load_rubrics_读取must_call字段(tmp_path: Path) -> None:
    (tmp_path / "read.yaml").write_text(
        "id: read\ngoal: inspect\ntools: [read_file]\n"
        "rubric:\n  category: repo\n  difficulty: basic\n"
        "  must_mention: [idempotent]\n  must_call: [read_file]\n",
        encoding="utf-8",
    )
    assert load_rubrics(tmp_path)["read"].required_tools == ("read_file",)


def test_任务集目录不存在时报错(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="不是目录"):
        load_specs(tmp_path / "nope")


def test_空目录报错(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match=r"没有 \.yaml"):
        load_specs(tmp_path)


def test_任务集拒绝重复_id(tmp_path: Path) -> None:
    task = "id: duplicate\ngoal: answer\ntools: []\n"
    (tmp_path / "a.yaml").write_text(task, encoding="utf-8")
    (tmp_path / "b.yaml").write_text(task, encoding="utf-8")
    with pytest.raises(ValueError, match="id 必须唯一"):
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
                "quality_passes": None,
                "category": None,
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


async def test_运行完成不等于内容正确() -> None:
    from test_runtime import FakeStore, spec

    store = FakeStore()
    rubric = EvalRubric(
        category="reasoning",
        difficulty="basic",
        required_groups=(("永远不会出现在 mock 回答里的短语",),),
    )
    report = await evaluate(
        store,
        MockProvider(),
        [spec(id="eval-quality")],
        model="mock-model",
        repeat=1,
        rubrics={"eval-quality": rubric},
    )
    assert report.success_rate == 1.0
    assert report.quality_rate == 0.0
    assert report.runs[0].quality_pass is False
    assert report.runs[0].quality_missing == ["永远不会出现在 mock 回答里的短语"]
    payload = report.to_dict()
    assert payload["quality_rate"] == 0.0
    assert payload["categories"]["reasoning"]["passed"] == 0
