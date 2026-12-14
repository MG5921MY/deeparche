"""ToolTiming —— 从 EventLog 派生的统一工具执行耗时（纯投影）。

`sys_tool_timing` 由 AgentLoop 在每个**实际执行**的工具返回后写入；
本模块只做纯投影，不新增状态库。未实际执行（未知工具/审批拒绝/
派发前取消）没有该事件 ⇒ 无 ToolTiming，不补造、不迁移。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Iterable


@dataclass(frozen=True)
class ToolTiming:
    call_id: str
    tool_name: str
    duration_ms: int
    read_only: bool

    def to_dict(self) -> dict:
        return {
            "call_id": self.call_id,
            "tool_name": self.tool_name,
            "duration_ms": self.duration_ms,
            "read_only": self.read_only,
        }


def project_tool_timings(events: Iterable[Any]) -> list[ToolTiming]:
    """按事件顺序投影 `sys_tool_timing`（同 call_id 只取首条）。"""
    timings: list[ToolTiming] = []
    seen: set[str] = set()
    for event in events:
        kind = getattr(event, "kind", None)
        payload = getattr(event, "payload", None)
        if payload is None and isinstance(event, Mapping):
            kind = event.get("kind")
            payload = event.get("payload") or {}
        if kind != "sys_tool_timing" or not isinstance(payload, Mapping):
            continue
        call_id = str(payload.get("call_id") or "")
        duration = payload.get("duration_ms")
        if (not call_id or call_id in seen
                or isinstance(duration, bool)
                or not isinstance(duration, int) or duration < 0):
            continue
        seen.add(call_id)
        timings.append(ToolTiming(
            call_id=call_id,
            tool_name=str(payload.get("tool_name") or ""),
            duration_ms=duration,
            read_only=bool(payload.get("read_only")),
        ))
    return timings


__all__ = ["ToolTiming", "project_tool_timings"]
