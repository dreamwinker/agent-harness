"""langgraph_baseline.py — M4 的对照组：同一批任务用 LangGraph 跑一遍。

刻意"粗糙"的地方（也是结论的一部分）：
  - 没有审批：工具直接执行，不问人；
  - 没有持久化：进程死了就是死了，没有事件日志可重放；
  - 没有沙箱：工具在本进程里跑；
  - 状态只在内存里，图跑完就没了。

模型与工具与 harness 完全一致（同一个 DeepSeekProvider、同一张 tools.registry），
这样两边的差别只在"编排/恢复/审计"这层，而不是模型或提示词。
"""

from __future__ import annotations

import asyncio
import json
import platform
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypedDict

from harness.config import load_settings
from harness.eval import load_specs, mean
from harness.llm import build_provider
from harness.llm.provider import LlmRequest, LlmResponse, Provider
from harness.runtime import TaskSpec
from harness.tools.builtin import register_builtin_tools
from harness.tools.registry import get

REPO = Path(__file__).resolve().parents[1]
SYSTEM_PROMPT = (
    "你是一个受控研发 Agent。你可以调用工具完成任务；每步只调用一个工具，"
    "拿到结果后判断是否完成。完成时用一段简短中文给出结论。"
)


def _git(*args: str) -> str:
    out = subprocess.run(["git", *args], cwd=REPO, capture_output=True, text=True, check=False)
    return out.stdout.strip()


class BaselineState(TypedDict, total=False):
    """LangGraph 的状态。放在模块级是因为它要能解析类型注解。"""

    provider: Any
    model: str
    messages: list[dict[str, Any]]
    steps: int
    tool_calls: int
    tokens_in: int
    tokens_out: int
    ttft: list[int]
    done: bool
    answer: str
    pending: tuple[str, str, dict[str, Any]] | None
    max_steps: int
    counter: int


async def _call_model(state: BaselineState) -> dict[str, Any]:
    """节点必须返回增量，而不是就地改 state。

    第一版就地 mutate 了 state，结果 tools 节点拿到的是 None——LangGraph 每一步
    都基于通道值重建状态，就地修改不会传递。这也算对照组的一个"框架差异"：
    harness 的 runtime 是显式状态机，没有这种隐式约定。
    """
    response: LlmResponse = await state["provider"].complete(
        LlmRequest(
            model=state["model"],
            params={"temperature": 0.0},
            messages=state["messages"],
        )
    )
    tokens_in = state["tokens_in"] + response.tokens_in
    tokens_out = state["tokens_out"] + response.tokens_out
    ttft = list(state["ttft"])
    if response.ttft_ms is not None:
        ttft.append(response.ttft_ms)
    messages = list(state["messages"])
    if response.stop_reason == "tool_call" and state["steps"] < state["max_steps"]:
        counter = state["counter"] + 1
        call_id = f"call_lg_{counter}"
        messages.append(
            {
                "role": "assistant",
                "content": response.text or "",
                "tool_calls": [
                    {
                        "id": call_id,
                        "type": "function",
                        "function": {
                            "name": response.tool_name,
                            "arguments": json.dumps(response.tool_args, ensure_ascii=False),
                        },
                    }
                ],
            }
        )
        return {
            "messages": messages,
            "tokens_in": tokens_in,
            "tokens_out": tokens_out,
            "ttft": ttft,
            "pending": (call_id, response.tool_name or "", response.tool_args),
            "steps": state["steps"] + 1,
            "tool_calls": state["tool_calls"] + 1,
            "counter": counter,
        }
    return {
        "messages": messages,
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "ttft": ttft,
        "done": True,
        "answer": response.text,
    }


def _should_continue(state: BaselineState) -> str:
    # 用字符串做分支名，避免在模块导入时就依赖 langgraph（它只是可选的对照组依赖）
    return "end" if state.get("done") else "tools"


async def _call_tools(state: BaselineState) -> dict[str, Any]:
    pending = state.get("pending")
    if not pending:
        return {"done": True, "answer": ""}
    call_id, name, args = pending
    tool = get(name)
    try:
        result = tool.handler(args)
    except Exception as exc:  # 对照组没有"故障变成事件"这回事，直接吞掉
        result = {"error": f"{type(exc).__name__}: {exc}"}
    messages = list(state["messages"])
    messages.append(
        {
            "role": "tool",
            "tool_call_id": call_id,
            "content": json.dumps(result, ensure_ascii=False),
        }
    )
    return {"messages": messages, "pending": None}


def _build_graph() -> Any:
    from langgraph.graph import END, START, StateGraph

    builder = StateGraph(BaselineState)
    builder.add_node("agent", _call_model)
    builder.add_node("tools", _call_tools)
    builder.add_edge(START, "agent")
    builder.add_conditional_edges("agent", _should_continue, {"tools": "tools", "end": END})
    builder.add_edge("tools", "agent")
    return builder.compile()


async def _run_one(provider: Provider, spec: TaskSpec, *, max_steps: int = 10) -> dict[str, Any]:
    graph = _build_graph()
    started = time.perf_counter()
    final: BaselineState = await graph.ainvoke(
        BaselineState(
            provider=provider,
            model="deepseek-chat",
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": spec.goal},
            ],
            steps=0,
            tool_calls=0,
            tokens_in=0,
            tokens_out=0,
            ttft=[],
            done=False,
            answer="",
            pending=None,
            max_steps=max_steps,
            counter=0,
        )
    )
    duration = time.perf_counter() - started
    return {
        "spec_id": spec.id,
        "success": bool(final.get("answer")),
        "duration_s": round(duration, 3),
        "steps": final["steps"],
        "tool_calls": final["tool_calls"],
        "tokens_in": final["tokens_in"],
        "tokens_out": final["tokens_out"],
        "ttft_ms": final["ttft"],
        "answer_chars": len(final.get("answer") or ""),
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
    register_builtin_tools()
    provider = build_provider("deepseek", settings=settings, tools=tools)

    started = time.perf_counter()
    runs: list[dict[str, Any]] = []
    for index in range(args.repeat):
        for spec in specs:
            run = await _run_one(provider, spec)
            run["repeat"] = index
            runs.append(run)
    wall = time.perf_counter() - started

    ttft = [v for run in runs for v in run["ttft_ms"]]
    payload = {
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "git": {
            "sha": _git("rev-parse", "--short", "HEAD"),
            "commit_date": _git("log", "-1", "--format=%aI"),
            "dirty": bool(_git("status", "--porcelain")),
        },
        "env": {"python": sys.version.split()[0], "platform": platform.platform()},
        "framework": "langgraph",
        "task_set": str(args.set),
        "repeat": args.repeat,
        "success_rate": sum(1 for run in runs if run["success"]) / len(runs),
        "tokens_total": sum(run["tokens_in"] + run["tokens_out"] for run in runs),
        "tokens_per_run": mean([float(run["tokens_in"] + run["tokens_out"]) for run in runs]),
        "ttft_mean_ms": round(mean([float(v) for v in ttft]), 1) if ttft else None,
        "wall_s": round(wall, 2),
        "runs": runs,
    }
    out = (
        args.out
        or REPO / "docs" / "benchmarks" / "raw" / f"m4-langgraph-{payload['git']['sha']}.json"
    )
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(
        f"langgraph 成功率={payload['success_rate']:.2%} "
        f"token/次={payload['tokens_per_run']:.0f} "
        f"TTFT={payload['ttft_mean_ms']}ms 墙钟={payload['wall_s']}s"
    )
    print(f"写入: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main(), loop_factory=asyncio.SelectorEventLoop))
