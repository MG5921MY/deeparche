"""
消息 ↔ Turn 重建（平台·纯函数——S3 2026-09-12 自 product/orch/checkpoint 上收）。

用途：**仅测试/历史重放夹具**（私有 `_` 前缀）。生产 Context 只认
EventLog 投影；禁止用本模块反向重建上下文（R5/P1-3 2026-10-21）。
实现私有；产品侧不再 re-export。
"""

from __future__ import annotations

from datetime import datetime, timezone

import json
from typing import Any



# B1（2026-10-16）：`parse_tool_arguments` 已下移 `core/types.py`
# ——`core` 在 `orch` 之下，上收后全链共用（本模块 re-export）。
from deeparche.core.types import parse_tool_arguments  # noqa: F401,E402


def utc_now_iso() -> str:
    """当前 UTC 时刻（ISO8601，**显式 Z**）——消息 ts 存储单源（S1 2026-09-26）。

    参考实证（OpenHands 教训）：禁止无时区字符串当墙钟——展示端必须能
    无歧义地换算本地时区。
    """
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace(
        "+00:00", "Z")


def new_message_id() -> str:
    """消息稳定 id（S1c 2026-09-26：附件/定位/编辑用；全局唯一）。"""
    import uuid as _uuid
    return _uuid.uuid4().hex[:16]


def stamp_message(msg: dict) -> dict:
    """为消息补 `ts` + 稳定 `id`（已有则不动——**存量历史不重写**）。

    S1/S1c 定稿：ts = ISO8601 UTC 显式 Z；id = 稳定标识（附件/定位/编辑）；
    附件 schema 预留：消息**可**带 `images`/`files`（缺省=空；读者
    需容忍缺失）——不在此写空数组（避每条消息臆肿）。
    """
    if isinstance(msg, dict):
        if not msg.get("ts"):
            msg["ts"] = utc_now_iso()
        if not msg.get("id"):
            msg["id"] = new_message_id()
    return msg


def bind_event_ids(messages: list[dict], events: list) -> None:
    """把 EventLog 的稳定 event_id 绑定到展示消息（R5 2026-10-21）。

    `messages_log` 是独立 UI 流；revert/恢复 只允许用这里的 event_id
    定位事件时间线，禁止再用消息内容重建 context。
    """
    from deeparche.core.context import _thaw
    candidates: list[tuple[str, str, str]] = []
    for ev in events:
        kind = getattr(ev, "kind", "")
        if kind == "turn":
            d = _thaw(ev.payload.get("turn") or {})
            role = str(d.get("role") or "")
            text = "".join(str(p.get("text") or "") for p in (d.get("parts") or [])
                           if p.get("type") == "text")
            candidates.append((str(ev.event_id), role, text))
        elif kind == "sys_notice":
            candidates.append((str(ev.event_id), "user",
                               str(ev.payload.get("text") or "")))
    used: set[str] = set()
    for m in messages:
        if not isinstance(m, dict):
            continue
        if m.get("event_id"):
            used.add(str(m["event_id"]))
            continue
        role = str(m.get("role") or "")
        content = m.get("content")
        text = content if isinstance(content, str) else ""
        for eid, erole, etext in candidates:
            if eid in used or erole != role:
                continue
            if text and etext and text != etext:
                continue
            if not text and etext:
                continue
            m["event_id"] = eid
            used.add(eid)
            break
