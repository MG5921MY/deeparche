"""回滚/撤销引擎——**event_id / seq 单坐标**（0.44.4 T4）。

设计对齐 Kilo SessionRevert：
- 软回退：revert 只"隐藏"（单条 `sys_branch`），发新消息才永久化（finalize）；
- 栈式：每个栈条目 = 一个单轮（`/revert both n` = n 条），`/revert undo n` 逐轮恢复；
- 轮次快照：每轮结束记录工作区快照（`turns`），文件回退/恢复精确到轮；
- 文件只恢复 agent 改过的（轮次快照 diff），用户自己的修改不受影响。

**坐标（T4 2026-10-31）**
一切以 EventLog 的 `event_id` / `seq` 为准：
- `target_event_id` / `target_seq`：回退点（回到该事件**之前**——该事件及其后丢弃）；
- `branch_head_event_id` / `branch_head_seq`：回退**之前**的视图头（undo 恢复到它）；
- 轮次快照 `turns` = `{seq, hash, files}`；命名检查点 `points` = `{label, hash, seq, event_id}`；
- 栈条目 = `{target_*, branch_head_*, files, hash, scope, messages, skipped}`
  （`messages` = 该步丢弃的可见消息数；files-only 恒 0）；
- **不读 messages_log、不用消息索引、不认 view_count**（第二坐标已删除）。

undo 仅限**发新消息之前**：`prepare_turn` 在回合开始调用 `finalize` 清栈
（对齐 Kilo: send a new message to make this permanent）。

职责边界：编排层（依赖会话 checkpoint 与 SnapshotRepo）；内核零改动；
展示层负责确认提示与渲染。
"""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

from deeparche.core.compaction import COMPACTION_KIND
from deeparche.core.context import (
    KIND_BRANCH, KIND_COMPACTION, KIND_NOTICE, KIND_RECOVERY, KIND_RESET,
    KIND_REVERT)
from deeparche.core.event_window import EventNotFoundError
from deeparche.orch.transcript import (
    CONTROL_KINDS, ROLE_CONTROL, DisplayPageBase, DisplayProjector)
from deeparche.product.orch.checkpoint import SnapshotRepo

#: 可见性控制事件 kind（OUT-711 控制投影与 OUT-714 TimelineVisibility 单源）。
TIMELINE_VISIBILITY_KINDS = (KIND_RESET, KIND_REVERT, KIND_BRANCH)

#: 非控制时间线节点 kind（与 timeline_node_from_fields 分类同源）。
_NONCONTROL_NODE_KINDS = frozenset({
    KIND_NOTICE, KIND_COMPACTION, "turn", KIND_RECOVERY,
})

#: 索引化倒序页扫批大小（有界内存；不读全量事件）。
_NODE_SCAN_PAGE = 16

#: 回退**范围**（2026-10-17 用户裁定：默认绑定安全，但允许显式只做一边）。
#:
#:   `both`          文件回退 + 对话回退（默认）
#:   `context-only`  只回退**对话**——**不动工作区文件**
#:   `files-only`    只回滚**文件**——**不动对话**
#:
#: `files-only` 的栈条目记**当前视图头**（对话不变）——否则 undo/finalize
#: 会把"应当保留的对话"当成已截断。见 `_apply_step`。
REVERT_SCOPES = ("both", "context-only", "files-only")


@dataclass
class RevertStep:
    """单次回退的栈条目（一个单轮）——event_id/seq 单坐标。"""

    target_event_id: str | None          # 回退点（None = 空视图）
    branch_head_event_id: str | None     # 回退前的视图头（undo 恢复目标）
    target_seq: int                      # 0 = 空视图
    branch_head_seq: int                 # 0 = 空视图
    files: list[str] = field(default_factory=list)  # 该步回退的 agent 文件
    hash: str | None = None              # pre-revert 快照（undo 恢复文件用）
    scope: str = "both"
    #: 该步当时丢弃的可见消息数（status 展示；files-only 恒 0）
    messages: int = 0
    #: 保留现状的文件——从未进入过任何快照（被快照策略排除；删除即数据丢失）
    skipped: list[str] = field(default_factory=list)

    @classmethod
    def from_entry(cls, entry: dict) -> "RevertStep":
        return cls(
            target_event_id=entry.get("target_event_id"),
            branch_head_event_id=entry.get("branch_head_event_id"),
            target_seq=int(entry.get("target_seq") or 0),
            branch_head_seq=int(entry.get("branch_head_seq") or 0),
            files=list(entry.get("files") or []),
            hash=entry.get("hash"),
            scope=str(entry.get("scope") or "both"),
            messages=int(entry.get("messages") or 0),
            skipped=list(entry.get("skipped") or []))

    def to_entry(self) -> dict:
        return {"target_event_id": self.target_event_id,
                "branch_head_event_id": self.branch_head_event_id,
                "target_seq": self.target_seq,
                "branch_head_seq": self.branch_head_seq,
                "files": list(self.files), "hash": self.hash,
                "scope": self.scope, "messages": self.messages,
                "skipped": list(self.skipped)}


def seq_map(events: Iterable[Any]) -> dict[str, int]:
    out: dict[str, int] = {}
    for ev in events:
        eid = str(getattr(ev, "event_id", "") or "")
        if eid:
            out[eid] = int(getattr(ev, "seq", 0) or 0)
    return out


@dataclass(frozen=True)
class TimelineNode:
    """回滚时间线节点（轻量坐标；不持有 Turn / 展示 payload）。"""

    event_id: str
    seq: int
    kind: str
    role: str
    order: int
    control: bool = False
    residual: bool = False


