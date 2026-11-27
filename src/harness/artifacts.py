"""artifacts.py — 内容寻址的纯函数部分。

负责：canonical json（键排序、无空格、UTF-8 原样）、sha256 内容 hash、幂等键构造。
不负责：落库（store.py 负责）。保持纯函数是为了让"同一份逻辑内容必得同一个键"
这件事能被单测逐字节证明。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from typing import Any, Final

CANONICAL_VERSION: Final[int] = 1


class ReplayDivergence(Exception):
    """replay 时同 idem_key 算出了不同内容：说明存在未固定的输入。

    M2 的恢复流程必须在第一处不命中就抛它，而不是重跑——重跑会把不确定性
    藏进"这次抽到了什么"，让恢复结果不可复现。
    """


def canonical_json(payload: Any) -> str:
    """规范化序列化。键必须排序，否则同一份 dict 换个插入顺序就换 hash。"""
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def content_hash(payload: Any) -> str:
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def llm_idem_key(
    model: str, params: Mapping[str, Any], messages: Sequence[Mapping[str, Any]]
) -> str:
    """LLM 调用的幂等键：模型名 + 采样参数 + 完整消息都必须进 key。

    漏掉 temperature 是最常见的事故：同一句话在 temperature=0.7 和 0 下产出不同，
    但 idem_key 相同，replay 就会拿到"不一样却同键"的 artifact。
    """
    return content_hash(
        {
            "v": CANONICAL_VERSION,
            "kind": "llm",
            "model": model,
            "params": dict(params),
            "messages": [dict(m) for m in messages],
        }
    )


def tool_call_id(tool_key: str) -> str:
    """OpenAI 协议里的 tool_call id。

    不从 provider 的响应里透传：那个 id 每次调用都不同，重放与恢复时无法复现。
    用幂等键派生，同一工具调用在"现场"与"重放"里得到同一个 id，
    assistant.tool_calls[].id 和 tool.tool_call_id 才能对上。
    """
    return "call_" + tool_key[:24]


def tool_idem_key(tool: str, args: Mapping[str, Any], image: str = "") -> str:
    """工具调用的幂等键：工具名 + 规范化参数 + 沙箱镜像。

    镜像进 key 是因为同一个 `pytest` 在 debian 与 alpine 下结果可能不同；
    换了镜像就该换键，而不是复用旧结果。
    """
    return content_hash(
        {
            "v": CANONICAL_VERSION,
            "kind": "tool",
            "tool": tool,
            "args": dict(args),
            "image": image,
        }
    )


def assert_replay_matches(idem_key: str, payload: Any, *, stored_hash: str | None) -> str:
    """返回本次内容 hash；若与已存的 artifact 不一致，抛 ReplayDivergence。"""
    current = content_hash(payload)
    if stored_hash is not None and stored_hash != current:
        raise ReplayDivergence(
            f"idem_key {idem_key} 期望 artifact {stored_hash}，实际算出 {current}"
        )
    return current
