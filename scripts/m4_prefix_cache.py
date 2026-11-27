"""m4_prefix_cache.py — Prefix Cache 开/关对比。

DeepSeek 的上下文缓存是"前缀完全相同才命中"。所以两组：

  on   原样跑：每次请求的 system prompt 与工具声明都相同，前缀可复用。
  off  在 system prompt 最前面插一个一次性随机串：前缀第一段就变了，
       缓存必然不命中。这是**故意把缓存废掉**，用来量它到底值多少。

这个脚本不改产品代码：on 走正常 Runtime，off 只在 provider 外面包一层"污染前缀"的
装饰器。测量工具就应该待在测量脚本里。
"""

from __future__ import annotations

import asyncio
import json
import os
import platform
import subprocess
import sys
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from harness.config import load_settings
from harness.eval import evaluate, load_specs, mean
from harness.llm import build_provider
from harness.llm.mock import MockProvider
from harness.llm.provider import LlmRequest, LlmResponse, Provider
from harness.runtime import TaskSpec
from harness.store import open_store

REPO = Path(__file__).resolve().parents[1]


def _git(*args: str) -> str:
    out = subprocess.run(["git", *args], cwd=REPO, capture_output=True, text=True, check=False)
    return out.stdout.strip()


class SaltingProvider(MockProvider):
    """给每一次请求换一个前缀 nonce，破坏前缀一致性。

    第一版实现把 salt 生成在"臂"这一层：整个 off 臂共用一个 nonce，于是臂内
    所有请求的前缀仍然完全相同，缓存命中率照样 63.7%——实验等于没做。改成
    每次 complete 换新的 nonce，才是真正的"关掉缓存"。

    继承 mock 只是为了满足 Provider 协议里的 name 属性；complete 走真实 provider。
    """

    def __init__(self, inner: Provider) -> None:
        super().__init__()
        self._inner = inner

    async def complete(self, request: LlmRequest) -> LlmResponse:
        messages = list(request.messages)
        if messages and messages[0].get("role") == "system":
            first = dict(messages[0])
            first["content"] = f"[nonce {uuid.uuid4().hex}] " + str(first.get("content", ""))
            messages[0] = first
        return await self._inner.complete(replace(request, messages=messages))


async def _arm(
    name: str, provider: Provider, specs: list[TaskSpec], *, repeat: int
) -> dict[str, Any]:
    store = await open_store(os.environ["DATABASE_URL"])
    try:
        report = await evaluate(store, provider, specs, model="deepseek-chat", repeat=repeat)
    finally:
        await store.aclose()
    tokens_in = sum(r.tokens_in for r in report.runs)
    cached = sum(r.cache_hit_tokens for r in report.runs)
    ttft = [v for r in report.runs for v in r.ttft_ms]
    return {
        "arm": name,
        "runs": len(report.runs),
        "success_rate": report.success_rate,
        "tokens_in": tokens_in,
        "cache_hit_tokens": cached,
        "cache_hit_rate": round(cached / tokens_in, 4) if tokens_in else 0.0,
        "ttft_mean_ms": round(mean([float(v) for v in ttft]), 1) if ttft else None,
        "wall_s": round(report.wall_s, 2),
        "per_run_cache_hits": [r.cache_hit_tokens for r in report.runs],
        "per_run_tokens_in": [r.tokens_in for r in report.runs],
    }


async def main() -> int:
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--set", type=Path, default=Path("evals/eval"))
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args()

    settings = load_settings()
    specs = load_specs(args.set)
    tools = sorted({t for spec in specs for t in spec.tools})
    real = build_provider("deepseek", settings=settings, tools=tools)

    on = await _arm("on", real, specs, repeat=args.repeat)
    salted = SaltingProvider(real)
    off = await _arm("off", salted, specs, repeat=args.repeat)

    sha = _git("rev-parse", "--short", "HEAD")
    payload = {
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "git": {
            "sha": sha,
            "commit_date": _git("log", "-1", "--format=%aI"),
            "dirty": bool(_git("status", "--porcelain")),
        },
        "env": {"python": sys.version.split()[0], "platform": platform.platform()},
        "model": settings.model,
        "task_set": str(args.set),
        "repeat": args.repeat,
        "arms": [on, off],
        "delta": {
            "cache_hit_tokens": on["cache_hit_tokens"] - off["cache_hit_tokens"],
            "tokens_in": on["tokens_in"] - off["tokens_in"],
            "ttft_mean_ms": (
                None
                if on["ttft_mean_ms"] is None or off["ttft_mean_ms"] is None
                else round(on["ttft_mean_ms"] - off["ttft_mean_ms"], 1)
            ),
        },
    }
    out = args.out or REPO / "docs" / "benchmarks" / "raw" / f"m4-prefix-cache-{sha}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    for arm in (on, off):
        print(
            f"{arm['arm']:<4} runs={arm['runs']} 命中率={arm['cache_hit_rate']:.2%} "
            f"命中token={arm['cache_hit_tokens']}/{arm['tokens_in']} "
            f"TTFT={arm['ttft_mean_ms']}ms"
        )
    print(f"写入: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main(), loop_factory=asyncio.SelectorEventLoop))