@dataclass
class TimelineVisibility:
    """时间线可见性的**唯一**状态机（seq 坐标；无完整事件序列依赖）。

    - reset(seq)：隐藏 `seq <= last_reset_seq` 的非控制记录；
    - revert/branch(seq, target_seq)：仅隐藏 `cut_seq < seq <= cut_at_seq`
      的非控制记录（`target_seq=None` ⇒ 空视图 `cut_seq=-1`）；
    - control 记录恒可见。
    全量 `TimelineIndex` 与索引化 event.targets 读取共用本状态机。
    """

    view_epoch: int = 0
    last_reset_seq: int | None = None
    cut_seq: int | None = None
    cut_at_seq: int | None = None

    def apply_reset(self, seq: int) -> None:
        self.view_epoch += 1
        self.last_reset_seq = int(seq)
        self.cut_seq = self.cut_at_seq = None

    def apply_revert(self, seq: int, target_seq: int | None) -> None:
        self.view_epoch += 1
        self.cut_seq = -1 if target_seq is None else int(target_seq)
        self.cut_at_seq = int(seq)

    def is_visible(self, seq: int, *, control: bool = False) -> bool:
        if control:
            return True
        seq = int(seq)
        if (self.last_reset_seq is not None
                and seq <= int(self.last_reset_seq)):
            return False
        return not (self.cut_seq is not None and self.cut_at_seq is not None
                    and int(self.cut_seq) < seq <= int(self.cut_at_seq))

    def is_cut_hidden(self, seq: int) -> bool:
        return (self.cut_seq is not None and self.cut_at_seq is not None
                and int(self.cut_seq) < int(seq) <= int(self.cut_at_seq))


def _timeline_view(ev: Any) -> tuple[str, int, str, Any]:
    """事件 → `(event_id, seq, kind, payload)`（不复制 payload）。"""
    if hasattr(ev, "event_id") and hasattr(ev, "kind"):
        return (str(getattr(ev, "event_id", "") or ""),
                int(getattr(ev, "seq", 0) or 0),
                str(getattr(ev, "kind", "") or ""),
                getattr(ev, "payload", None))
    if isinstance(ev, Mapping):
        return (str(ev.get("event_id") or ""), int(ev.get("seq") or 0),
                str(ev.get("kind") or ""), ev.get("payload"))
    if hasattr(ev, "to_dict"):
        return _timeline_view(ev.to_dict())
    return "", 0, "", None


def timeline_event_view(ev: Any) -> tuple[str, int, str, Any]:
    """事件 → `(event_id, seq, kind, payload)`（不复制 payload 的单一视图）。"""
    return _timeline_view(ev)


def timeline_control_action(
        kind: str, payload: Any) -> tuple[str, str | None] | None:
    """控制事件 → 可见性动作 `("reset", None)` / `("revert", target_id|None)`。"""
    if kind == KIND_RESET:
        return ("reset", None)
    if kind in (KIND_REVERT, KIND_BRANCH):
        body = payload if isinstance(payload, Mapping) else {}
        target = body.get("target_event_id")
        return ("revert", None if target is None else str(target))
    return None


def timeline_node_from_fields(
        eid: str, seq: int, kind: str, payload: Any, *,
        order: int = 0) -> TimelineNode | None:
    """事件字段 → 时间线节点（回滚/目标候选共用同一分类规则）。"""
    body = payload if isinstance(payload, Mapping) else {}
    if kind in CONTROL_KINDS:
        return TimelineNode(
            event_id=eid, seq=seq, kind=kind, role=ROLE_CONTROL,
            order=order, control=True)
    if kind == KIND_NOTICE:
        return TimelineNode(
            event_id=eid, seq=seq, kind="notice", role="user", order=order)
    if kind == KIND_COMPACTION:
        return TimelineNode(
            event_id=eid, seq=seq, kind=COMPACTION_KIND, role="user",
            order=order)
    if kind in ("turn", KIND_RECOVERY):
        turn = body.get("turn")
        if not isinstance(turn, Mapping):
            return None
        role = str(turn.get("role") or "")
        if role not in ("user", "assistant", "tool"):
            return None
        residual = role == "tool"
        if role == "assistant" and not residual:
            residual = any(
                isinstance(part, Mapping)
                and part.get("type") == "tool_call"
                for part in (turn.get("parts") or []))
        return TimelineNode(
            event_id=eid, seq=seq, kind="turn", role=role,
            order=order, residual=residual)
    return None


def timeline_node_for_event(ev: Any, *, order: int = 0) -> TimelineNode | None:
    """事件 → 时间线节点（与 `TimelineIndex.from_events` 同一分类规则）。"""
    eid, seq, kind, payload = _timeline_view(ev)
    return timeline_node_from_fields(
        eid, seq, kind, payload, order=order)


