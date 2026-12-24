"""只读补全数据视图（**不读盘/不改状态**）。

CLI/API 都把手头已有的数据注入本视图；语法与候选解析在
`command_completion.py`，本模块不承担第二套命令分支。

`data_for(source, text)` 由调用方提供（CLI = DeepArcheCompleter 的 getter；
API = ProductRuntime 的现有只读数据面）。异常一律空候选——候选面不得阻断输入。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Callable

from deeparche.core.command_grammar import tokenize
from deeparche.core.event_window import (
    EVENT_TARGETS_DEFAULT_LIMIT, EVENT_TARGETS_MAX_LIMIT)
from deeparche.product.orch.command_args import resolve_args


_SESSION_RESUME_VIEWS = ("main", "subagent", "all")


def _empty_event_page() -> dict:
    return {"rows": [], "has_more": False, "next_before_seq": None}


def _validate_event_targets_limit(limit: Any) -> int:
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise ValueError(
            f"limit 必须是整数，收到 {type(limit).__name__}")
    if limit < 1 or limit > EVENT_TARGETS_MAX_LIMIT:
        raise ValueError(
            f"limit 必须在 1..{EVENT_TARGETS_MAX_LIMIT}，收到 {limit}")
    return int(limit)


def _validate_event_targets_before_seq(before_seq: Any) -> int | None:
    if before_seq is None:
        return None
    if (isinstance(before_seq, bool) or not isinstance(before_seq, int)
            or before_seq < 0):
        raise ValueError(
            f"before_seq 必须是非负整数，收到 {before_seq!r}")
    return int(before_seq)


def _event_target_preview(ev: Any) -> str | None:
    payload = (ev.get("payload") if isinstance(ev, Mapping)
               else getattr(ev, "payload", None))
    if not isinstance(payload, Mapping):
        return None
    turn = payload.get("turn")
    if not isinstance(turn, Mapping):
        return None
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
    return text[:40]


def _event_target_row(node: Any, preview: str) -> tuple[str, str, str]:
    label = (f"{node.event_id[:8]} user: {preview}" if preview
             else f"{node.event_id[:8]} user")
    return (node.event_id, label, f"seq {node.seq} · user")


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


def visible_event_page(
        events, limit: int = EVENT_TARGETS_DEFAULT_LIMIT,
        before_seq: int | None = None) -> dict:
    """可见 user turn start 候选分页（`event_ids`/`event.targets` 单一数据面）。

    唯一回滚/分叉标记是 user turn start：只列当前会话可见的 user turn；
    排除 assistant/tool/control/residual 与不可见事件。可见性语义复用
    `TimelineIndex`（与 fork/revert 同一领域实现）。

    分页按**事件 seq 游标**（不按 offset——事件追加不会导致游标漂移）：
    首屏（`before_seq=None`）取最近 `limit` 条；下一页传
    `before_seq=next_before_seq` 取更旧一页；`limit` 必须为
    1..EVENT_TARGETS_MAX_LIMIT（默认 100/上限 500），`limit<=0` 非法。
    返回 `{"rows", "has_more", "next_before_seq"}`——不静默局部。
    """
    limit = _validate_event_targets_limit(limit)
    cursor = _validate_event_targets_before_seq(before_seq)

    from deeparche.product.orch.revert import TimelineIndex

    try:
        items = list(events or [])
        timeline = TimelineIndex.from_events(items)
    except Exception:                                      # noqa: BLE001
        return _empty_event_page()
    previews: dict[str, str] = {}
    for ev in items:
        eid = (str(ev.get("event_id") or "") if isinstance(ev, Mapping)
               else str(getattr(ev, "event_id", "") or ""))
        if not eid:
            continue
        preview = _event_target_preview(ev)
        if preview is not None:
            previews[eid] = preview
    collected: list[tuple[int, tuple[str, str, str]]] = []
    for node in timeline.records():
        if (node.control or node.kind != "turn" or node.residual
                or node.role != "user"
                or not timeline.is_visible_node(node)):
            continue
        preview = previews.get(node.event_id, "")
        collected.append((node.seq, _event_target_row(node, preview)))
    if cursor is not None:
        collected = [item for item in collected if item[0] < cursor]
    page = collected[-limit:]
    has_more = len(collected) > len(page)
    next_before_seq = page[0][0] if has_more and page else None
    return {"rows": [row for _seq, row in page],
            "has_more": has_more,
            "next_before_seq": next_before_seq}


def visible_event_page_indexed(
        journal, *, tail_source_events: Any = (),
        limit: int = EVENT_TARGETS_DEFAULT_LIMIT,
        before_seq: int | None = None) -> dict:
    """索引化可见 user turn start 分页（SQLite/File 后端同一可见性规则）。

    - 可见性只读 `sys_reset`/`sys_revert`/`sys_branch` 控制事件（按 kind/seq
      索引或 File 流式回退），用 `TimelineVisibility`（与 TimelineIndex 同一
      状态机）在 seq 坐标上计算；
    - 候选按 D 类 user turn target 派生索引分批向前读取
      （`page_user_turn_targets_before`；File 后端同语义流式回退），流式
      过滤直到达到 `limit+1` 条可见 user turn 或有界结束；不调用
      `iter_events` 全量扫描/不构造完整事件列表；
    - `tail_source_events` 只补 journal 尚未落盘的尾部事件（seq > latest_seq）；
    - 与 `visible_event_page(full_events, ...)` 逐项等价（含 reset/revert/
      branch 隐藏、跨页游标、追加稳定）。
    """
    limit = _validate_event_targets_limit(limit)
    cursor = _validate_event_targets_before_seq(before_seq)
    from deeparche.core.context import KIND_RECOVERY
    from deeparche.product.orch.revert import (
        TIMELINE_VISIBILITY_KINDS, TimelineVisibility,
        timeline_control_action, timeline_event_view,
        timeline_node_for_event)

    journal_latest = int(journal.latest_seq() or 0)
    tail: list[tuple[str, int, str, Any, Any]] = []
    for ev in tail_source_events or ():
        eid, seq, kind, payload = timeline_event_view(ev)
        if seq > journal_latest:
            tail.append((eid, seq, kind, payload, ev))
    tail.sort(key=lambda item: item[1])

    visibility_kinds = TIMELINE_VISIBILITY_KINDS
    controls: list[tuple[int, str, Any]] = []
    if journal_latest > 0:
        for ev in journal.iter_events_by_kinds(
                visibility_kinds, after_seq=0, upto_seq=journal_latest):
            _eid, seq, kind, payload = timeline_event_view(ev)
            controls.append((seq, kind, payload))
    for _eid, seq, kind, payload, _ev in tail:
        if kind in visibility_kinds:
            controls.append((seq, kind, payload))
    controls.sort(key=lambda item: item[0])

    actions: list[tuple[int, str, str | None]] = []
    target_ids: list[str] = []
    for seq, kind, payload in controls:
        action = timeline_control_action(kind, payload)
        if action is None:
            continue
        op, target = action
        actions.append((seq, op, target))
        if target is not None:
            target_ids.append(target)
    resolved: dict[str, int] = (
        dict(journal.seqs_by_ids(target_ids)) if target_ids else {})
    for eid, seq, _kind, _payload, _ev in tail:
        if eid:
            resolved[eid] = seq

    vis = TimelineVisibility()
    for seq, op, target in actions:
        if op == "reset":
            vis.apply_reset(seq)
            continue
        if target is None:
            vis.apply_revert(seq, None)
            continue
        target_seq = resolved.get(target)
        if target_seq is None or int(target_seq) > int(seq):
            return _empty_event_page()
        vis.apply_revert(seq, int(target_seq))

    min_seq = int(vis.last_reset_seq or 0)
    candidate_kinds = ("turn", KIND_RECOVERY)
    tail_candidates: list[Any] = []
    for _eid, seq, kind, _payload, ev in reversed(tail):
        if seq <= min_seq:
            break
        if cursor is not None and seq >= cursor:
            continue
        if kind in candidate_kinds:
            tail_candidates.append(ev)

    collect_limit = limit + 1
    collected_desc: list[tuple[int, tuple[str, str, str]]] = []

    def _consume(ev: Any) -> None:
        node = timeline_node_for_event(ev)
        if (node is None or node.control or node.kind != "turn"
                or node.role != "user" or node.residual):
            return
        if not vis.is_visible(node.seq, control=False):
            return
        preview = _event_target_preview(ev) or ""
        collected_desc.append(
            (node.seq, _event_target_row(node, preview)))

    for ev in tail_candidates:
        _consume(ev)
        if len(collected_desc) >= collect_limit:
            break

    if len(collected_desc) < collect_limit and journal_latest > 0:
        batch = min(max(limit * 2, 256), 1000)
        before_j = (journal_latest + 1 if cursor is None
                    else min(cursor, journal_latest + 1))
        while before_j > min_seq + 1 and len(collected_desc) < collect_limit:
            if vis.cut_seq is not None and vis.cut_at_seq is not None:
                jump = max(min_seq, int(vis.cut_seq))
                if (before_j > jump + 1
                        and before_j <= int(vis.cut_at_seq) + 1):
                    before_j = jump + 1
            if before_j <= min_seq + 1:
                break
            rows = journal.page_user_turn_targets_before(
                before_seq=before_j, limit=batch, after_seq=min_seq)
            if not rows:
                break
            for rec in rows:
                _consume(rec)
                if len(collected_desc) >= collect_limit:
                    break
            if len(rows) < batch or len(collected_desc) >= collect_limit:
                break
            next_before = int(rows[-1].get("seq") or 0)
            if next_before >= before_j:
                break
            before_j = next_before

    if len(collected_desc) > limit:
        has_more = True
        page = list(reversed(collected_desc[:limit]))
        next_before_seq = page[0][0]
    else:
        has_more = False
        page = list(reversed(collected_desc))
        next_before_seq = None
    return {"rows": [row for _seq, row in page],
            "has_more": has_more,
            "next_before_seq": next_before_seq}


def visible_event_rows(
        events, limit: int = EVENT_TARGETS_DEFAULT_LIMIT
) -> list[tuple[str, str, str]]:
    """可见 user turn start 候选（`event_ids` 数据源）——只读补全投影。

    复用 `visible_event_page` 的同一分页/可见性实现；最多保留最近
    `limit` 个（limit 必须为 1..500，默认 100）。
    """
    return visible_event_page(events, limit=limit)["rows"]


@dataclass(frozen=True)
class CompletionContext:
    """补全 provider 的只读上下文（产品补全语义；core 不感知）。

    `state` 是只读状态访问器（duck typing，由产品 API 构造，只暴露属性读取、
    不暴露写操作）：provider 经 `context.state` 取当前 provider/model/agent/
    thinking/sandbox/verbose/cost_display/approval/work_dir 等投影。无上下文
    （纯本地/离线补全）= 无 active 数据。
    """
    state: Any = None


@dataclass
class CompletionView:
    data_for: Callable[[str, str], dict] | None = None
    #: active provider 的只读上下文（由调用方构造；provider 自取所需投影）。
    context: CompletionContext | None = None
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


__all__ = ["CompletionContext", "CompletionView", "session_view_for_text",
           "visible_event_page", "visible_event_page_indexed",
           "visible_event_rows"]
