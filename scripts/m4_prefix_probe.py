"""Prefix Cache 的最小探针：同一段前缀，第二次请求到底能命中多少 token。

两臂评估（`m4_prefix_cache.py`）给出的是"整体命中率"，这个脚本只回答一个问题：
在**完全相同的提示词**上，DeepSeek 的上下文缓存是否真的复用，以及把前缀换掉之后
是否真的归零。用于给 [m4-prefix-cache.md](../docs/benchmarks/m4-prefix-cache.md)
提供最小可复现证据。

跑法（需要 DEEPSEEK_API_KEY）：

    python scripts/m4_prefix_probe.py

输出写到 `docs/benchmarks/raw/m4-prefix-probe-<sha>-<utc>.json`。
"""

from __future__ import annotations

import asyncio
import json
import os
import platform
import subprocess
import sys
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from harness.llm.deepseek import DeepSeekProvider
from harness.llm.provider import LlmRequest

REPO = Path(__file__).resolve().parents[1]
RAW = REPO / "docs" / "benchmarks" / "raw"

# 一段足够长的前缀：约 650 token 的固定文本。内容无意义，只要稳定即可——
# 探针要测的是"同样的字节第二次来会不会命中"，不是这段文字好不好。
PADDING = "这是一段用于撑长上下文的填充文本，内容不重要，重要的是它在三次请求之间保持一致。" * 24


def _prompt(nonce: str, tail: str) -> dict[str, Any]:
    return {
        "model": "deepseek-chat",
        "messages": [
            {"role": "system", "content": f"{nonce}{PADDING}"},
            {"role": "user", "content": tail},
        ],
    }


async def _ask(provider: DeepSeekProvider, nonce: str, tail: str) -> dict[str, Any]:
    started = time.perf_counter()
    request = LlmRequest(
        model="deepseek-chat",
        params={"temperature": 0.0},
        messages=_prompt(nonce, tail)["messages"],
    )
    response = await provider.complete(request)
    return {
        "tail": tail,
        "nonce": nonce[:18],
        "tokens_in": response.tokens_in,
        "cache_hit_tokens": response.cache_hit_tokens,
        "ttft_ms": response.ttft_ms,
        "text": response.text[:40],
        "duration_s": round(time.perf_counter() - started, 3),
    }


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=REPO, capture_output=True, text=True, check=False
    ).stdout.strip()


async def main() -> int:
    key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if not key:
        print("缺少 DEEPSEEK_API_KEY（只从环境变量读）", file=sys.stderr)
        return 2

    fixed = "[probe-prefix] "
    rando = f"[{uuid.uuid4().hex}] "
    async with httpx.AsyncClient(timeout=120.0) as client:
        provider = DeepSeekProvider(api_key=key, tools=None, retries=0, client=client)
        calls = [
            ("same-1", await _ask(provider, fixed, "回答一个字：好")),
            ("same-2", await _ask(provider, fixed, "回答一个字：好")),
            ("rand-A", await _ask(provider, rando, "回答一个字：好")),
            ("rand-A2", await _ask(provider, rando, "回答一个字：好")),
            ("rand-B", await _ask(provider, f"[{uuid.uuid4().hex}] ", "回答一个字：好")),
        ]

    payload = {
        "generated_at": datetime.now(UTC).isoformat(),
        "git": {
            "sha": _git("rev-parse", "--short", "HEAD"),
            "commit_date": _git("log", "-1", "--format=%aI"),
            "dirty": bool(_git("status", "--porcelain", "--untracked-files=no")),
        },
        "env": {"python": platform.python_version(), "platform": platform.platform()},
        "note": "same-* 用同一段前缀；rand-A/rand-A2 共用另一段；rand-B 又换一段。",
        "calls": [{"label": label, **result} for label, result in calls],
    }
    RAW.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    out = RAW / f"m4-prefix-probe-{payload['git']['sha']}-{stamp}.json"
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(f"证据: {out}")
    for item in payload["calls"]:
        print(
            f"{item['label']:<8} nonce={item['nonce']:<20} "
            f"tokens_in={item['tokens_in']:<5} hit={item['cache_hit_tokens']:<5} ttft={item['ttft_ms']}ms"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