class TimelineIndex:
    """回滚目标索引：流式事件 → 可见用户轮坐标（单一时间线，无第二内容源）。

    与 `DisplayProjector.project()` 的可见性语义一致（reset 移除非控制记录、
    revert 移动分支切点、control 恒可见），但**只保留坐标节点**：不构造
    Turn、不物化全量展示记录、不复制事件 payload。

    目标解析是回滚命令的唯一入口：`/revert n` 不再 `list(ctx.events)`，
    也不再用全量 DisplayProjector 投影。
    """

    def __init__(self) -> None:
        self._nodes: list[TimelineNode] = []
        self._order_by_id: dict[str, int] = {}
        self._seq_by_id: dict[str, int] = {}
        self._hidden_ids: set[str] = set()
        self._visibility = TimelineVisibility()
        self._order = 0
        self._max_seq = 0

    @classmethod
    def from_events(cls, events: Iterable[Any]) -> "TimelineIndex":
        index = cls()
        for ev in events:
            eid, seq, kind, payload = _timeline_view(ev)
            order = index._order
            index._order += 1
            index._max_seq = max(index._max_seq, seq)
            if eid:
                index._order_by_id[eid] = order
                index._seq_by_id[eid] = seq
            body = payload if isinstance(payload, Mapping) else {}
            action = timeline_control_action(kind, payload)
            if action is not None:
                op, target = action
                if op == "reset":
                    index._visibility.apply_reset(seq)
                    index._hidden_ids.update(
                        n.event_id for n in index._nodes
                        if not n.control and n.event_id)
                    index._nodes = [n for n in index._nodes if n.control]
                    continue
                assert op == "revert"
                if target is None:
                    index._visibility.apply_revert(seq, None)
                else:
                    limit_seq = index._seq_by_id.get(target)
                    if limit_seq is None:
                        raise ValueError(
                            f"Revert/Branch 目标不存在: {target}")
                    index._visibility.apply_revert(seq, limit_seq)
                continue
            node = timeline_node_from_fields(
                eid, seq, kind, body, order=order)
            if node is not None:
                index._nodes.append(node)
        return index

    # -- 查询 ------------------------------------------------------------

    @property
    def max_seq(self) -> int:
        return self._max_seq

    def seq_of(self, event_id: str | None) -> int | None:
        if not event_id:
            return None
        return self._seq_by_id.get(str(event_id))

    def _visible(self, node: TimelineNode) -> bool:
        return self._visibility.is_visible(node.seq, control=node.control)

    def records(self) -> list[TimelineNode]:
        """可见记录（含控制记录；与 DisplayProjector 的 visible 过滤同义）。"""
        return [n for n in self._nodes if self._visible(n)]

    def turn_targets(self, n: int) -> list[dict]:
        if n < 1:
            raise ValueError("轮数必须 >= 1")
        records = self.records()
        users = [r for r in records
                 if r.kind == "turn" and r.role == "user"]
        if n > len(users):
            raise ValueError(f"当前仅 {len(users)} 轮用户输入，无法回退 {n} 轮")
        pos = {r.order: i for i, r in enumerate(records)}
        head = records[-1] if records else None
        out: list[dict] = []
        for k in range(1, n + 1):
            rec = users[-k]
            idx = pos[rec.order]
            prev = records[idx - 1] if idx > 0 else None
            out.append({
                "target_event_id": prev.event_id if prev is not None else None,
                "target_seq": prev.seq if prev is not None else 0,
                "branch_head_event_id": head.event_id if head is not None else None,
                "branch_head_seq": head.seq if head is not None else 0,
                # selected user turn start（与 cut boundary 分开存储）
                "user_event_id": rec.event_id,
                "user_seq": rec.seq,
            })
            head = prev
        return out

    def checkpoint_target(self, checkpoint: dict, label: str) -> dict:
        point = next((pc for pc in checkpoint.get("points", [])
                      if pc.get("label") == label), None)
        if point is None:
            raise KeyError(label)
        records = self.records()
        head = records[-1] if records else None
        target_eid = str(point.get("event_id") or "")
        idx = next((i for i, r in enumerate(records)
                    if r.event_id == target_eid), None)
        if idx is None:
            pseq = int(point.get("seq") or 0)
            idx = max((i for i, r in enumerate(records)
                       if r.seq <= pseq), default=None)
        if idx is None:
            raise KeyError(label)
        rec = records[idx]
        if rec.residual:
            target_idx = None
            for j in range(idx, -1, -1):
                cand = records[j]
                if cand.kind == "turn" and cand.role == "user":
                    target_idx = j - 1 if j > 0 else -1
                    break
            if target_idx is None:
                raise KeyError(label)
            rec = records[target_idx] if target_idx >= 0 else None
        return {"target_event_id": rec.event_id if rec is not None else None,
                "target_seq": rec.seq if rec is not None else 0,
                "head_event_id": head.event_id if head is not None else None,
                "head_seq": head.seq if head is not None else 0,
                "hash": str(point.get("hash") or "")}

    def visible_after(self, seq: int) -> int:
        """`seq` 之后仍可见的非控制记录数（回退预览的 discarded 口径）。"""
        return sum(1 for n in self._nodes
                   if not n.control and n.seq > int(seq)
                   and self._visible(n))

    @property
    def view_epoch(self) -> int:
        """reset/branch 次数（与展示 `DisplayPageBase.view_epoch` 同口径）。"""
        return self._visibility.view_epoch

    def node(self, event_id: str | None) -> TimelineNode | None:
        """event_id → 可见节点（非记录/未知返回 None）。"""
        if not event_id:
            return None
        return next((n for n in self._nodes if n.event_id == str(event_id)),
                    None)

    def knows_event(self, event_id: str | None) -> bool:
        """event_id 是否出现在本时间线（含 reset/分支隐藏的非控制记录）。"""
        return bool(event_id) and str(event_id) in self._order_by_id

    def is_visible_node(self, node: TimelineNode) -> bool:
        return self._visible(node)

    def is_visible_event(self, event_id: str | None) -> bool:
        """任意 event_id 的可见性（不可见 = reset 移除 / 分支切点之后）。"""
        if not event_id:
            return False
        eid = str(event_id)
        if eid in self._hidden_ids:
            return False
        seq = self._seq_by_id.get(eid)
        if seq is None:
            return False
        return not self._visibility.is_cut_hidden(seq)

    def previous_visible(self, event_id: str) -> TimelineNode | None:
        """目标事件**之前**最近一条可见记录（cut-before 的保留边界）。"""
        records = self.records()
        idx = next((i for i, r in enumerate(records)
                    if r.event_id == str(event_id)), None)
        if idx is None:
            return None
        return records[idx - 1] if idx > 0 else None

    def head(self) -> TimelineNode | None:
        """当前视图最后一条记录（含控制记录）。"""
        records = self.records()
        return records[-1] if records else None


