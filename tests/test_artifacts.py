"""test_artifacts.py — 规范化与幂等键。

重点不是"能算出 hash"，而是"同一份逻辑内容必得同一个键"和"任何影响输出的输入
都必须进键"。后者漏一个，M2 的重放就会拿旧结果冒充一致。
"""

from __future__ import annotations

import pytest

from harness.artifacts import (
    ReplayDivergence,
    assert_replay_matches,
    canonical_json,
    content_hash,
    llm_idem_key,
    tool_idem_key,
)

MESSAGES = [
    {"role": "system", "content": "系统提示"},
    {"role": "user", "content": "把这件事做完"},
]


def test_键排序且无空格() -> None:
    assert canonical_json({"b": 1, "a": 2}) == '{"a":2,"b":1}'
    assert canonical_json({"nested": {"z": 1, "y": [3, 2]}}) == '{"nested":{"y":[3,2],"z":1}}'


def test_中文不转义() -> None:
    assert canonical_json({"msg": "中文"}) == '{"msg":"中文"}'
    assert "\\u" not in canonical_json({"msg": "中文"})


def test_插入顺序不影响内容hash() -> None:
    assert content_hash({"a": 1, "b": 2}) == content_hash({"b": 2, "a": 1})


def test_值变化则hash变化() -> None:
    assert content_hash({"a": 1}) != content_hash({"a": 2})


def test_nan_被拒绝() -> None:
    with pytest.raises(ValueError):
        content_hash({"x": float("nan")})


def test_llm_同内容同键() -> None:
    params = {"temperature": 0.0}
    assert llm_idem_key("m", params, MESSAGES) == llm_idem_key("m", dict(params), list(MESSAGES))


def test_llm_温度必须进键() -> None:
    """漏掉采样参数是重放事故的经典来源，这条是它的回归测试。"""
    a = llm_idem_key("m", {"temperature": 0.0}, MESSAGES)
    b = llm_idem_key("m", {"temperature": 0.7}, MESSAGES)
    assert a != b


def test_llm_模型与消息都进键() -> None:
    params = {"temperature": 0.0}
    base = llm_idem_key("m", params, MESSAGES)
    assert base != llm_idem_key("other", params, MESSAGES)
    assert base != llm_idem_key("m", params, MESSAGES[:1])


def test_tool_镜像进键() -> None:
    args = {"text": "hi"}
    assert tool_idem_key("echo", args) == tool_idem_key("echo", dict(args))
    assert tool_idem_key("echo", args) != tool_idem_key("echo", args, image="alpine:3.20")


def test_replay_一致时返回hash() -> None:
    payload = {"sum": 5}
    assert assert_replay_matches("k", payload, stored_hash=content_hash(payload)) == content_hash(
        payload
    )


def test_replay_不一致必须炸() -> None:
    with pytest.raises(ReplayDivergence):
        assert_replay_matches("k", {"sum": 5}, stored_hash=content_hash({"sum": 6}))


def test_replay_无存档时返回本次hash() -> None:
    assert assert_replay_matches("k", {"sum": 5}, stored_hash=None) == content_hash({"sum": 5})
