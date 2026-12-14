"""只读补全数据视图（**不读盘/不改状态**）。

CLI/API 都把手头已有的数据注入本视图；语法与候选解析在
`command_completion.py`，本模块不承担第二套命令分支。

`data_for(source, text)` 由调用方提供（CLI = DeepArcheCompleter 的 getter；
API = ProductRuntime 的现有只读数据面）。异常一律空候选——候选面不得阻断输入。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from deeparche.core.command_grammar import tokenize
from deeparche.product.orch.command_args import resolve_args


_SESSION_RESUME_VIEWS = ("main", "subagent", "all")


def session_view_for_text(text: str) -> str:
    """从 `/sessions resume <view>` 原文提取视图；其他命令形态返回 ""。

    视图位只认第一位置非旗标 token（grammar 允许 flag 任意位置）；缺失/
    非法值返回 ""（不按视图过滤，执行面仍由 handler 校验）。
    """
    try:
        tokens = tokenize(str(text or ""))
    except Exception:                                      # noqa: BLE001
        return ""
    if len(tokens) < 3:
        return ""
    if tokens[0].value != "/sessions" or tokens[1].value != "resume":
        return ""
    for token in tokens[2:]:
        value = str(token.value or "")
        if value.startswith("-"):
            continue
        view = value.lower()
        return view if view in _SESSION_RESUME_VIEWS else ""
    return ""


def visible_event_page(events, limit: int = 100,
                       before_seq: int | None = None) -> dict:
    """可见 user turn start 候选分页（`event_ids`/`event.targets` 单一数据面）。

    唯一回滚/分叉标记是 user turn start：只列当前会话可见的 user turn；
    排除 assistant/tool/control/residual 与不可见事件。可见性语义复用
    `TimelineIndex`（与 fork/revert 同一领域实现）。

    分页按**事件 seq 游标**（不按 offset——事件追加不会导致游标漂移）：
    首屏（`before_seq=None`）取最近 `limit` 条；下一页传
    `before_seq=next_before_seq` 取更旧一页；`limit<=0` 返回全部。
    返回 `{"rows", "has_more", "next_before_seq"}`——不静默局部。
    """
    from collections.abc import Mapping

    from deeparche.product.orch.revert import TimelineIndex

    try:
        items = list(events or [])
        timeline = TimelineIndex.from_events(items)
    except Exception:                                      # noqa: BLE001
        return {"rows": [], "has_more": False, "next_before_seq": None}
    previews: dict[str, str] = {}
    for ev in items:
        if isinstance(ev, Mapping):
            eid = str(ev.get("event_id") or "")
            payload = ev.get("payload")
        else:
            eid = str(getattr(ev, "event_id", "") or "")
            payload = getattr(ev, "payload", None)
        if not eid or not isinstance(payload, Mapping):
            continue
        turn = payload.get("turn")
        if not isinstance(turn, Mapping):
            continue
        text, has_tool = "", False
        for part in turn.get("parts") or []:
            if not isinstance(part, Mapping):
                continue
            kind = str(part.get("type") or "")
            if kind == "tool_call":
                has_tool = True
            elif kind == "text" and not text:
                text = " ".join(str(part.get("text") or "").split())
        if not text and has_tool:
            text = "工具调用"
        previews[eid] = text[:40]
    collected: list[tuple[int, tuple[str, str, str]]] = []
    for node in timeline.records():
        if (node.control or node.kind != "turn" or node.residual
                or node.role != "user"
                or not timeline.is_visible_node(node)):
            continue
        preview = previews.get(node.event_id, "")
        label = f"{node.event_id[:8]} user: {preview}" if preview else \
            f"{node.event_id[:8]} user"
        collected.append(
            (node.seq, (node.event_id, label, f"seq {node.seq} · user")))
    if before_seq is not None:
        cursor = int(before_seq)
        collected = [item for item in collected if item[0] < cursor]
    has_more = False
    if limit is not None and int(limit) > 0:
        page = collected[-int(limit):]
        has_more = len(collected) > len(page)
    else:
        page = collected
    next_before_seq = page[0][0] if has_more and page else None
    return {"rows": [row for _seq, row in page],
            "has_more": has_more,
            "next_before_seq": next_before_seq}


def visible_event_rows(events, limit: int = 100) -> list[tuple[str, str, str]]:
    """可见 user turn start 候选（`event_ids` 数据源）——只读补全投影。

    复用 `visible_event_page` 的同一分页/可见性实现；最多保留最近
    `limit` 个（`limit<=0` = 全部）。
    """
    return visible_event_page(events, limit=limit)["rows"]


@dataclass
class CompletionView:
    data_for: Callable[[str, str], dict] | None = None
    #: 直接注入的静态数据（测试/独立使用）；优先于 data_for 中的同名键。
    data: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_mapping(cls, data: dict[str, Any]) -> "CompletionView":
        return cls(data=dict(data))

    def source_rows(self, source: str, text: str = "") -> list[tuple[str, str, str]]:
        if not source or source == "none":
            return []
        payload = dict(self.data)
        if self.data_for is not None:
            try:
                payload.update(self.data_for(source, text) or {})
            except Exception:                                  # noqa: BLE001
                return []
        if source == "sessions":
            payload["session_view"] = session_view_for_text(text)
        try:
            return list(resolve_args(source, **payload))
        except Exception:                                      # noqa: BLE001
            return []

    # 显式命名方法用于守卫/测试；语义仍走 source_rows（单源）。
    def sessions(self, text: str = ""):
        return self.source_rows("sessions", text)

    def persistent_ids(self, text: str = ""):
        return self.source_rows("persistent_ids", text)

    def workspaces(self, text: str = ""):
        return self.source_rows("workspaces", text)

    def config_backups(self, text: str = "", kind: str = "deeparche"):
        return self.source_rows("config_backups", text)

    def config_keys(self, text: str = "", kind: str = "deeparche"):
        return self.source_rows("config_keys", text)

    def config_sections(self, text: str = "", kind: str = "deeparche"):
        return self.source_rows("config_sections", text)

    def cleanup_ops(self, text: str = ""):
        return self.source_rows("cleanup_ops", text)

    def approvals(self, text: str = ""):
        return self.source_rows("approval_ids", text)

    def agents(self, text: str = ""):
        return self.source_rows("agents", text)

    def providers(self, text: str = ""):
        return self.source_rows("providers", text)

    def models(self, text: str = ""):
        return self.source_rows("models", text)

    def skills(self, text: str = ""):
        return self.source_rows("skill_names", text)

    def todo_ids(self, text: str = ""):
        return self.source_rows("todo_ids", text)

    def subagent_tasks(self, text: str = ""):
        return self.source_rows("subagent_tasks", text)

    def feishu_targets(self, text: str = ""):
        return self.source_rows("feishu_arg1", text)

    def transcript_entries(self, text: str = ""):
        return self.source_rows("transcript_args", text)

    def reload_sources(self, text: str = ""):
        return self.source_rows("reload_sources", text)


__all__ = ["CompletionView", "session_view_for_text", "visible_event_page",
           "visible_event_rows"]