class IndexedTimeline:
    """journal 索引化时间线视图（与 `TimelineIndex` 逐例同语义，不全量重放）。

    - 可见性：只读 `TIMELINE_VISIBILITY_KINDS` 控制事件，经 OUT-711
      `DisplayProjector.extend_page_base` 控制投影 + OUT-714
      `TimelineVisibility` 单源状态机计算；
    - 节点分类：复用 `timeline_node_from_fields`/`timeline_control_action`
      单源；只按 seq 倒序 `page_before` / D 类目标索引读取边界所需事件；
    - cut 计数：`count_events_by_kinds` 索引计数（不物化全量节点/不读
      全量事件）；`order` 字段使用 seq 坐标（排序仍由 seq 决定）。
    """

    def __init__(self, journal: Any) -> None:
        self._journal = journal
        latest = journal.latest_seq()
        self._latest_seq = int(latest) if latest is not None else 0
        self._seq_by_id: dict[str, int] = {}
        self._event_cache: dict[str, dict | None] = {}
        self._control_nodes_cache: list[TimelineNode] | None = None
        self._control_seqs_cache: list[int] | None = None
        self._head_resolved = False
        self._head_node: TimelineNode | None = None
        self._visibility = self._load_visibility()

    # -- 基线与可见性 ----------------------------------------------------

    def _load_visibility(self) -> TimelineVisibility:
        if self._latest_seq <= 0:
            return TimelineVisibility()
        controls = list(self._journal.iter_events_by_kinds(
            TIMELINE_VISIBILITY_KINDS, after_seq=0,
            upto_seq=self._latest_seq))
        action_targets: list[tuple[str, str | None, int]] = []
        target_ids: list[str] = []
        for ev in controls:
            _eid, seq, kind, payload = timeline_event_view(ev)
            action = timeline_control_action(kind, payload)
            if action is None:
                continue
            op, target = action
            action_targets.append((op, target, int(seq)))
            if target is not None:
                target_ids.append(target)
        raw_resolved = (dict(self._journal.seqs_by_ids(target_ids))
                        if target_ids else {})
        resolved: dict[str, int] = {}
        for eid, seq in raw_resolved.items():
            if isinstance(seq, int) and not isinstance(seq, bool):
                resolved[str(eid)] = int(seq)
        for _op, target, seq in action_targets:
            if target is None:
                continue
            target_seq = resolved.get(target)
            if target_seq is None or target_seq > seq:
                raise ValueError(f"Revert/Branch 目标不存在: {target}")
        base = DisplayProjector.extend_page_base(
            DisplayPageBase(), controls,
            seq_by_id=resolved, through_seq=self._latest_seq)
        return TimelineVisibility(
            view_epoch=int(base.view_epoch),
            last_reset_seq=(int(base.last_reset_seq)
                            if base.last_reset_seq is not None else None),
            cut_seq=(int(base.cut_seq)
                     if base.cut_seq is not None else None),
            cut_at_seq=(int(base.cut_at_seq)
                        if base.cut_at_seq is not None else None))

    @property
    def view_epoch(self) -> int:
        return int(self._visibility.view_epoch)

    @property
    def max_seq(self) -> int:
        return int(self._latest_seq)

    # -- 单事件 / 节点查询 ----------------------------------------------

    def seq_of(self, event_id: str | None) -> int | None:
        if not event_id:
            return None
        eid = str(event_id)
        if eid in self._seq_by_id:
            return self._seq_by_id[eid]
        resolved = self._journal.seqs_by_ids([eid]) or {}
        seq = resolved.get(eid)
        if isinstance(seq, int) and not isinstance(seq, bool):
            self._seq_by_id[eid] = int(seq)
            return int(seq)
        return None

    def knows_event(self, event_id: str | None) -> bool:
        return self.seq_of(event_id) is not None

    def _get_event(self, event_id: str | None) -> dict | None:
        if not event_id:
            return None
        eid = str(event_id)
        if eid in self._event_cache:
            return self._event_cache[eid]
        try:
            ev = self._journal.get_event(eid)
        except EventNotFoundError:
            ev = None
        if isinstance(ev, Mapping):
            rec: dict | None = dict(ev)
        elif ev is None:
            rec = None
        else:
            rec = {"event_id": str(getattr(ev, "event_id", eid) or eid),
                   "seq": int(getattr(ev, "seq", 0) or 0),
                   "kind": str(getattr(ev, "kind", "") or ""),
                   "payload": getattr(ev, "payload", None)}
        self._event_cache[eid] = rec
        if rec is not None:
            seq = rec.get("seq")
            if isinstance(seq, int) and not isinstance(seq, bool):
                self._seq_by_id[eid] = int(seq)
        return rec

    def _node_retained(self, node: TimelineNode) -> bool:
        if node.control:
            return True
        last = self._visibility.last_reset_seq
        return last is None or int(node.seq) > int(last)

    def _classify_event(self, ev: Any) -> TimelineNode | None:
        eid, seq, kind, payload = timeline_event_view(ev)
        if timeline_control_action(kind, payload) is not None:
            return None
        return timeline_node_from_fields(
            eid, seq, kind, payload, order=seq)

    def _probe_event(self, ev: Any) -> tuple[TimelineNode | None, bool]:
        """事件 → `(保留节点|None, resolve_event 可见判据)`。"""
        eid, seq, kind, payload = timeline_event_view(ev)
        if timeline_control_action(kind, payload) is not None:
            return None, not self._visibility.is_cut_hidden(seq)
        node = timeline_node_from_fields(
            eid, seq, kind, payload, order=seq)
        if node is None:
            return None, not self._visibility.is_cut_hidden(seq)
        if node.control:
            return node, True
        if not self._node_retained(node):
            return None, False
        return node, self._visibility.is_visible(seq, control=False)

    def probe_event(self, ev: Any) -> tuple[TimelineNode | None, bool]:
        """事件 → `(保留节点|None, resolve_event 可见判据)`。"""
        return self._probe_event(ev)

    def node(self, event_id: str | None) -> TimelineNode | None:
        ev = self._get_event(event_id)
        if ev is None:
            return None
        node = self._classify_event(ev)
        if node is None or not self._node_retained(node):
            return None
        return node

    def is_visible_node(self, node: TimelineNode) -> bool:
        return self._visibility.is_visible(node.seq, control=node.control)

    def is_visible_event(self, event_id: str | None) -> bool:
        if not event_id:
            return False
        eid = str(event_id)
        ev = self._get_event(eid)
        if ev is None:
            return False
        _eid, seq, kind, payload = timeline_event_view(ev)
        if timeline_control_action(kind, payload) is None:
            node = timeline_node_from_fields(
                eid, seq, kind, payload, order=seq)
            last = self._visibility.last_reset_seq
            if (node is not None and not node.control
                    and last is not None and int(node.seq) <= int(last)):
                return False
        return not self._visibility.is_cut_hidden(seq)

    # -- 控制节点 / 可见边界 --------------------------------------------

    def _control_nodes(self) -> tuple[list[TimelineNode], list[int]]:
        if self._control_nodes_cache is None:
            nodes: list[TimelineNode] = []
            seqs: list[int] = []
            if self._latest_seq > 0 and CONTROL_KINDS:
                for ev in self._journal.iter_events_by_kinds(
                        CONTROL_KINDS, after_seq=0,
                        upto_seq=self._latest_seq):
                    eid, seq, kind, payload = timeline_event_view(ev)
                    node = timeline_node_from_fields(
                        eid, seq, kind, payload, order=seq)
                    if node is not None and node.control:
                        nodes.append(node)
                        seqs.append(int(node.seq))
            self._control_nodes_cache = nodes
            self._control_seqs_cache = seqs
        return (self._control_nodes_cache,
                self._control_seqs_cache or [])

    def _last_control_before(self, upper_exclusive: int) -> TimelineNode | None:
        nodes, seqs = self._control_nodes()
        if not nodes:
            return None
        idx = bisect_left(seqs, int(upper_exclusive)) - 1
        return nodes[idx] if idx >= 0 else None

    def _visible_noncontrol_ranges(
            self, lo_exclusive: int, hi_exclusive: int
    ) -> list[tuple[int, int]]:
        floor = max(int(lo_exclusive), 0,
                    int(self._visibility.last_reset_seq or 0))
        hi = int(hi_exclusive)
        if hi <= floor + 1:
            return []
        cut_seq = self._visibility.cut_seq
        cut_at = self._visibility.cut_at_seq
        if cut_seq is None or cut_at is None:
            return [(floor, hi)]
        ranges: list[tuple[int, int]] = []
        high_lo = max(int(cut_at), floor)
        if hi > high_lo + 1:
            ranges.append((high_lo, hi))
        low_hi = min(int(cut_seq) + 1, hi)
        if low_hi > floor + 1:
            ranges.append((floor, low_hi))
        return ranges

    def _scan_last_noncontrol_in_range(
            self, lo: int, hi: int) -> TimelineNode | None:
        cursor = int(hi)
        lower = int(lo)
        while cursor > lower + 1:
            page = self._journal.page_before(
                cursor, limit=_NODE_SCAN_PAGE)
            events = getattr(page, "events", ()) or ()
            if not events:
                return None
            for ev in reversed(events):
                eid, seq, kind, payload = timeline_event_view(ev)
                if seq <= lower:
                    return None
                if kind not in _NONCONTROL_NODE_KINDS:
                    continue
                node = timeline_node_from_fields(
                    eid, seq, kind, payload, order=seq)
                if node is None or node.control:
                    continue
                if self._visibility.is_visible(node.seq, control=False):
                    return node
            first_seq = int(timeline_event_view(events[0])[1])
            if (first_seq <= lower or first_seq >= cursor
                    or not bool(getattr(page, "has_before", False))):
                return None
            cursor = first_seq
        return None

    def _last_noncontrol_before(
            self, upper_exclusive: int) -> TimelineNode | None:
        upper = min(int(upper_exclusive), self._latest_seq + 1)
        for lo, hi in self._visible_noncontrol_ranges(0, upper):
            node = self._scan_last_noncontrol_in_range(lo, hi)
            if node is not None:
                return node
        return None

    def _last_visible_before(
            self, upper_exclusive: int) -> TimelineNode | None:
        upper = min(int(upper_exclusive), self._latest_seq + 1)
        if upper <= 0:
            return None
        control = self._last_control_before(upper)
        noncontrol = self._last_noncontrol_before(upper)
        if control is None:
            return noncontrol
        if noncontrol is None:
            return control
        return control if int(control.seq) > int(noncontrol.seq) else noncontrol

    def previous_visible_before_seq(self, seq: int) -> TimelineNode | None:
        return self._last_visible_before(int(seq))

    def previous_visible(self, event_id: str) -> TimelineNode | None:
        node = self.node(event_id)
        if node is None or not self.is_visible_node(node):
            return None
        return self.previous_visible_before_seq(int(node.seq))

    def head(self) -> TimelineNode | None:
        if not self._head_resolved:
            self._head_node = self._last_visible_before(
                self._latest_seq + 1)
            self._head_resolved = True
        return self._head_node

    # -- 计数（索引聚合，不物化全量节点） ------------------------------

    def _count_visible_nodes(
            self, after_seq: int, upto_seq: int, *,
            kinds: tuple[str, ...],
            payload_field: str | None = None,
            payload_values: tuple[str, ...] | None = None) -> int:
        lo = max(int(after_seq),
                 int(self._visibility.last_reset_seq or 0))
        hi = min(int(upto_seq), self._latest_seq)
        if hi <= lo:
            return 0
        total = int(self._journal.count_events_by_kinds(
            kinds, after_seq=lo, upto_seq=hi,
            payload_field=payload_field,
            payload_values=payload_values))
        cut_seq = self._visibility.cut_seq
        cut_at = self._visibility.cut_at_seq
        if cut_seq is not None and cut_at is not None:
            hidden_lo = max(lo, int(cut_seq))
            hidden_hi = min(hi, int(cut_at))
            if hidden_hi > hidden_lo:
                total -= int(self._journal.count_events_by_kinds(
                    kinds, after_seq=hidden_lo, upto_seq=hidden_hi,
                    payload_field=payload_field,
                    payload_values=payload_values))
        return total

    def visible_after(self, seq: int) -> int:
        """`seq` 之后仍可见的非控制记录数（索引计数，不重放全量）。"""
        total = self._count_visible_nodes(
            int(seq), self._latest_seq,
            kinds=(KIND_NOTICE, KIND_COMPACTION))
        total += self._count_visible_nodes(
            int(seq), self._latest_seq,
            kinds=("turn", KIND_RECOVERY),
            payload_field="turn.role",
            payload_values=("user", "assistant", "tool"))
        return total

    def _visible_user_count(self) -> int:
        return self._count_visible_nodes(
            0, self._latest_seq,
            kinds=("turn", KIND_RECOVERY),
            payload_field="turn.role",
            payload_values=("user",))

    # -- 目标解析（与 TimelineIndex 同返回形状） ------------------------

    def _iter_visible_user_nodes_desc(self, upper_exclusive: int):
        upper = min(int(upper_exclusive), self._latest_seq + 1)
        if upper <= 0:
            return
        for lo, hi in self._visible_noncontrol_ranges(0, upper):
            cursor = int(hi)
            lower = int(lo)
            while cursor > lower + 1:
                rows = self._journal.page_user_turn_targets_before(
                    before_seq=cursor, limit=_NODE_SCAN_PAGE,
                    after_seq=lower)
                if not rows:
                    break
                for rec in rows:
                    eid, seq, kind, payload = timeline_event_view(rec)
                    if seq >= cursor or seq <= lower:
                        continue
                    if not self._visibility.is_visible(
                            seq, control=False):
                        continue
                    node = timeline_node_from_fields(
                        eid, seq, kind, payload, order=seq)
                    if (node is not None and not node.control
                            and node.kind == "turn"
                            and node.role == "user"):
                        yield node
                last_seq = int(timeline_event_view(rows[-1])[1])
                if len(rows) < _NODE_SCAN_PAGE or last_seq >= cursor:
                    break
                cursor = last_seq

    def _last_visible_user_at_or_before(
            self, seq_limit: int) -> TimelineNode | None:
        upper = min(int(seq_limit) + 1, self._latest_seq + 1)
        if upper <= 0:
            return None
        return next(self._iter_visible_user_nodes_desc(upper), None)

    def _last_visible_node_at_or_before(
            self, seq_limit: int) -> TimelineNode | None:
        upper = min(int(seq_limit) + 1, self._latest_seq + 1)
        return self._last_visible_before(upper) if upper > 0 else None

    def turn_targets(self, n: int) -> list[dict]:
        if n < 1:
            raise ValueError("轮数必须 >= 1")
        total = self._visible_user_count()
        if n > total:
            raise ValueError(f"当前仅 {total} 轮用户输入，无法回退 {n} 轮")
        users: list[TimelineNode] = []
        for node in self._iter_visible_user_nodes_desc(
                self._latest_seq + 1):
            users.append(node)
            if len(users) >= n:
                break
        if len(users) < n:
            raise ValueError(f"当前仅 {total} 轮用户输入，无法回退 {n} 轮")
        head = self.head()
        out: list[dict] = []
        for rec in users:
            prev = self.previous_visible_before_seq(int(rec.seq))
            out.append({
                "target_event_id": prev.event_id if prev is not None else None,
                "target_seq": prev.seq if prev is not None else 0,
                "branch_head_event_id": (head.event_id
                                         if head is not None else None),
                "branch_head_seq": head.seq if head is not None else 0,
                "user_event_id": rec.event_id,
                "user_seq": rec.seq,
            })
            head = prev
        return out

    def checkpoint_target(self, checkpoint: dict, label: str) -> dict:
        point = next((pc for pc in (checkpoint.get("points") or [])
                      if pc.get("label") == label), None)
        if point is None:
            raise KeyError(label)
        head = self.head()
        target_eid = str(point.get("event_id") or "")
        rec: TimelineNode | None = None
        if target_eid:
            node = self.node(target_eid)
            if node is not None and self.is_visible_node(node):
                rec = node
        if rec is None:
            rec = self._last_visible_node_at_or_before(
                int(point.get("seq") or 0))
        if rec is None:
            raise KeyError(label)
        if rec.residual:
            user_node = self._last_visible_user_at_or_before(int(rec.seq))
            if user_node is None:
                raise KeyError(label)
            rec = self.previous_visible_before_seq(int(user_node.seq))
        return {
            "target_event_id": rec.event_id if rec is not None else None,
            "target_seq": rec.seq if rec is not None else 0,
            "head_event_id": head.event_id if head is not None else None,
            "head_seq": head.seq if head is not None else 0,
            "hash": str(point.get("hash") or ""),
        }


