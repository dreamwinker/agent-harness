"""obs.py — 结构化日志与脱敏。

负责：把运行期日志写成单行 JSON（stderr）、在写之前抹掉密钥。
不负责：业务事件（那是 events 表，属于数据而不是日志）。

为什么脱敏放在"序列化之后"做：嵌套 payload 里任何一层都可能夹着 key，
逐字段判断一定会漏；先把整条记录序列化成字符串，再用正则扫一遍，才是穷举。
局限也要写清楚：正则是启发式的，它能挡住"手滑把 key 打进日志"，
挡不住刻意伪装（base64、拆分拼接）。真正的保险是密钥只从环境变量读、从不写进事件。
"""

from __future__ import annotations

import json
import logging
import re
import sys
from typing import Any, Final

# sk- 开头的 token（DeepSeek/OpenAI 风格）
_SK_TOKEN: Final[re.Pattern[str]] = re.compile(r"sk-[A-Za-z0-9_\-]{6,}")

# authorization 头：连 scheme（Bearer/Basic）一起抹，否则 scheme 后的凭据会漏出来
_AUTH_HEADER: Final[re.Pattern[str]] = re.compile(
    r'(?i)("?authorization"?\s*[:=]\s*)"?[^\r\n"}]*'
)

# 常见密钥字段名：值抹掉，键保留，方便对着日志排查"哪个字段漏了"
_CRED_FIELD: Final[re.Pattern[str]] = re.compile(
    r'(?i)("?(?:api[_-]?key|access[_-]?token|secret|password)"?\s*[:=]\s*)"?[^\r\n"}]*'
)

_logger = logging.getLogger("harness")


def redact(text: str) -> str:
    """抹掉常见密钥形态。宁可多抹，不可漏抹。"""
    out = _SK_TOKEN.sub("sk-***", text)
    out = _AUTH_HEADER.sub(r'\1"***"', out)
    out = _CRED_FIELD.sub(r'\1"***"', out)
    return out


def configure(level: str = "INFO") -> None:
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(message)s"))
    _logger.handlers[:] = [handler]
    _logger.setLevel(getattr(logging, level.upper(), logging.INFO))
    _logger.propagate = False


def log(event: str, level: str = "info", **fields: Any) -> None:
    """写一条 JSON 日志。字段里的异常对象用 default=str 兜住，绝不让日志本身抛错。"""
    if not _logger.handlers:
        configure()
    record: dict[str, Any] = {"event": event, "level": level, **fields}
    try:
        line = json.dumps(record, ensure_ascii=False, default=str)
    except (TypeError, ValueError):  # pragma: no cover - default=str 已经兜住绝大多数
        line = json.dumps({"event": event, "level": level, "error": "unserializable fields"})
    _logger.log(getattr(logging, level.upper(), logging.INFO), redact(line))
