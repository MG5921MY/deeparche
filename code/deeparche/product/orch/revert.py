"""回滚/撤销引擎——**event_id / seq 单坐标**（0.44.4 T4）。

设计对齐 Kilo SessionRevert（PLAN-000500：turn delta 事务化）：
- 软回退：revert 只"隐藏"（单条 `sys_branch`），发新消息才永久化（finalize）；
- 栈式：每个栈条目 = 一个单轮（`/revert both n` = n 条），`/revert undo n` 逐轮恢复；
- 轮次快照：**每轮开始 + 结束各记录一次完整树**（`turns` 条目含
  `start`/`end`/`files`/`status`）；文件回退只用该轮
  `start` 与 `end` 的 **turn delta**，不 checkout 完整树、不跨轮合并；
- 快照缺口/gap/空 hash = 文件回退**可见失败**（0 兼容；不做 nearest
  fallback、不从消息事件派生文件清单）。

**坐标（T4 2026-10-31 / PLAN-000500）**
一切以 EventLog 的 `event_id` / `seq` 为准：
- `target_event_id` / `target_seq`：回退点（回到该事件**之前**——该事件及其后丢弃）；
- `branch_head_event_id` / `branch_head_seq`：回退**之前**的视图头（undo 恢复到它）；
- 轮次快照 `turns` = `{seq, start, end, files, status[, error]}`；
  命名检查点 `points` = `{label, hash, seq, event_id}`；
- 栈条目 = `{schema, target_*, branch_head_*, files, hash, scope, messages, skipped}`
  （`schema` 必须是当前值；`messages` = 该步丢弃的可见消息数；files-only 恒 0）；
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

#: 栈条目 schema（0 兼容：旧条目缺本字段 ⇒ undo 可见失败，不做 legacy）。
REVERT_STACK_SCHEMA = 2

#: checkpoint 中的事务 journal 字段（文件变更前持久化；resume/open 恢复）。
REVERT_JOURNAL_FIELD = "revert_journal"

#: checkpoint 中的“本轮开始快照”暂存字段（回合结束由记录器消费）。
TURN_PENDING_FIELD = "turn_snapshot_pending"

#: 轮次快照状态。
TURN_STATUS_COMPLETE = "complete"
TURN_STATUS_GAP = "gap"


class RevertGapError(ValueError):
    """轮次快照缺口 / 空 hash / 旧 schema —— 文件回退不可用（可见失败）。"""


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
        return {"schema": REVERT_STACK_SCHEMA,
                "target_event_id": self.target_event_id,
                "branch_head_event_id": self.branch_head_event_id,
                "target_seq": self.target_seq,
                "branch_head_seq": self.branch_head_seq,
                "files": list(self.files), "hash": self.hash,
                "scope": self.scope, "messages": self.messages,
                "skipped": list(self.skipped)}


@dataclass(frozen=True)
class TurnSnapshot:
    """一个单轮的 start/end 完整树坐标 + 该轮 turn delta 文件。"""

    seq: int
    start: str
    end: str
    files: tuple[str, ...]
    status: str
    error: str = ""


@dataclass(frozen=True)
class RestoreGroup:
    """同一恢复目标 hash 的一组文件（turn delta / checkpoint hash）。"""

    hash: str
    files: tuple[str, ...]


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


def _turn_entry_snapshot(entry: dict) -> TurnSnapshot:
    """把 checkpoint 的 turns 条目归一为 TurnSnapshot（旧条目 = gap）。"""
    seq = int(entry.get("seq") or 0)
    status = str(entry.get("status") or "")
    start = str(entry.get("start") or "")
    end = str(entry.get("end") or "")
    files = [str(f) for f in (entry.get("files") or []) if str(f)]
    error = str(entry.get("error") or "")
    if status != TURN_STATUS_COMPLETE or not start or not end:
        if not error:
            if not status:
                error = ("旧轮次快照缺少 start/end/status"
                         "（0 兼容：视为 gap，文件回退不可用）")
            else:
                error = "轮次快照不完整（缺 start/end）"
        return TurnSnapshot(seq=seq, start=start, end=end, files=(),
                            status=TURN_STATUS_GAP, error=error)
    return TurnSnapshot(seq=seq, start=start, end=end,
                        files=tuple(dict.fromkeys(files)),
                        status=TURN_STATUS_COMPLETE)


def turn_snapshots(checkpoint: dict, target_seq: int,
                   head_seq: int) -> list[TurnSnapshot]:
    """区间 `(target_seq, head_seq]` 内的全部轮次快照（含 gap）。"""
    out: list[TurnSnapshot] = []
    for entry in checkpoint.get("turns") or []:
        try:
            seq = int(entry.get("seq") or 0)
        except (TypeError, ValueError):
            continue
        if int(target_seq) < seq <= int(head_seq):
            out.append(_turn_entry_snapshot(entry))
    return out


def segment_files(checkpoint: dict, target_seq: int, head_seq: int) -> list[str]:
    """回退段内**完整轮次**的 turn delta 文件（不含 gap；不做事件派生）。"""
    files: list[str] = []
    for snap in turn_snapshots(checkpoint, target_seq, head_seq):
        if snap.status == TURN_STATUS_COMPLETE:
            files.extend(snap.files)
    return list(dict.fromkeys(files))


def segment_gap(checkpoint: dict, target_seq: int, head_seq: int) -> str:
    """回退段存在快照缺口时返回可见错误文本（否则空串）。"""
    gaps = [s for s in turn_snapshots(checkpoint, target_seq, head_seq)
            if s.status != TURN_STATUS_COMPLETE]
    if not gaps:
        return ""
    seqs = ", ".join(str(s.seq) for s in gaps[:5])
    more = "" if len(gaps) <= 5 else f" 等 {len(gaps)} 轮"
    return (f"回退范围内存在轮次快照缺口（gap：seq {seqs}{more}）——"
            "不能按 turn delta 精确恢复文件；可用 context 仅回退对话")


def _seal_pending_gap(checkpoint: dict, next_seq: int | None = None) -> bool:
    """未完成的 start（进程中断/无 end）→ 记为 gap，绝不与下一轮合并。

    Returns: 是否有 checkpoint 变更需要落盘（pending 被消费即视为变更）。
    """
    pending = checkpoint.get(TURN_PENDING_FIELD)
    if not isinstance(pending, dict):
        return False
    checkpoint.pop(TURN_PENDING_FIELD, None)
    turns = checkpoint.setdefault("turns", [])
    last = max((int(t.get("seq") or 0) for t in turns), default=0)
    begin = int(pending.get("seq") or 0)
    seq = begin if begin > last else int(next_seq or 0) - 1
    if seq <= last:
        return True  # pending 已消费——磁盘状态仍需同步（清 pending）
    turns.append({"seq": seq, "start": "", "end": "", "files": [],
                  "status": TURN_STATUS_GAP,
                  "error": "上一轮未完成（进程中断/无 end 快照）"})
    return True


def recover_turn_pending(checkpoint: dict) -> bool:
    """resume/open：把遗留的“本轮开始快照”钉成 gap（不补造 end）。

    Returns: True = pending 被消费并（可能）写入 gap——调用方**必须落盘**。
    """
    return _seal_pending_gap(checkpoint)


def begin_turn_snapshot(checkpoint: dict, components, last_seq: int) -> None:
    """回合开始：记录 start 完整树（在文件变更之前；失败保留 gap 标记）。

    与 `record_turn_snapshot` 成对使用：start 在消费前（`run_turn`/
    子代理 `_drive`），end 在落盘前（`persist_turn` 的 snapshot 回调）。
    """
    repo = getattr(components, "checkpoint", None) if components is not None else None
    if repo is None:
        return
    _seal_pending_gap(checkpoint, last_seq)
    start = ""
    error = ""
    try:
        start = str(repo.checkpoint("turn-start") or "")
    except Exception as exc:                     # noqa: BLE001 —— gap 可见
        error = f"轮次开始快照失败: {exc}"
    if not start and not error:
        error = "轮次开始快照不可用（空 hash）"
    checkpoint[TURN_PENDING_FIELD] = {
        "start": start, "seq": int(last_seq), "error": error}


def snapshot_begin(components: Any) -> Callable[[dict, int], None]:
    """回合开始快照回调（平台 `run_turn` 注入——`(checkpoint, seq)`）。"""
    def _begin(checkpoint: dict, last_seq: int) -> None:
        try:
            begin_turn_snapshot(checkpoint, components, last_seq)
        except Exception as exc:                 # noqa: BLE001
            import warnings
            warnings.warn(
                f"轮次开始快照失败（本轮将记为 gap；可用 context 回退）: {exc}",
                RuntimeWarning, stacklevel=2)
    return _begin


def record_turn_snapshot(checkpoint: dict, components, last_seq: int) -> None:
    """每轮对话结束后记录轮次快照（start → end 的 turn delta 单源）。

    参数：
        checkpoint: 会话 checkpoint dict（`turns` 持久化于此）
        components: 运行组件（`.checkpoint` 为 SnapshotRepo 或 None）
        last_seq: 轮次区间坐标——当前 schema 为**本轮 user 事件 seq**
            （`turn_targets` / event fork boundary 以用户前可见边界为
            `target_seq`，`(target_seq, head]` 必须命中本轮 user 事件，
            而非回合末含 `sys_turn_meta` 等控制事件的 seq）

    失败（无 start / end 空 / diff 异常）→ 记录 `status=gap`（文件回退不可用）。
    """
    if components is None or getattr(components, "checkpoint", None) is None:
        return
    repo = components.checkpoint
    turns = checkpoint.setdefault("turns", [])
    if turns and int(turns[-1].get("seq") or 0) == int(last_seq):
        checkpoint.pop(TURN_PENDING_FIELD, None)  # 同一轮重复保存：不重复拍
        return
    pending = checkpoint.pop(TURN_PENDING_FIELD, None)
    start = ""
    error = ""
    if not isinstance(pending, dict):
        error = "缺少轮次开始快照（snapshot_begin 未执行或中断）"
    else:
        start = str(pending.get("start") or "")
        error = str(pending.get("error") or "")
        if not start and not error:
            error = "轮次开始快照不可用（空 hash）"
    end = ""
    files: list[str] = []
    if not error:
        try:
            end = str(repo.checkpoint(f"turn-{len(turns) + 1}") or "")
        except Exception as exc:                 # noqa: BLE001
            error = f"轮次结束快照失败: {exc}"
        if not end and not error:
            error = "轮次结束快照不可用（空 hash）"
    if not error:
        try:
            files = list(repo.diff_files(start, end) or [])
        except Exception as exc:                 # noqa: BLE001
            error = f"轮次快照 diff 失败: {exc}"
    entry: dict[str, Any] = {
        "seq": int(last_seq), "start": start, "end": end,
        "files": list(files),
        "status": TURN_STATUS_GAP if error else TURN_STATUS_COMPLETE,
    }
    if error:
        entry["error"] = error
    turns.append(entry)


def snapshot_recorder(components: Any) -> Callable[[dict, int], None]:
    """轮次结束快照回调（平台 persist/turn 注入——`(checkpoint, last_seq)`）。"""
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


def restore_groups(checkpoint: dict, *, target_seq: int, head_seq: int,
                   restore_hash: str | None = None) -> list[RestoreGroup]:
    """回退段需要的文件恢复组（gap/空 hash → RevertGapError，禁止 fallback）。

    - checkpoint（`restore_hash is not None`）：目标 hash + 段内 complete
      turns 的文件并集；
    - turn/event：每个文件恢复到**最早出现它的 complete turn 的 start**。
    """
    gap = segment_gap(checkpoint, target_seq, head_seq)
    if restore_hash is not None:
        if gap:
            raise RevertGapError(gap)
        if not restore_hash:
            raise RevertGapError("检查点无可用文件快照（hash 为空）")
        files = segment_files(checkpoint, target_seq, head_seq)
        return ([RestoreGroup(restore_hash, tuple(files))] if files else [])
    if gap:
        raise RevertGapError(gap)
    first_start: dict[str, str] = {}
    order: list[str] = []
    for snap in turn_snapshots(checkpoint, target_seq, head_seq):
        if snap.status != TURN_STATUS_COMPLETE:
            continue
        for path in snap.files:
            if path not in first_start:
                first_start[path] = snap.start
                order.append(path)
    grouped: dict[str, list[str]] = {}
    for path in order:
        grouped.setdefault(first_start[path], []).append(path)
    return [RestoreGroup(h, tuple(fs)) for h, fs in grouped.items()]


def file_restore_status(checkpoint: dict, *, target_seq: int, head_seq: int,
                        restore_hash: str | None) -> tuple[bool, str]:
    """预览用：目标点是否具备文件恢复能力 + 不可用原因。"""
    gap = segment_gap(checkpoint, target_seq, head_seq)
    if restore_hash is not None:
        if gap:
            return False, gap
        if not restore_hash:
            return False, "检查点无可用文件快照（hash 为空）"
        return bool(segment_files(checkpoint, target_seq, head_seq)), ""
    snaps = turn_snapshots(checkpoint, target_seq, head_seq)
    if gap:
        return False, gap
    if not snaps:
        return False, "目标范围无轮次快照记录（文件恢复不可用）"
    return any(s.files for s in snaps), ""


def _utc_ts() -> str:
    import datetime
    return datetime.datetime.now(datetime.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def new_revert_journal(*, kind: str, scope: str,
                       target_event_id: str | None = None,
                       target_seq: int = 0,
                       branch_head_event_id: str | None = None,
                       branch_head_seq: int = 0,
                       created_seq: int = 0) -> dict:
    """新建回退事务 journal（写文件前持久化；resume/open 依据 state 恢复）。"""
    import uuid
    return {
        "op_id": f"rvop-{uuid.uuid4().hex[:12]}",
        "kind": kind,                 # revert | undo
        "scope": scope,
        "state": "prepared",         # prepared | committed | recovery_required
        "op_pre_hash": "",           # 事务前完整树（补偿恢复用）
        "files": [],                 # 事务触碰文件并集（补偿恢复用）
        "entries": [],               # 完成后应进入 revert_stack 的条目
        "target_event_id": target_event_id,
        "target_seq": int(target_seq),
        "branch_head_event_id": branch_head_event_id,
        "branch_head_seq": int(branch_head_seq),
        "created_seq": int(created_seq),
        "created_at": _utc_ts(),
        "error": "",
    }


def _entry_sig(entry: dict) -> tuple:
    return (
        str(entry.get("target_event_id") or ""),
        int(entry.get("target_seq") or 0),
        str(entry.get("branch_head_event_id") or ""),
        int(entry.get("branch_head_seq") or 0),
        tuple(sorted(str(f) for f in (entry.get("files") or []))),
        str(entry.get("scope") or ""),
        str(entry.get("hash") or ""),
    )


def _journal_branch_seen(journal: dict, events: Iterable[Any]) -> bool:
    """journal 创建后是否已写入匹配的 `sys_branch`（context 已提交的证据）。"""
    created = int(journal.get("created_seq") or 0)
    target = journal.get("target_event_id")
    reason = "undo" if str(journal.get("kind") or "") == "undo" else "revert"
    for ev in events or ():
        _eid, seq, kind, payload = timeline_event_view(ev)
        if kind != KIND_BRANCH or int(seq) <= created:
            continue
        body = payload if isinstance(payload, Mapping) else {}
        if str(body.get("reason") or "") != reason:
            continue
        got = body.get("target_event_id")
        if target is None:
            if got is None:
                return True
        elif str(got or "") == str(target):
            return True
    return False


def recover_session_revert_state(checkpoint: Any, components: Any,
                                 events: Iterable[Any] | None = None) -> dict:
    """resume/open 单一恢复入口：pending 封口 gap + revert_journal 恢复/补偿。

    与 ProductRuntime `_on_loaded_session_restore` 及 CLI `cmd_resume`
    同源；任一变更（pending 被消费或 journal 恢复/清理）都返回
    `needs_save=True`，调用方必须落盘；失败返回非空 `error`（fail-visible）。
    """
    if not isinstance(checkpoint, dict):
        return {"recovered": False, "needs_save": False,
                "completed": False, "error": ""}
    pending_dirty = recover_turn_pending(checkpoint)
    result = recover_checkpoint_journal(
        checkpoint, components, events or ())
    result["needs_save"] = bool(pending_dirty or result.get("needs_save"))
    return result


def recover_checkpoint_journal(checkpoint: dict, components: Any,
                               events: Iterable[Any] | None) -> dict:
    """resume/open 或下一次命令前：完成/补偿未决回退事务。

    Returns: `{recovered, needs_save, completed, error}`。
    - committed → 清 journal（不误恢复）；
    - context 已提交（事件匹配）→ 补写/移除栈条目并清 journal；
    - 未提交 → 文件恢复 op_pre_hash、回滚部分栈条目并清 journal；
    - 恢复失败 → journal 保留为 recovery_required，error 非空（阻止新写入）。
    """
    journal = checkpoint.get(REVERT_JOURNAL_FIELD)
    if not isinstance(journal, dict):
        return {"recovered": False, "needs_save": False,
                "completed": False, "error": ""}
    state = str(journal.get("state") or "prepared")
    if state == "committed":
        checkpoint.pop(REVERT_JOURNAL_FIELD, None)
        return {"recovered": True, "needs_save": True,
                "completed": True, "error": ""}
    if state == "recovery_required":
        return {"recovered": True, "needs_save": False, "completed": False,
                "error": str(journal.get("error") or "回退事务恢复失败")}
    repo = getattr(components, "checkpoint", None) if components is not None else None
    entries = [e for e in (journal.get("entries") or []) if isinstance(e, dict)]
    try:
        if _journal_branch_seen(journal, events or ()):
            stack = checkpoint.setdefault("revert_stack", [])
            if str(journal.get("kind") or "") == "undo":
                doomed = {_entry_sig(e) for e in entries}
                checkpoint["revert_stack"] = [
                    e for e in stack if _entry_sig(e) not in doomed]
            else:
                known = {_entry_sig(e) for e in stack}
                for entry in entries:
                    if _entry_sig(entry) not in known:
                        stack.append(dict(entry))
            checkpoint.pop(REVERT_JOURNAL_FIELD, None)
            return {"recovered": True, "needs_save": True,
                    "completed": True, "error": ""}
        # 未提交：把工作区补偿回事务前状态（只动本事务触碰的文件）。
        pre = str(journal.get("op_pre_hash") or "")
        files = list(dict.fromkeys(
            str(f) for f in (journal.get("files") or []) if str(f)))
        if repo is not None and pre and files:
            result = repo.revert(pre, files)
            if result.failed:
                raise RuntimeError(
                    "补偿文件恢复失败: " + ", ".join(result.failed[:5]))
        if str(journal.get("kind") or "") != "undo":
            doomed = {_entry_sig(e) for e in entries}
            checkpoint["revert_stack"] = [
                e for e in checkpoint.get("revert_stack", [])
                if _entry_sig(e) not in doomed]
        checkpoint.pop(REVERT_JOURNAL_FIELD, None)
        return {"recovered": True, "needs_save": True,
                "completed": False, "error": ""}
    except Exception as exc:                     # noqa: BLE001 —— fail-visible
        journal["state"] = "recovery_required"
        journal["error"] = f"回退事务恢复失败: {exc}"
        checkpoint[REVERT_JOURNAL_FIELD] = journal
        return {"recovered": True, "needs_save": True, "completed": False,
                "error": str(journal["error"])}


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


def _txn_abort(checkpoint: dict, repo: SnapshotRepo | None, txn: dict,
               persist: Callable[[], None] | None, message: str) -> None:
    """事务失败：补偿文件到 op_pre_hash，回滚已压栈条目，清/保留 journal。"""
    error = message
    pre = str(txn.get("op_pre_hash") or "")
    files = list(dict.fromkeys(
        str(f) for f in (txn.get("files") or []) if str(f)))
    failed = False
    if repo is not None and pre and files:
        try:
            result = repo.revert(pre, files)
            if result.failed:
                failed = True
                error += "；补偿失败: " + ", ".join(result.failed[:5])
        except Exception as exc:                 # noqa: BLE001
            failed = True
            error += f"；补偿异常: {exc}"
    if failed:
        txn["state"] = "recovery_required"
        txn["error"] = error
        checkpoint[REVERT_JOURNAL_FIELD] = txn
        if persist is not None:
            try:
                persist()
            except Exception:                    # noqa: BLE001
                pass
        raise RevertGapError(error)
    doomed = {_entry_sig(e) for e in (txn.get("entries") or [])
              if isinstance(e, dict)}
    checkpoint["revert_stack"] = [
        e for e in checkpoint.get("revert_stack", [])
        if _entry_sig(e) not in doomed]
    checkpoint.pop(REVERT_JOURNAL_FIELD, None)
    if persist is not None:
        try:
            persist()
        except Exception:                        # noqa: BLE001 —— 盘上 journal 兜底
            pass
    raise RevertGapError(error)


def _apply_step(checkpoint: dict, repo: SnapshotRepo | None, *,
                target_event_id: str | None, target_seq: int,
                head_event_id: str | None, head_seq: int,
                scope: str = "both",
                restore_hash: str | None = None,
                messages: int = 0,
                txn: dict | None = None,
                persist: Callable[[], None] | None = None) -> RevertStep:
    """执行一步回退（turn delta 文件回退 + 压栈）。

    - 文件段 = `(target_seq, head_seq]` 的 complete turns；gap/空 hash 抛
      `RevertGapError`（无 fallback）；
    - `both` / `context-only`：条目记 target（对话回退）；
    - `files-only`：条目记**当前视图头**（对话不变，见模块 docstring）；
    - `restore_hash`（`/revert <label>`）：用检查点 hash 还原（**只**还原
      files 并集；空 hash 可见失败）；
    - `txn` + `persist`：文件变更前先持久化 journal，失败补偿（R4）。
    """
    from deeparche.core.invariants import invariant
    invariant(int(target_seq) <= int(head_seq),
              f"回退点越过视图头：target_seq={target_seq} head_seq={head_seq}",
              package="revert")
    files = segment_files(checkpoint, target_seq, head_seq)
    groups: list[RestoreGroup] = []
    if scope != "context-only":
        try:
            groups = restore_groups(checkpoint, target_seq=target_seq,
                                    head_seq=head_seq,
                                    restore_hash=restore_hash)
        except RevertGapError:
            if scope in ("both", "files-only"):
                raise
            raise
    pre_hash: str | None = None
    skipped: list[str] = []
    if scope == "files-only":
        recorded_id, recorded_seq = head_event_id, head_seq
    else:
        recorded_id, recorded_seq = target_event_id, target_seq
    step = RevertStep(
        target_event_id=recorded_id, branch_head_event_id=head_event_id,
        target_seq=recorded_seq, branch_head_seq=head_seq,
        files=files, hash=None, scope=scope,
        messages=0 if scope == "files-only" else int(messages),
        skipped=skipped)
    if groups and repo is not None:
        if txn is not None:
            if persist is None:
                raise ValueError("事务 journal 需要 persist 回调")
            try:
                pre_hash = str(repo.checkpoint("pre-revert") or "")
            except Exception as exc:             # noqa: BLE001
                raise RevertGapError(f"pre-revert 快照失败: {exc}") from exc
            if not pre_hash:
                raise RevertGapError("pre-revert 快照不可用（空 hash）")
            txn["op_pre_hash"] = str(txn.get("op_pre_hash") or pre_hash)
            txn_files = list(txn.get("files") or [])
            for path in files:
                if path not in txn_files:
                    txn_files.append(path)
            txn["files"] = txn_files
            step.hash = pre_hash
            txn.setdefault("entries", []).append(step.to_entry())
            checkpoint[REVERT_JOURNAL_FIELD] = txn
            try:
                persist()
            except Exception as exc:             # noqa: BLE001
                checkpoint.pop(REVERT_JOURNAL_FIELD, None)
                raise RevertGapError(
                    f"回退 journal 持久化失败（未改文件）: {exc}") from exc
            try:
                for group in groups:
                    result = repo.revert(group.hash, list(group.files))
                    skipped.extend(result.skipped)
                    if result.failed:
                        raise RevertGapError(
                            "文件恢复失败: " + ", ".join(result.failed[:5]))
            except Exception as exc:             # noqa: BLE001
                _txn_abort(checkpoint, repo, txn, persist, str(exc))
                raise
        else:
            pre_hash = str(repo.checkpoint("pre-revert") or "") or None
            for group in groups:
                result = repo.revert(group.hash, list(group.files))
                skipped.extend(result.skipped)
            step.hash = pre_hash
    elif txn is not None and persist is not None:
        # 无文件变更的 both/context-only：journal 仍需覆盖 context + save。
        txn.setdefault("entries", []).append(step.to_entry())
        checkpoint[REVERT_JOURNAL_FIELD] = txn
        try:
            persist()
        except Exception as exc:                 # noqa: BLE001
            checkpoint.pop(REVERT_JOURNAL_FIELD, None)
            raise RevertGapError(
                f"回退 journal 持久化失败（未改状态）: {exc}") from exc
    step.skipped = skipped
    checkpoint.setdefault("revert_stack", []).append(step.to_entry())
    return step


def revert_turns(events: Iterable[Any] | TimelineIndex, checkpoint: dict,
                 components, n: int, *, scope: str = "both",
                 txn: dict | None = None,
                 persist: Callable[[], None] | None = None
                 ) -> tuple[list[RevertStep], list[str], str | None]:
    """执行 /revert n（每个单轮 = 一个栈条目）。

    Returns:
        (steps, all_files, final_target_event_id)
        `final_target_event_id` = 最终对话回退目标（`files-only` = None——
        对话不变）
    """
    timeline = _as_timeline(events)
    targets = timeline.turn_targets(n)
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
            head_seq=t["branch_head_seq"], scope=scope, messages=messages,
            txn=txn, persist=persist))
    all_files = list(dict.fromkeys(f for s in steps for f in s.files))
    final = None if scope == "files-only" else steps[-1].target_event_id
    return steps, all_files, final


def revert_target(checkpoint: dict, components, *,
                  target_event_id: str | None, target_seq: int,
                  head_event_id: str | None, head_seq: int,
                  scope: str = "both", restore_hash: str | None = None,
                  messages: int = 0,
                  txn: dict | None = None,
                  persist: Callable[[], None] | None = None) -> RevertStep:
    """执行一次显式事件边界回退（文件 + 压栈；SessionBranchService 单源）。"""
    repo = components.checkpoint if components is not None else None
    return _apply_step(
        checkpoint, repo,
        target_event_id=target_event_id, target_seq=int(target_seq),
        head_event_id=head_event_id, head_seq=int(head_seq),
        scope=scope, restore_hash=restore_hash, messages=int(messages),
        txn=txn, persist=persist)


def revert_checkpoint(events: Iterable[Any] | TimelineIndex, checkpoint: dict,
                      components, label: str, *, scope: str = "both",
                      txn: dict | None = None,
                      persist: Callable[[], None] | None = None) -> RevertStep:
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
    return _apply_step(
        checkpoint, repo,
        target_event_id=resolved["target_event_id"], target_seq=resolved["target_seq"],
        head_event_id=resolved["head_event_id"], head_seq=resolved["head_seq"],
        scope=scope, restore_hash=resolved["hash"], messages=messages,
        txn=txn, persist=persist)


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


def undo_entry_error(entry: dict) -> str:
    """undo 条目校验：只接受当前 schema/scope（旧 stack fail-visible）。"""
    if int(entry.get("schema") or 0) != REVERT_STACK_SCHEMA:
        return ("回退栈条目缺少当前 schema（旧会话）——"
                "0 兼容：不可 undo（无 legacy 路径）")
    scope = str(entry.get("scope") or "")
    if scope not in REVERT_SCOPES:
        return f"回退栈条目 scope 非法: {scope!r}"
    if scope in ("both", "files-only"):
        if entry.get("hash") and not entry.get("files"):
            return "回退栈条目文件记录缺失（hash 存在但 files 为空）"
    return ""


def undo(checkpoint: dict, components, n: int
         ) -> tuple[str | None, list[str]]:
    """执行 /revert undo n：撤销最近 n 次回滚（文件逐级恢复 + 弹栈）。

    旧 schema 条目 ⇒ `ValueError`（0 兼容 fail-visible，不做 legacy undo）。
    """
    repo = components.checkpoint if components is not None else None
    stack = checkpoint.get("revert_stack", [])
    if not stack:
        return None, []
    n = min(n, len(stack))
    head_id, _head_seq = undo_head(checkpoint, n)
    for entry in stack[-n:]:
        error = undo_entry_error(entry)
        if error:
            raise ValueError(error)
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
    "REVERT_SCOPES", "REVERT_STACK_SCHEMA", "REVERT_JOURNAL_FIELD",
    "TURN_PENDING_FIELD", "TURN_STATUS_COMPLETE", "TURN_STATUS_GAP",
    "recover_session_revert_state",
    "RevertGapError", "RevertStep", "TurnSnapshot", "RestoreGroup",
    "TimelineNode", "TimelineIndex",
    "TimelineVisibility", "timeline_control_action",
    "timeline_event_view", "timeline_node_for_event",
    "timeline_node_from_fields",
    "begin_turn_snapshot", "snapshot_begin", "record_turn_snapshot",
    "snapshot_recorder", "recover_turn_pending",
    "turn_snapshots", "segment_gap", "segment_files",
    "restore_groups", "file_restore_status",
    "new_revert_journal", "recover_checkpoint_journal", "undo_entry_error",
    "resolve_turn_targets", "resolve_checkpoint_target",
    "revert_turns", "revert_checkpoint", "revert_target",
    "undo", "undo_head", "finalize",
]
