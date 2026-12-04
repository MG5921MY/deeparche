"""ToolHost 进程协议 codec：UTF-8 JSON Lines 字节流。

协议 v1（core 内部，无 I/O、无产品知识）：
- stdin/stdout 只承载 UTF-8 JSON 一行 + LF；
- stderr 是诊断通道，不参与结果；
- 非 UTF-8 / 非 JSON / 多行 / 非 object ⇒ `ToolProtocolError`；
- 不读取 locale / PYTHONIOENCODING，不做 GBK/latin-1/replace 回退。

错误只报告 offset / 总字节数 / 协议期望，不打印 payload（可能含敏感参数）。
"""

from __future__ import annotations

import json
from typing import Any

PROTOCOL_ENCODING = "utf-8"


class ToolProtocolError(ValueError):
    """进程工具协议错误（调用方映射为 TOOL_CRASH）。"""


def encode_message(payload: dict[str, Any]) -> bytes:
    """dict -> UTF-8 JSON 一行 + LF。"""
    if not isinstance(payload, dict):
        raise ToolProtocolError(
            "协议要求 JSON object（offset=0；期望 UTF-8 JSON Lines）")
    try:
        text = json.dumps(payload, ensure_ascii=False,
                          separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise ToolProtocolError(
            f"JSON 编码失败（offset=0；协议期望可序列化 object）：{exc}"
        ) from None
    return text.encode(PROTOCOL_ENCODING) + b"\n"


def decode_message(raw: bytes) -> dict[str, Any]:
    """UTF-8 JSON 一行 -> dict；严格拒绝非法字节/多行/非 object。"""
    if not isinstance(raw, bytes):
        raise ToolProtocolError(
            f"协议输入必须是 bytes（total={len(raw) if raw is not None else 0}；"
            "期望 UTF-8 JSON Lines）")
    total = len(raw)
    try:
        text = raw.decode(PROTOCOL_ENCODING)
    except UnicodeDecodeError as exc:
        raise ToolProtocolError(
            f"非 UTF-8 字节（offset={exc.start}；total={total}；"
            "协议期望 UTF-8 JSON Lines）") from None
    # 协议以单个 LF 结尾；不吞多行。
    if text.endswith("\n"):
        text = text[:-1]
    if "\n" in text or "\r" in text:
        pos = text.find("\n")
        if pos < 0:
            pos = text.find("\r")
        raise ToolProtocolError(
            f"多行/回车（offset={max(pos, 0)}；total={total}；"
            "协议期望恰好一行 JSON + LF）")
    if not text.strip():
        raise ToolProtocolError(
            f"空消息（offset=0；total={total}；协议期望恰好一行 JSON + LF）")
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ToolProtocolError(
            f"非 JSON（offset={exc.pos}；total={total}；"
            "协议期望 UTF-8 JSON Lines）") from None
    if not isinstance(payload, dict):
        raise ToolProtocolError(
            f"JSON 顶层必须是 object（offset=0；total={total}；"
            "协议期望 JSON object）")
    return payload


__all__ = ["PROTOCOL_ENCODING", "ToolProtocolError",
           "encode_message", "decode_message"]
