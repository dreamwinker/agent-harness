"""test_subagent.py — 摘要 schema、800 token 预算与重试环。

为什么用假 provider 而不是 MockProvider：这里要判的是"摘要不合规时会发生
什么"，必须精确控制第几次返回哪段文本；mock 的固定剧本做不到，也不该为了
测试去改 mock——它的剧本是 M1/M2 验收用的，改动会让已出的数字对不上。

全离线：不连数据库，不读环境变量。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from harness import subagent
from harness.llm.mock import estimate_tokens as mock_estimate_tokens
from harness.llm.provider import LlmRequest, LlmResponse
from harness.subagent import (
    MAX_SUMMARY_TOKENS,
    Evidence,
    InvalidSummary,
    SubagentSummary,
    ask_subagent_with_retry,
    estimate_tokens,
    pack_summary,
    validate_summary,
)

# 出现在 prompt 里的标记串。日志里一旦出现它，说明我们把 prompt 正文写进了日志。
PROMPT_CANARY = "PROMPT-CANARY：这段主任务原文绝不该出现在日志里"


def _valid_payload() -> dict[str, Any]:
    """一份最小但完整的合法摘要，测试按需在它上面改坏某处。"""
    return {
        "conclusion": "三步工具调用都拿到了预期输出，未触发任何副作用。",
        "evidence": [
            {"claim": "第一步 echo 返回 step-1", "source": "tool:echo:3", "quote": "step-1"},
            {"claim": "第二步 add 返回 5", "source": "tool:add:5", "quote": "5"},
        ],
        "pending": ["没有验证并发重复调用"],
    }


class _ScriptedProvider:
    """按剧本逐次作答，并留下每次请求，供断言重试 prompt 的内容。

    剧本用完后重复最后一条：这样"三次都烂"的用例不必写三遍同样的文本。
    """

    name = "scripted"

    def __init__(self, *texts: str) -> None:
        if not texts:
            raise ValueError("剧本不能为空")
        self._texts = list(texts)
        self.requests: list[LlmRequest] = []

    async def complete(self, request: LlmRequest) -> LlmResponse:
        self.requests.append(request)
        index = min(len(self.requests) - 1, len(self._texts) - 1)
        return LlmResponse(stop_reason="final", text=self._texts[index])


def test_合法摘要通过且字段不丢() -> None:
    payload = _valid_payload()
    summary = validate_summary(payload)
    assert summary.model_dump() == payload
    # 模型手里是字符串，测试/回放手里常是 dict；两个入口必须得到同一份结果
    assert validate_summary(json.dumps(payload, ensure_ascii=False)) == summary


def test_打包后能再次通过校验且内容不变() -> None:
    summary = validate_summary(_valid_payload())
    assert validate_summary(pack_summary(summary)) == summary


def test_缺_evidence_被拒且消息点名_evidence() -> None:
    missing = _valid_payload()
    missing.pop("evidence")
    with pytest.raises(InvalidSummary, match="evidence"):
        validate_summary(missing)
    # 空数组是另一种"没有证据"，消息也要能看懂
    with pytest.raises(InvalidSummary, match="evidence"):
        validate_summary({**_valid_payload(), "evidence": []})


def test_quote_200_字是上限_201_被拒() -> None:
    payload = _valid_payload()
    payload["evidence"][0]["quote"] = "中" * 200
    assert len(validate_summary(payload).evidence[0].quote or "") == 200

    payload["evidence"][1]["quote"] = "中" * 201
    with pytest.raises(InvalidSummary) as caught:
        validate_summary(payload)
    message = str(caught.value)
    assert "evidence[1].quote" in message
    assert "201" in message


def test_source_格式非法被拒且指出规则() -> None:
    payload = _valid_payload()
    payload["evidence"][0]["source"] = "just-a-string"
    with pytest.raises(InvalidSummary, match=r"evidence\[0\]\.source") as caught:
        validate_summary(payload)
    assert "tool:" in str(caught.value)


def test_非_JSON_被拒() -> None:
    with pytest.raises(InvalidSummary, match="不是合法 JSON"):
        validate_summary("结论：一切正常，没有发现问题。")


def test_多出来的字段被拒而不是被静默忽略() -> None:
    payload = _valid_payload()
    payload["confidence"] = 0.9
    with pytest.raises(InvalidSummary, match="confidence"):
        validate_summary(payload)


def test_50_条_evidence_打包不超预算且条数不变() -> None:
    evidence = [
        Evidence(
            claim=f"第{index}条：echo 返回 step-{index}",
            source=f"tool:echo:{index}",
            quote="q" * 200,
        )
        for index in range(50)
    ]
    summary = SubagentSummary(
        conclusion="总结：" + "每步都符合预期。" * 60,
        evidence=evidence,
        pending=["待验证并发", "待验证恢复", "待验证审批"],
    )
    packed = pack_summary(summary)
    assert estimate_tokens(packed) <= MAX_SUMMARY_TOKENS
    restored = json.loads(packed)
    assert len(restored["evidence"]) == 50
    # 证据的"坐标"必须原样保留，否则主 Agent 无法回查
    assert [item["source"] for item in restored["evidence"]] == [item.source for item in evidence]
    assert len(restored["conclusion"]) < len(summary.conclusion)


def test_装不下时抛超预算而不是丢掉_evidence() -> None:
    evidence = [Evidence(claim="长" * 300, source=f"tool:echo:{index}") for index in range(40)]
    summary = SubagentSummary(conclusion="结论", evidence=evidence)
    with pytest.raises(InvalidSummary, match="超预算"):
        pack_summary(summary)


def test_估算口径与_mock_一致() -> None:
    """两边都说"800 token"，口径不一致的话预算数字就不可复算。"""
    payload = {"claim": "中文与 ascii 混排" * 5, "source": "tool:echo:1"}
    assert estimate_tokens(str([payload])) == mock_estimate_tokens([payload])


async def test_第一次烂_JSON_第二次合法时重试一次并回传错误() -> None:
    provider = _ScriptedProvider("这不是 JSON", json.dumps(_valid_payload(), ensure_ascii=False))
    summary, attempts = await ask_subagent_with_retry(provider, PROMPT_CANARY)
    assert attempts == 2
    assert len(summary.evidence) == 2
    assert len(provider.requests) == 2
    assert provider.requests[0].messages[0]["content"] == PROMPT_CANARY
    retry_prompt = provider.requests[1].messages[0]["content"]
    # 错误原文必须进下一条 prompt，否则模型只会原样再犯一次
    assert "不是合法 JSON" in retry_prompt
    # 是在原文后追加，而不是把任务描述换掉
    assert PROMPT_CANARY in retry_prompt


async def test_三次都无效时抛错且带最后一次错误() -> None:
    provider = _ScriptedProvider(
        "不是 JSON",
        json.dumps({"conclusion": "只有结论，没有证据"}, ensure_ascii=False),
        json.dumps(
            {
                "conclusion": "证据格式不对",
                "evidence": [{"claim": "某断言", "source": "just-a-string"}],
            },
            ensure_ascii=False,
        ),
    )
    with pytest.raises(InvalidSummary, match="连续 3 次") as caught:
        await ask_subagent_with_retry(provider, "把仓库里 resume_ms 的算法查清楚")
    assert len(provider.requests) == 3
    # 报的是最后一次的错（source 格式），而不是第一次的 JSON 语法错
    assert "source" in str(caught.value)


async def test_attempts_参数决定最多问几次() -> None:
    provider = _ScriptedProvider("烂")
    with pytest.raises(InvalidSummary):
        await ask_subagent_with_retry(provider, "prompt", attempts=2)
    assert len(provider.requests) == 2


async def test_任何路径的日志都不含完整_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    """日志是长期留存的，prompt 是短期输入：只配记长度，不配记正文。"""
    records: list[dict[str, Any]] = []

    def fake_log(event: str, level: str = "info", **fields: Any) -> None:
        records.append({"event": event, "level": level, **fields})

    monkeypatch.setattr(subagent.obs, "log", fake_log)
    good = json.dumps(_valid_payload(), ensure_ascii=False)
    _, attempts = await ask_subagent_with_retry(_ScriptedProvider("不是 JSON", good), PROMPT_CANARY)
    assert attempts == 2
    with pytest.raises(InvalidSummary):
        await ask_subagent_with_retry(_ScriptedProvider("坏"), PROMPT_CANARY)

    assert records  # 没有日志的话这条断言等于没测
    dumped = json.dumps(records, ensure_ascii=False)
    assert PROMPT_CANARY not in dumped
    assert all("content" not in record for record in records)


def test_示例摘要文件本身通过校验且装得下() -> None:
    path = Path(__file__).resolve().parents[1] / "evals" / "subagents" / "example-summary.json"
    summary = validate_summary(path.read_text(encoding="utf-8"))
    assert summary.evidence
    assert estimate_tokens(pack_summary(summary)) <= MAX_SUMMARY_TOKENS
