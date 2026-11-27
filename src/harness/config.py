"""config.py — 配置的来源与校验。

负责：从环境变量（及仓库根的 dotenv 文件）读配置、给默认值、在启动时一次性校验。
不负责：业务开关的语义、运行期热更新（三周项目不需要）。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

# 用 127.0.0.1 而不是 localhost：Windows 上 localhost 会先解析到 ::1，
# 而 compose 发布的端口只在 IPv4 上，连 ::1 会被防火墙静默丢弃，表现为"卡住不报错"。
DEFAULT_DATABASE_URL = "postgresql://harness:harness@127.0.0.1:5433/harness"
KNOWN_PROVIDERS = ("mock", "deepseek")


class ConfigError(Exception):
    """配置缺失或非法。必须在启动时就炸，而不是跑一半才发现。"""


@dataclass(frozen=True, slots=True)
class Settings:
    database_url: str
    provider: str
    model: str
    deepseek_base_url: str
    deepseek_api_key: str | None
    budget_tokens: int | None
    max_steps: int
    log_level: str

    def require_api_key(self) -> str:
        """只有真正要调真实模型时才要求 key；mock 路径不该因为缺 key 而失败。"""
        if not self.deepseek_api_key:
            raise ConfigError(
                "HARNESS_PROVIDER=deepseek 需要 DEEPSEEK_API_KEY；"
                "在终端执行 setx DEEPSEEK_API_KEY \"sk-...\" 后重开终端，"
                "或先用 --provider mock。"
            )
        return self.deepseek_api_key


def _int_or_none(raw: str | None, *, name: str) -> int | None:
    if raw is None or raw.strip() == "":
        return None
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} 必须是整数，实际是 {raw!r}") from exc
    if value <= 0:
        return None
    return value


def _int(raw: str | None, default: int, *, name: str) -> int:
    value = _int_or_none(raw, name=name)
    return default if value is None else value


def load_settings(env_file: Path | None = None) -> Settings:
    """读取配置。override=False：真实环境变量优先于 dotenv 文件。"""
    load_dotenv(env_file if env_file is not None else Path(".env"), override=False)

    provider = (os.getenv("HARNESS_PROVIDER") or "mock").strip().lower()
    if provider not in KNOWN_PROVIDERS:
        raise ConfigError(
            f"HARNESS_PROVIDER 只能是 {KNOWN_PROVIDERS}，实际是 {provider!r}"
        )

    return Settings(
        database_url=os.getenv("DATABASE_URL") or DEFAULT_DATABASE_URL,
        provider=provider,
        model=os.getenv("HARNESS_MODEL") or "deepseek-chat",
        deepseek_base_url=os.getenv("DEEPSEEK_BASE_URL") or "https://api.deepseek.com",
        deepseek_api_key=os.getenv("DEEPSEEK_API_KEY") or None,
        budget_tokens=_int_or_none(os.getenv("HARNESS_BUDGET_TOKENS"), name="HARNESS_BUDGET_TOKENS"),
        max_steps=_int(os.getenv("HARNESS_MAX_STEPS"), 20, name="HARNESS_MAX_STEPS"),
        log_level=(os.getenv("HARNESS_LOG_LEVEL") or "INFO").upper(),
    )