def record_turn_snapshot(checkpoint: dict, components, last_seq: int) -> None:
    """每轮对话结束后记录轮次快照（seq 坐标）。

    参数：
        checkpoint: 会话 checkpoint dict（`turns` 持久化于此）
        components: 运行组件（`.checkpoint` 为 SnapshotRepo 或 None）
        last_seq: 本轮结束时的**最后事件 seq**（快照坐标）
    """
    if components is None or components.checkpoint is None:
        return
    repo = components.checkpoint
    turns = checkpoint.setdefault("turns", [])
    if turns and int(turns[-1].get("seq") or 0) == int(last_seq):
        return  # 同一轮重复保存（auto-save 多次调用）不重复拍
    prev_hash = turns[-1]["hash"] if turns else checkpoint.get("baseline", "")
    cp_hash = repo.checkpoint(f"turn-{len(turns) + 1}")
    files: list[str] = []
    if cp_hash and prev_hash:
        files = repo.diff_files(prev_hash, cp_hash)  # 该轮真实变更（含删除）
    if cp_hash:
        turns.append({"seq": int(last_seq), "hash": cp_hash,
                      "files": list(files)})


def snapshot_recorder(components: Any) -> Callable[[dict, int], None]:
    """轮次快照回调（平台 persist/turn 注入——`(checkpoint, last_seq)`）。"""
    def _record(checkpoint: dict, last_seq: int) -> None:
        # 快照是辅助设施（文件回退），绝不阻断回合落盘——失败降级为可见告警。
        try:
            record_turn_snapshot(checkpoint, components, last_seq)
        except Exception as exc:
            import warnings
            warnings.warn(
                f"轮次快照失败（回合照常落盘；回退到该轮不可用）: {exc}",
                RuntimeWarning, stacklevel=2)
    return _record


