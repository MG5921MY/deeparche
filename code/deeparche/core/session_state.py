"""SessionState —— 从 EventLog 重建的 durable 会话状态（0.45.6 Phase 3）。

`sys_session_state` 是控制事件（不进模型消息）；状态不落第二存储。
投影同时把「busy 后只有 turn_end、没有 state 终止」的旧日志收敛为
idle/interrupted。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable


@dataclass(frozen=True)
class SessionState:
    status: str        # idle | busy | interrupted | retrying
    session_id: str
    reason: str
    turn_id: str | None


#: turn_end.status -> session status（旧日志缺 state 终止时兜底）
_TURN_END_STATUS = {
    "completed": "idle",
    "recovered": "idle",
    "cancelled": "interrupted",
    "failed": "interrupted",
}


def project_session_state(events: Iterable[Any]) -> SessionState:
    """线性投影最后一个有效状态（state 事件优先；turn_end 兜底）。"""
    status, session_id, reason, turn_id = "idle", "", "", None
    pending_busy = False
    for event in events:
        kind = getattr(event, "kind", None)
        payload = getattr(event, "payload", None)
        if payload is None and isinstance(event, dict):
            kind = event.get("kind")
            payload = event.get("payload") or {}
        if not isinstance(payload, dict) and not hasattr(payload, "get"):
            continue
        if kind == "sys_session_state":
            status = str(payload.get("status") or status)
            session_id = str(payload.get("session_id") or session_id)
            reason = str(payload.get("reason") or "")
            turn_id = payload.get("turn_id") or turn_id
            pending_busy = status == "busy"
        elif kind == "sys_turn_end" and pending_busy:
            end_status = str(payload.get("status") or "")
            status = _TURN_END_STATUS.get(end_status, "interrupted")
            reason = str(payload.get("reason") or reason)
            turn_id = payload.get("turn_id") or turn_id
            pending_busy = False
    return SessionState(status, session_id, reason, turn_id)
