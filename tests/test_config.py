"""test_config.py — 配置读取与启动期校验。"""

from __future__ import annotations

import pytest

from harness.config import ConfigError, load_settings

ENV_KEYS = [
    "DATABASE_URL",
    "HARNESS_PROVIDER",
    "HARNESS_MODEL",
    "DEEPSEEK_BASE_URL",
    "DEEPSEEK_API_KEY",
    "HARNESS_BUDGET_TOKENS",
    "HARNESS_MAX_STEPS",
    "HARNESS_LOG_LEVEL",
]


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    # 配置单测应只检查环境变量/defaults，不读取仓库的真实 .env。
    # 否则开发者配置了 API key 后，“缺 key”测试会误通过，失败断言还可能打印密钥。
    monkeypatch.chdir(tmp_path)
    for key in ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


def test_默认值是mock且无预算上限() -> None:
    settings = load_settings()
    assert settings.provider == "mock"
    assert settings.budget_tokens is None
    assert settings.max_steps == 20
    assert settings.database_url.endswith(":5433/harness")


def test_环境变量优先(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HARNESS_PROVIDER", "MOCK")
    monkeypatch.setenv("HARNESS_BUDGET_TOKENS", "1234")
    monkeypatch.setenv("HARNESS_MAX_STEPS", "7")
    settings = load_settings()
    assert settings.provider == "mock"
    assert settings.budget_tokens == 1234
    assert settings.max_steps == 7


def test_未知provider启动就炸(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HARNESS_PROVIDER", "openai")
    with pytest.raises(ConfigError):
        load_settings()


def test_预算非整数就炸(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HARNESS_BUDGET_TOKENS", "很多")
    with pytest.raises(ConfigError):
        load_settings()


def test_预算零或负数视为未设置(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HARNESS_BUDGET_TOKENS", "0")
    assert load_settings().budget_tokens is None


def test_deepseek_缺key时报错信息可执行(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HARNESS_PROVIDER", "deepseek")
    settings = load_settings()
    with pytest.raises(ConfigError) as excinfo:
        settings.require_api_key()
    assert "DEEPSEEK_API_KEY" in str(excinfo.value)


def test_deepseek_有key时返回(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test-123456")
    assert load_settings().require_api_key() == "sk-test-123456"


def test_mock_不需要key() -> None:
    settings = load_settings()
    assert settings.provider == "mock"
    assert settings.deepseek_api_key is None