def nearest_snapshot(checkpoint: dict, target_seq: int) -> str:
    """回退点之前最近的快照：轮次快照（turns）> 手动检查点（points）> 基线。

    坐标 = `seq`（`seq <= target_seq` 中最大者）。
    """
    snap = checkpoint.get("baseline", "")
    best_seq = -1
    for t in checkpoint.get("turns", []):
        seq = int(t.get("seq") or 0)
        if seq <= target_seq and seq >= best_seq:
            best_seq, snap = seq, t["hash"]
    for pc in checkpoint.get("points", []):
        seq = int(pc.get("seq") or 0)
        if seq <= target_seq and seq >= best_seq:
            best_seq, snap = seq, pc["hash"]
    return snap


def restorable_snapshot(checkpoint: dict, target_seq: int,
                        restore_hash: str | None = None) -> str:
    """目标点用于文件恢复的快照 hash（空 = 无可用快照）。

    与 `_apply_step` 同源：显式检查点 hash 优先，否则取 `target_seq` 之前
    最近的轮次/手动检查点/基线快照。预览与执行共用本函数，避免"预览说恢复、
    执行无快照可恢复"的口径分叉。
    """
    return restore_hash or nearest_snapshot(checkpoint, target_seq)


def read_seq_range(journal, lo_exclusive: int, hi_inclusive: int) -> list[dict]:
    """从事件日志按页读取 `(lo, hi]` 事件（不调用 load_events 全量）。

    只用于回退段预览/文件派生的**有界**读取；页大小 = 单页上限。
    """
    if journal is None or int(hi_inclusive) <= int(lo_exclusive):
        return []
    from deeparche.core.event_window import MAX_PAGE_LIMIT
    out: list[dict] = []
    cursor = int(lo_exclusive)
    hi = int(hi_inclusive)
    while True:
        page = journal.page_after(cursor, limit=MAX_PAGE_LIMIT)
        events = list(getattr(page, "events", ()) or ())
        if not events:
            break
        for rec in events:
            seq = int(rec.get("seq") or 0)
            if seq > hi:
                return out
            out.append(rec)
        cursor = int(events[-1].get("seq") or cursor)
        if not getattr(page, "has_after", False):
            break
    return out


