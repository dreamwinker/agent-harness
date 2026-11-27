"""subagent.py — 子 agent 的交付物只有一份受校验的三段式摘要。

负责：摘要 schema（AGENTS.md §7.4）、把模型自由文本变成可信结构、把摘要压进
800 token 的预算，以及"摘要无效就让子 agent 重写"的重试环。
不负责：真正跑子任务与记事件（runtime/store 负责），也不负责把摘要塞进主 Agent
的 messages——调用方拿到 SubagentSummary 后自己决定怎么放进上下文。

为什么边界要这么窄：子 agent 的原始轨迹（几十万 token 的工具输出）漏一点到主
上下文里，"隔离"就白做了。所以这里只认一个 schema，校验不过就当没有结果，
宁可多问一次也不放行半成品。
"""

from __future__ import annotations

import json
from typing import Any, Final

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from . import obs
from .artifacts import canonical_json
from .llm.provider import LlmRequest, Provider

# 主 Agent 上下文里为一份摘要预留的上限。它是"预算"不是"目标"：
# 超过就截，截不动就问子 agent 重写，绝不悄悄塞进去。
MAX_SUMMARY_TOKENS: Final[int] = 800

MAX_CLAIM_CHARS: Final[int] = 300
MAX_QUOTE_CHARS: Final[int] = 200
MAX_CONCLUSION_CHARS: Final[int] = 1000

# 工具名 + 事件 seq，保证拿到摘要的人能顺着 source 回查原始轨迹。
# 没有 seq 也放行：有些事件（如一次 phase_enter）在整个任务里只有一条。
SOURCE_PATTERN: Final[str] = r"^(tool|event):[a-z_]+(:[0-9]+)?$"


class InvalidSummary(ValueError):
    """摘要不可用（JSON 语法错、字段缺失、schema 不符、预算装不下）。

    统一成一个异常，是因为调用方只关心"这份摘要能不能用"：重试环把消息原样
    拼回 prompt，上层把它变成一次失败尝试。消息必须能直接给人看——点名第几条
    evidence、哪个字段、违反了哪条规则。
    """


class Evidence(BaseModel):
    """一条可回查的证据。claim 是断言，source 是回查坐标，quote 是原文片段。"""

    # 拒绝计划外字段：模型多写一个 "confidence" 就说明它没按 schema 来，
    # 悄悄忽略会让"摘要为什么缺信息"变成谜案。
    model_config = ConfigDict(extra="forbid")

    claim: str = Field(min_length=1, max_length=MAX_CLAIM_CHARS)
    source: str = Field(pattern=SOURCE_PATTERN)
    quote: str | None = Field(default=None, max_length=MAX_QUOTE_CHARS)


class SubagentSummary(BaseModel):
    """主 Agent 唯一允许看到的子 agent 产出。

    evidence 至少 1 条：没有证据的结论在复盘时无法区分"查过"和"编的"。
    pending 可以空，但不能缺省成"没有未决项"以外的语义——主 Agent 必须显式处理。
    """

    model_config = ConfigDict(extra="forbid")

    conclusion: str = Field(min_length=1, max_length=MAX_CONCLUSION_CHARS)
    evidence: list[Evidence] = Field(min_length=1)
    pending: list[str] = Field(default_factory=list)


