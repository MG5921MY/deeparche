"""ToolAttempt —— 从 EventLog 派生的工具尝试状态（0.45.6 Phase 1）。

不新增状态库：`sys_tool_start` / `sys_tool_end` 是 durable 事实，
本模块只做纯投影。`started without end` 必须是 `unknown`（副作用不确定），
不能伪装成 `cancelled`。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Iterable

_STATUS_ALIASES = {
    "ok": "completed",
    "error": "failed",
    "timeout": "unknown",
    "completed": "completed",
    "failed": "failed",
    "cancelled": "cancelled",
    "leaked": "leaked",
    "unknown": "unknown",
}


@dataclass(frozen=True)
class ToolAttempt:
    attempt_id: str
    call_id: str
    tool_name: str
    status: str          # completed | failed | cancelled | leaked | unknown
    side_effect: str     # none | possible | performed


def project_tool_attempts(events: Iterable[Any]) -> dict[str, ToolAttempt]:
    """按 attempt_id 投影（started 未 end ⇒ unknown；后到的 end 覆盖）。"""
    attempts: dict[str, ToolAttempt] = {}
    for event in events:
        kind = getattr(event, "kind", None)
        payload = getattr(event, "payload", None)
        if payload is None and isinstance(event, dict):
            kind = event.get("kind")
            payload = event.get("payload") or {}
        if kind not in ("sys_tool_start", "sys_tool_end") or not isinstance(
                payload, Mapping):
            continue
        call_id = str(payload.get("call_id") or "")
        attempt_id = str(payload.get("attempt_id") or
                         payload.get("call_uid") or call_id)
        if not attempt_id:
            continue
        name = str(payload.get("tool_name") or "")
        if kind == "sys_tool_start":
            attempts[attempt_id] = ToolAttempt(
                attempt_id=attempt_id, call_id=call_id, tool_name=name,
                status="unknown",
                side_effect=str(payload.get("side_effect") or "possible"))
            continue
        status = str(payload.get("status") or "unknown")
        status = _STATUS_ALIASES.get(status, "unknown")
        attempts[attempt_id] = ToolAttempt(
            attempt_id=attempt_id, call_id=call_id, tool_name=name,
            status=status,
            side_effect=str(payload.get("side_effect") or "possible"))
    return attempts