def segment_files(checkpoint: dict, target_seq: int, head_seq: int,
                  events: Iterable[Any] | None = None, *,
                  journal=None) -> list[str]:
    """回退段 `(target_seq, head_seq]` 内轮的变更文件。

    权威来源 = 轮次快照 diff（含 shell 删除/重命名等参数提取不到的变更）；
    无快照记录时（未启用快照的旧轮）才回退到"事件派生消息"的文件提取。

    `journal` 存在时用展示页基线 + 段页投影提取（不读全量 payload）；
    否则对传入的 `events` 做展示投影（纯内存/测试路径）。
    """
    files: list[str] = []
    for t in checkpoint.get("turns", []):
        seq = int(t.get("seq") or 0)
        if int(target_seq) < seq <= int(head_seq):
            files.extend(t.get("files") or [])
    if files:
        return list(dict.fromkeys(files))
    from deeparche.product.orch.checkpoint import extract_changed_files
    from deeparche.product.orch.transcript_view import to_messages
    if journal is not None:
        from deeparche.orch.transcript import (
            DisplayPageBase, DisplayProjector, PAGE_BASE_KINDS)

        controls = list(journal.iter_events_by_kinds(
            PAGE_BASE_KINDS, after_seq=0, upto_seq=int(head_seq)))
        base = DisplayProjector.extend_page_base(
            DisplayPageBase(), controls,
            resolve_seqs=journal.seqs_by_ids,
            through_seq=int(head_seq))
        segment = read_seq_range(journal, target_seq, head_seq)
        if not segment:
            return []
        recs = DisplayProjector.project_page(
            segment, base, start_seq=int(segment[0].get("seq") or 0))
        return list(dict.fromkeys(extract_changed_files(to_messages(recs))))
    if events is None:
        return []
    # 无 journal 的纯内存路径：events 只来自当前 Context（有界窗口/显式
    # UNBOUNDED）；生产 journal 路径不走本分支（见上 `project_page`）。
    from deeparche.orch.transcript import DisplayProjector
    seqs = seq_map(events)
    recs = [r for r in DisplayProjector.project(events)
            if int(target_seq) < seqs.get(r.event_id, 0) <= int(head_seq)]
    files = extract_changed_files(to_messages(recs))
    return list(dict.fromkeys(files))


def _as_timeline(
        source: Iterable[Any] | TimelineIndex | IndexedTimeline
) -> TimelineIndex | IndexedTimeline:
    if isinstance(source, (TimelineIndex, IndexedTimeline)):
        return source
    return TimelineIndex.from_events(source)


def resolve_turn_targets(events: Iterable[Any] | TimelineIndex, n: int) -> list[dict]:
    """/revert n 的目标序列（从浅到深：丢最近 1 轮 → … → 丢最近 n 轮）。

    每项 = `{target_event_id, target_seq, branch_head_event_id, branch_head_seq}`：
    - `target_*`：该轮用户消息**前一条可见记录**（该消息及其后全部丢弃）；
    - `branch_head_*`：该步**之前**的视图头（= 上一步 target；
      第一步 = 当前视图最后一条记录）——undo 恢复到它。

    Phase 4a：目标解析走 `TimelineIndex`（流式坐标，不构造 Turn/全量展示记录）。
    """
    return _as_timeline(events).turn_targets(n)


def resolve_checkpoint_target(events: Iterable[Any] | TimelineIndex,
                              checkpoint: dict, label: str) -> dict:
    """/revert <label>：检查点 → 回退目标（event_id/seq 坐标）。

    归一化到完整轮次边界（Kilo：revert 粒度 = 用户消息）：检查点落在
    残轮（tool / 带 tool_calls 的 assistant）时，回退到该轮用户消息之前。

    返回 `{target_event_id, target_seq, head_event_id, head_seq, hash}`；
    异常 `KeyError`（无该 label）。
    """
    return _as_timeline(events).checkpoint_target(checkpoint, label)


def _apply_step(checkpoint: dict, repo: SnapshotRepo | None, *,
                target_event_id: str | None, target_seq: int,
                head_event_id: str | None, head_seq: int,
                events: Iterable[Any] | None = None,
                journal=None,
                scope: str = "both",
                restore_hash: str | None = None,
                messages: int = 0) -> RevertStep:
    """执行一步回退（文件回退 + 压栈）。

    - 文件段 = `(target_seq, head_seq]` 的轮次快照 diff；
    - `both` / `context-only`：条目记 target（对话回退）；
    - `files-only`：条目记**当前视图头**（对话不变，见模块 docstring）；
    - `restore_hash`（`/revert <label>`）：用检查点 hash 还原，而非最近快照。
    """
    from deeparche.core.invariants import invariant
    invariant(int(target_seq) <= int(head_seq),
              f"回退点越过视图头：target_seq={target_seq} head_seq={head_seq}",
              package="revert")
    files = segment_files(checkpoint, target_seq, head_seq, events,
                          journal=journal)
    pre_hash: str | None = None
    skipped: list[str] = []
    if scope != "context-only" and files and repo is not None:
        tgt = restorable_snapshot(checkpoint, target_seq, restore_hash)
        if tgt:
            pre_hash = repo.checkpoint("pre-revert")
            skipped = repo.revert(tgt, files).skipped
    if scope == "files-only":
        recorded_id, recorded_seq = head_event_id, head_seq
    else:
        recorded_id, recorded_seq = target_event_id, target_seq
    step = RevertStep(
        target_event_id=recorded_id, branch_head_event_id=head_event_id,
        target_seq=recorded_seq, branch_head_seq=head_seq,
        files=files, hash=pre_hash, scope=scope,
        messages=0 if scope == "files-only" else int(messages),
        skipped=skipped)
    checkpoint.setdefault("revert_stack", []).append(step.to_entry())
    return step