def estimate_tokens(text: str) -> int:
    """粗估 token 数：len(text) // 4，至少 1。

    与 llm/mock.py::estimate_tokens 同一口径（那边量 messages 的 str()，这边量
    序列化后的 JSON 文本），所以两边说的"800 token"是同一把尺子。

    **这是估算，不是真实 tokenizer。** 它对英文代码大约准，对中文偏低：多数
    tokenizer 里一个汉字接近 1 token，而这里按 4 字符 1 token 算。之所以仍然
    用它：预算检查必须离线、确定、零依赖，引一个真 tokenizer 会让"同一份摘要
    在不同依赖版本下判不同"——那正是本项目最怕的不确定性。
    """
    return max(1, len(str(text)) // 4)


def _format_loc(loc: tuple[int | str, ...]) -> str:
    """把 pydantic 的 ("evidence", 0, "quote") 写成 evidence[0].quote，人能对上号。"""
    out = ""
    for part in loc:
        if isinstance(part, int):
            out += f"[{part}]"
        else:
            out += f".{part}" if out else str(part)
    return out or "<root>"


def _describe(raw_detail: dict[str, Any]) -> str:
    """一条 pydantic 错误 → 一句人能读、也能直接喂回给模型的话。

    刻意不回显 input 原文：一是超长字段回显会把错误消息本身撑爆（它还要拼进
    下一条 prompt），二是日志里没必要出现模型输出。长度和字段名足够定位。
    """
    loc = _format_loc(raw_detail["loc"])
    kind = raw_detail["type"]
    ctx = raw_detail.get("ctx") or {}
    if kind == "missing":
        if raw_detail["loc"] == ("evidence",):
            return "evidence：缺少必填字段（摘要至少要 1 条 evidence，否则无效）"
        return f"{loc}：缺少必填字段"
    if kind == "string_too_short":
        return f"{loc}：不能为空"
    if kind == "string_too_long":
        actual = len(str(raw_detail.get("input", "")))
        return f"{loc}：长度 {actual} 超过上限 {ctx.get('max_length', '?')}"
    if kind == "too_short":
        return (
            f"{loc}：至少要 {ctx.get('min_length', 1)} 条（当前 {ctx.get('actual_length', 0)} 条）"
        )
    if kind == "string_pattern_mismatch":
        return (
            f"{loc}：格式不对，必须写成 tool:<工具名>:<seq> 或 event:<事件名>:<seq>，"
            "例如 tool:read_file:12"
        )
    if kind == "extra_forbidden":
        return f"{loc}：不认识的字段（摘要字段是固定的，不要自创）"
    if kind in {"string_type", "list_type", "dict_type", "int_type"}:
        expected = {"string_type": "字符串", "list_type": "数组", "dict_type": "对象"}
        return f"{loc}：类型应为{expected.get(kind, '整数')}"
    return f"{loc}：{raw_detail['msg']}"


def _format_validation_error(exc: ValidationError) -> str:
    return "；".join(_describe(dict(raw)) for raw in exc.errors())


def validate_summary(raw: str | dict[str, Any]) -> SubagentSummary:
    """把模型输出变成 SubagentSummary；任何不合规都抛 InvalidSummary。

    接受 str 和 dict 两种入口：模型手里拿到的永远是字符串，测试和回放手里
    往往已经是 dict；两条路走同一个 schema，才不会出现"测试过了、线上挂了"。
    """
    payload: Any = raw
    if isinstance(raw, str):
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise InvalidSummary(
                f"摘要不是合法 JSON：{exc.msg}（第 {exc.lineno} 行第 {exc.colno} 列）"
            ) from exc
    if not isinstance(payload, dict):
        raise InvalidSummary(f"摘要必须是 JSON 对象，实际是 {type(payload).__name__}")
    try:
        return SubagentSummary.model_validate(payload)
    except ValidationError as exc:
        raise InvalidSummary(_format_validation_error(exc)) from exc


# 超预算时的截断阶梯：(字段, 截到多少字)。顺序就是"牺牲顺序"：
#   1. quote —— 原文片段可以顺 source 回查，损失最小；
#   2. conclusion —— 结论再短也还在，主 Agent 至少知道往哪查；
#   3. pending —— 是主 Agent 必须处理的清单，最后才动；截到 0 时会从列表里消失，
#      所以 pack_summary 会把丢弃条数写进日志，不静默。
# evidence 的条数、claim、source 一律不碰：丢了证据就失去回查能力。
_SHRINK_STEPS: Final[tuple[tuple[str, int], ...]] = (
    ("quote", 120),
    ("quote", 80),
    ("quote", 40),
    ("quote", 20),
    ("quote", 0),
    ("conclusion", 600),
    ("conclusion", 300),
    ("conclusion", 150),
    ("conclusion", 75),
    ("conclusion", 30),
    ("conclusion", 10),
    ("pending", 120),
    ("pending", 60),
    ("pending", 30),
    ("pending", 12),
    ("pending", 0),
)


def _apply_step(payload: dict[str, Any], field: str, cap: int) -> None:
    """就地按 cap 截断某一类文本。cap 只减不增，所以重复应用是幂等的。"""
    if field == "quote":
        for item in payload["evidence"]:
            quote = item.get("quote")
            if quote is None:
                continue
            trimmed = str(quote)[:cap]
            if trimmed:
                item["quote"] = trimmed
            else:
                # 空字符串不如不要：canonical JSON 里 "quote":"" 也是 9 个字符
                item.pop("quote", None)
        return
    if field == "conclusion":
        payload["conclusion"] = str(payload["conclusion"])[:cap]
        return
    if field == "pending":
        kept = [str(item)[:cap] for item in payload["pending"]]
        payload["pending"] = [item for item in kept if item]
        return
    raise AssertionError(f"未知截断字段: {field}")  # pragma: no cover - 表是常量


def pack_summary(summary: SubagentSummary) -> str:
    """序列化成 ≤ MAX_SUMMARY_TOKENS 的紧凑 JSON，供主 Agent 的上下文使用。

    复用 artifacts.canonical_json：键排序 + 无空格，同一份摘要在任何机器上
    都得到同一个字符串（否则"上下文增量"这类数字没法复算）。

    quote 为 None 时整键省略：null 占 8 个字符，50 条证据就是 400 字符的纯噪音。

    **绝不静默丢弃 evidence。** 装不下时依次截 quote、conclusion、pending；
    全部截到底还装不下就抛 InvalidSummary 让子 agent 重写——丢证据等于让
    主 Agent 失去回查能力，那比多问一次贵得多。
    """
    payload: dict[str, Any] = summary.model_dump(mode="json", exclude_none=True)
    packed = canonical_json(payload)
    if estimate_tokens(packed) <= MAX_SUMMARY_TOKENS:
        return packed
    pending_before = len(payload["pending"])
    for field, cap in _SHRINK_STEPS:
        _apply_step(payload, field, cap)
        packed = canonical_json(payload)
        if estimate_tokens(packed) <= MAX_SUMMARY_TOKENS:
            obs.log(
                "subagent.summary_packed",
                tokens=estimate_tokens(packed),
                last_shrink=field,
                evidence=len(payload["evidence"]),
                pending_dropped=pending_before - len(payload["pending"]),
            )
            return packed
    raise InvalidSummary("摘要超预算，需要子 agent 提供更短的结论")


def _retry_prompt(prompt: str, error: InvalidSummary) -> str:
    """在原文后追加"上次错在哪"，而不是换一个 prompt。

    换 prompt 等于让模型重新理解任务；追加错误才能让它只改错的地方。
    """
    return (
        f"{prompt}\n\n"
        "上一次的答复不能用作摘要，校验错误如下：\n"
        f"{error}\n"
        "请据此修正，重新只输出一个 JSON 对象（不要解释，不要 Markdown 代码块）。"
    )


async def ask_subagent_with_retry(
    provider: Provider, prompt: str, *, attempts: int = 3
) -> tuple[SubagentSummary, int]:
    """要一份能过校验的摘要，最多问 attempts 次；返回 (摘要, 实际尝试次数)。

    每次失败都把校验错误原文拼进下一条 prompt：模型看不到自己的错误时，
    通常会原样再犯一次；告诉它"第 2 条 evidence 的 source 格式不对"，才有
    第二次机会。这也是这个重试环唯一的存在理由。

    ProviderError 不在这里吞：provider 挂了不是"摘要写错"，重试同一份 prompt
    也没用，应该由上层变成 error 事件。返回的实际尝试次数用于指标（返工率）。

    日志只记 prompt 长度，不记正文：prompt 里通常带着主任务上下文（文件内容、
    用户原话），而日志是长期留存的；留长度足够定位"是不是 prompt 太长导致
    模型跑偏"，正文留在子任务自己的事件里，用 harness inspect 查。
    """
    if attempts < 1:
        raise ValueError(f"attempts 至少为 1，收到 {attempts}")
    last_error: InvalidSummary | None = None
    current_prompt = prompt
    for attempt in range(1, attempts + 1):
        request = LlmRequest(
            model=provider.name,
            # 摘要要的是"把已经发生的事复述准"，不是创作；温度固定 0 让重试
            # 至少不会因为采样随机性在同一处反复翻车。
            params={"temperature": 0.0},
            messages=[{"role": "user", "content": current_prompt}],
        )
        response = await provider.complete(request)
        try:
            if response.stop_reason != "final":
                raise InvalidSummary(
                    f"子 agent 没有给出最终答复（stop_reason={response.stop_reason}），"
                    "需要一段 JSON 摘要"
                )
            summary = validate_summary(response.text)
        except InvalidSummary as exc:
            last_error = exc
            obs.log(
                "subagent.summary_invalid",
                attempt=attempt,
                attempts=attempts,
                prompt_chars=len(current_prompt),
                error=str(exc),
            )
            current_prompt = _retry_prompt(prompt, exc)
            continue
        obs.log(
            "subagent.summary_ok",
            attempts=attempt,
            prompt_chars=len(prompt),
            evidence=len(summary.evidence),
            pending=len(summary.pending),
        )
        return summary, attempt
    assert last_error is not None  # attempts ≥ 1，循环至少跑过一次
    raise InvalidSummary(f"子 agent 连续 {attempts} 次没有给出合法摘要，最后一次错误：{last_error}")
