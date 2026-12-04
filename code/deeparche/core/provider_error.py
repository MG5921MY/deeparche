"""ProviderError —— LLM 传输/认证/配额错误的 durable 分类（0.45.6 Phase 2）。

分类属于内核：产品只消费 `error_class` / `retryable`，不自行猜测。
消息必须 sanitized（不含密钥/完整请求体）；事件由 loop 在 sys_turn_end 前写。
"""

from __future__ import annotations

import re
from typing import Any

ERROR_CLASSES = ("auth", "quota", "context_overflow", "transport", "unknown")

_SECRET_PATTERNS = (
    re.compile(r"(?i)\bsk-[A-Za-z0-9_-]{8,}\b"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"(?i)\b(api[_-]?key|access[_-]?token|password)\s*[=:]\s*\S+"),
)


def sanitize_provider_message(message: Any, *, limit: int = 500) -> str:
    text = str(message or "")
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub("<redacted>", text)
    text = " ".join(text.split())
    return text[:limit]


def classify_provider_error(*, exc: BaseException | None = None,
                            status: int | None = None,
                            code: str | None = None,
                            message: Any = "",
                            provider: str = "",
                            request_id: str | None = None) -> dict:
    """把异常/状态码/错误码/文本归一为 durable provider error 载荷。"""
    text = f"{message} {exc or ''}".lower()
    err_code = str(code or "").lower()
    try:
        status_int = int(status) if status is not None else None
    except (TypeError, ValueError):
        status_int = None

    if (status_int in (401, 403) or err_code in (
            "invalid_api_key", "authentication_error", "permission_denied")
            or any(k in text for k in (
                "unauthorized", "invalid api key", "authentication",
                "forbidden", "api key", "permission denied"))):
        error_class, retryable = "auth", False
    elif (status_int == 429 or err_code in (
            "rate_limit_exceeded", "insufficient_quota", "quota_exceeded")
            or any(k in text for k in (
                "rate limit", "too many requests", "quota",
                "insufficient quota"))):
        error_class, retryable = "quota", True
    elif (err_code in ("context_length_exceeded", "context_overflow")
            or any(k in text for k in (
                "context length", "maximum context", "too many tokens",
                "token limit", "prompt is too long", "context window"))):
        error_class, retryable = "context_overflow", False
    elif (status_int in (408, 409, 425, 500, 502, 503, 504)
            or isinstance(exc, (TimeoutError, ConnectionError, OSError))
            or any(k in text for k in (
                "timeout", "timed out", "connection", "network",
                "temporarily unavailable", "overloaded", "stream error"))):
        error_class, retryable = "transport", True
    else:
        error_class, retryable = "unknown", False

    raw_message = (str(message) if message not in (None, "")
                   else str(exc or ""))
    if not raw_message:
        raw_message = (f"provider error ({err_code or status_int or 'unknown'})")
    return {
        "error_class": error_class,
        "retryable": retryable,
        "provider": str(provider or ""),
        "request_id": (str(request_id) if request_id else None),
        "message": sanitize_provider_message(raw_message),
    }