def revert_turns(events: Iterable[Any] | TimelineIndex, checkpoint: dict,
                 components, n: int, *, scope: str = "both",
                 segment_events: Iterable[Any] | None = None,
                 journal=None
                 ) -> tuple[list[RevertStep], list[str], str | None]:
    """执行 /revert n（每个单轮 = 一个栈条目）。

    Returns:
        (steps, all_files, final_target_event_id)
        `final_target_event_id` = 最终对话回退目标（`files-only` = None——
        对话不变）
    """
    timeline = _as_timeline(events)
    targets = timeline.turn_targets(n)
    fallback = (segment_events if segment_events is not None
                else (events if isinstance(events, (list, tuple)) else None))
    repo = components.checkpoint if components is not None else None
    steps: list[RevertStep] = []
    # 每步丢弃消息数（当前视图口径）：visible_after(target) 的相邻差；
    # files-only 不改上下文 ⇒ `_apply_step` 固定记 0。
    prev_seq = int(targets[0]["branch_head_seq"] or 0) if targets else 0
    for t in targets:
        messages = max(0, timeline.visible_after(t["target_seq"])
                       - timeline.visible_after(prev_seq))
        prev_seq = int(t["target_seq"] or 0)
        steps.append(_apply_step(
            checkpoint, repo,
            target_event_id=t["target_event_id"], target_seq=t["target_seq"],
            head_event_id=t["branch_head_event_id"],
            head_seq=t["branch_head_seq"], events=fallback,
            journal=journal, scope=scope, messages=messages))
    all_files = list(dict.fromkeys(f for s in steps for f in s.files))
    final = None if scope == "files-only" else steps[-1].target_event_id
    return steps, all_files, final


def revert_target(checkpoint: dict, components, *,
                  target_event_id: str | None, target_seq: int,
                  head_event_id: str | None, head_seq: int,
                  scope: str = "both", restore_hash: str | None = None,
                  messages: int = 0, journal=None,
                  segment_events: Iterable[Any] | None = None) -> RevertStep:
    """执行一次显式事件边界回退（文件 + 压栈；SessionBranchService 单源）。"""
    repo = components.checkpoint if components is not None else None
    return _apply_step(
        checkpoint, repo,
        target_event_id=target_event_id, target_seq=int(target_seq),
        head_event_id=head_event_id, head_seq=int(head_seq),
        events=segment_events, journal=journal, scope=scope,
        restore_hash=restore_hash, messages=int(messages))


def revert_checkpoint(events: Iterable[Any] | TimelineIndex, checkpoint: dict,
                      components, label: str, *, scope: str = "both",
                      segment_events: Iterable[Any] | None = None,
                      journal=None) -> RevertStep:
    """执行 /revert <label>：单步回退（文件 + 压栈）。"""
    timeline = _as_timeline(events)
    resolved = timeline.checkpoint_target(checkpoint, label)
    messages = timeline.visible_after(resolved["target_seq"])
    repo = components.checkpoint if components is not None else None
    from deeparche.core.invariants import invariant
    stack = checkpoint.get("revert_stack", [])
    invariant(not stack or resolved["target_seq"] <= int(stack[-1].get("target_seq") or 0)
              or scope == "files-only",
              "回退栈视图扩张", package="revert")
    fallback = (segment_events if segment_events is not None
                else (events if isinstance(events, (list, tuple)) else None))
    return _apply_step(
        checkpoint, repo,
        target_event_id=resolved["target_event_id"], target_seq=resolved["target_seq"],
        head_event_id=resolved["head_event_id"], head_seq=resolved["head_seq"],
        events=fallback, journal=journal, scope=scope,
        restore_hash=resolved["hash"] or None, messages=messages)


def undo_head(checkpoint: dict, n: int) -> tuple[str | None, int | None]:
    """`/revert undo n` 的目标视图头（**不弹栈**，用于分支上下文预检）。

    返回 `(event_id, seq)`；空栈 = `(None, None)`。与 `undo()` 的返回值同源：
    剩余栈仍有时取剩余栈顶的 `target_*`；全部弹空时取最早一步的
    `branch_head_*`。
    """
    stack = checkpoint.get("revert_stack", [])
    if not stack:
        return None, None
    n = min(max(1, int(n)), len(stack))
    if n < len(stack):
        entry = stack[-n - 1]
        return (entry.get("target_event_id"),
                int(entry.get("target_seq") or 0))
    first = stack[0]
    return (first.get("branch_head_event_id"),
            int(first.get("branch_head_seq") or 0))


def undo(checkpoint: dict, components, n: int
         ) -> tuple[str | None, list[str]]:
    """执行 /revert undo n：撤销最近 n 次回滚（文件逐级恢复 + 弹栈）。

    Returns:
        (head_event_id, restored_files)：`head_event_id` = 撤销后的视图头
        （None = 空视图；调用方按它 `apply_revert(head)`）。
    """
    repo = components.checkpoint if components is not None else None
    stack = checkpoint.get("revert_stack", [])
    if not stack:
        return None, []
    n = min(n, len(stack))
    head_id, _head_seq = undo_head(checkpoint, n)
    restored: list[str] = []
    for _ in range(n):
        entry = stack.pop()
        scope = str(entry.get("scope") or "")
        # 栈条目自证 scope：context-only 不恢复文件；both/files-only 恢复。
        if (scope in ("both", "files-only")
                and entry.get("hash") and entry.get("files")
                and repo is not None):
            result = repo.revert(entry["hash"], entry["files"])
            restored.extend(result.restored + result.deleted)
    return head_id, restored


def finalize(checkpoint: dict) -> bool:
    """发新消息永久化（对齐 Kilo："send a new message to make this permanent"）。

    只做两件事：清回退栈 + 丢弃早于最早回退点的轮次快照（其文件基线已失效）。
    **不物理截断任何消息**（事件是唯一可见性权威）。

    Returns:
        是否发生过永久化（False = 栈本来就是空的）。
    """
    stack = checkpoint.get("revert_stack", [])
    if not stack:
        return False
    earliest = min(int(e.get("target_seq") or 0) for e in stack)
    checkpoint["revert_stack"] = []
    turns = checkpoint.get("turns", [])
    checkpoint["turns"] = [t for t in turns
                           if int(t.get("seq") or 0) <= earliest]
    return True


__all__ = [
    "REVERT_SCOPES", "RevertStep", "TimelineNode", "TimelineIndex",
    "TimelineVisibility", "timeline_control_action",
    "timeline_event_view", "timeline_node_for_event",
    "timeline_node_from_fields",
    "record_turn_snapshot", "snapshot_recorder",
    "nearest_snapshot", "restorable_snapshot", "segment_files",
    "read_seq_range", "seq_map",
    "resolve_turn_targets", "resolve_checkpoint_target",
    "revert_turns", "revert_checkpoint", "revert_target",
    "undo", "undo_head", "finalize",
]
