"""会话时间线分支领域服务（唯一 fork/revert/undo 语义入口）。

设计（PLAN-000399 / PROP-000095）：

- **单坐标**：一切以 EventLog 的 `event_id` / `seq` 为准；不读
  `messages_log` / `view_count` 反推坐标。
- **fork**：只复制对话（事件前缀），不操作工作区文件；不提供
  files/after/include-target。
- **revert**：scope = context / both / files；文件恢复沿用
  `SnapshotRepo` / `revert_stack`（`product.orch.revert` 引擎）。
- **undo**：撤销已有 revert；空栈 no-op / `performed=False`。
- **唯一目标**：event/fork target 只接受 **user turn start**；
  assistant/tool/control 不是独立坐标（fail-visible `target_not_user_turn`，
  不静默映射）。checkpoint 是保存点，保持独立语义。
- **target 顺序**：会话激活 → 存在 → 可见 → user turn start；错误 code：
  `target_not_found` / `target_not_visible` / `target_not_user_turn`。

服务消费一个“命令上下文同形”的 host（字段访问）：

    context / loop / session / components / session_mgr
    current_session_id / messages_log / scope / work_dir
    cost_tracker（可选）

命令面（`/sessions fork|revert`）与产品 API 都只调用本服务，
不各自实现切点/回退语义。
"""

from __future__ import annotations

import copy
import uuid
from dataclasses import dataclass, field
from typing import Any, Iterable

from deeparche.product.orch.revert import (
    TimelineIndex,
    resolve_checkpoint_target,
    restorable_snapshot,
    revert_checkpoint,
    revert_target,
    revert_turns,
    segment_files,
    undo as engine_undo,
    undo_head as engine_undo_head,
)

#: CLI/API scope → 引擎持久化 scope（栈条目沿用引擎名）。
SCOPE_TO_ENGINE = {"context": "context-only",
                   "both": "both",
                   "files": "files-only"}
ENGINE_TO_SCOPE = {v: k for k, v in SCOPE_TO_ENGINE.items()}
BRANCH_SCOPES = ("context", "both", "files")


class BranchError(RuntimeError):
    """分支服务错误基类。"""


class BranchSessionInactive(BranchError):
    """会话尚未激活（无 EventJournal）——不属于 target 解析错误。"""


class BranchForkNotSettled(BranchError):
    """fork event 的前缀不是可继续的 settled 前缀（半闭合工具调用）。"""

    code = "prefix_not_settled"


class BranchCheckpointNotCuttable(BranchError):
    """checkpoint 缺少可判定坐标，不能安全裁切到 prefix 边界。"""

    code = "checkpoint_not_cuttable"


class BranchPlanStale(BranchError):
    """plan 捕获的视图/头已变化（stale_view_epoch）。"""

    code = "stale_view_epoch"


class BranchRevertFailed(ValueError):
    """回退目标可解析但不可执行（如 files-only 无可用快照）。"""

    code = "revert_failed"


class BranchTargetError(ValueError):
    """事件目标解析错误基类（稳定 code + target_event_id）。"""

    code = "target_error"

    def __init__(self, message: str, target_event_id: str | None = None) -> None:
        self.target_event_id = (str(target_event_id)
                                if target_event_id is not None else None)
        super().__init__(message)


class BranchTargetNotFound(BranchTargetError):
    code = "target_not_found"


class BranchTargetNotVisible(BranchTargetError):
    code = "target_not_visible"


class BranchTargetNotSafe(BranchTargetError):
    code = "target_not_safe"


class BranchTargetNotUserTurn(BranchTargetError):
    """event/fork target 不是 user turn start（assistant/tool/control）。"""

    code = "target_not_user_turn"


@dataclass(frozen=True)
class BranchPoint:
    """事件坐标点（安全/可见性判定结果）。"""

    event_id: str | None
    seq: int
    kind: str
    role: str
    visible: bool
    residual: bool
    safe_cut: bool
    control: bool = False

    def to_dict(self) -> dict:
        return {"event_id": self.event_id, "seq": int(self.seq),
                "kind": self.kind, "role": self.role,
                "visible": bool(self.visible),
                "residual": bool(self.residual),
                "safe_cut": bool(self.safe_cut),
                "control": bool(self.control)}


@dataclass(frozen=True)
class BranchCut:
    """cut-before 切点与引擎步骤（fork/revert 共用）。

    `point` 是用户请求的目标（fork 时目标本身被排除；revert 时目标
    及其后隐藏）。`steps` 是引擎实际使用的**保留边界**序列
    （target 是切点之前/所在的安全记录；分支头记录当前视图头）。

    坐标职责（不互相代偿）：

    - `target_event_id` / `target_seq`：实际 cut boundary（最后保留事件，
      供 TimelineIndex/DisplayProjector 投影与 sys_branch 重建）；
    - `target_user_event_id` / `target_user_seq`：用户选择的 user turn
      start（event/turn 回退与 fork event 写入；checkpoint/head 为空）。
    """

    point: BranchPoint | None
    branch_head_event_id: str | None
    branch_head_seq: int
    source_window_id: str | None
    target_seq: int
    target_event_id: str | None = None
    boundary_event_id: str | None = None
    boundary_seq: int = 0
    mode: str = "event"
    count: int = 0
    target_desc: str = ""
    steps: tuple[dict, ...] = ()
    restore_hash: str | None = None
    files: tuple[str, ...] = ()
    messages: int = 0
    target_user_event_id: str | None = None
    target_user_seq: int = 0

    def to_dict(self) -> dict:
        return {
            "point": self.point.to_dict() if self.point else None,
            "branch_head_event_id": self.branch_head_event_id,
            "branch_head_seq": int(self.branch_head_seq),
            "source_window_id": self.source_window_id,
            "target_seq": int(self.target_seq),
            "target_event_id": self.target_event_id,
            "target_user_event_id": self.target_user_event_id,
            "target_user_seq": int(self.target_user_seq),
            "boundary_event_id": self.boundary_event_id,
            "boundary_seq": int(self.boundary_seq),
            "mode": self.mode,
            "count": int(self.count),
            "target_desc": self.target_desc,
            "restore_hash": self.restore_hash,
            "files": list(self.files),
            "messages": int(self.messages),
        }


@dataclass
class BranchPlan:
    """plan/commit 的不可变意图快照（plan_id + view/head 校验）。"""

    plan_id: str
    session_ref: str
    operation: str                  # fork | revert
    cut: BranchCut
    scope: str | None = None        # 仅 revert：context|both|files
    expected_view_epoch: int = 0
    expected_head_event_id: str | None = None
    expected_max_seq: int = 0
    metadata: dict = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class ForkResult:
    new_session_id: str
    new_attachment_id: str | None
    cursor: int
    view_epoch: int
    fork_parent_session_id: str
    fork_root_session_id: str
    forked_from_event_id: str | None
    forked_at_seq: int
    fork_name: str = ""
    inherited_cost: dict[str, float] = field(default_factory=dict)
    branch_cost: dict[str, float] = field(default_factory=dict)
    sidecars_copied: int = 0
    cost_policy: str = "own"

    def to_dict(self) -> dict:
        return {
            "new_session_id": self.new_session_id,
            "new_attachment_id": self.new_attachment_id,
            "cursor": int(self.cursor),
            "view_epoch": int(self.view_epoch),
            "fork_parent_session_id": self.fork_parent_session_id,
            "fork_root_session_id": self.fork_root_session_id,
            "forked_from_event_id": self.forked_from_event_id,
            "forked_at_seq": int(self.forked_at_seq),
            "fork_name": self.fork_name,
            "inherited_cost": dict(self.inherited_cost),
            "branch_cost": dict(self.branch_cost),
            "sidecars_copied": int(self.sidecars_copied),
            "cost_policy": self.cost_policy,
        }


@dataclass(frozen=True)
class RevertPlan:
    """只读回退计划（API 面）；commit 用内部 plan_id 关联。"""

    plan_id: str
    target_event_id: str | None
    target_seq: int
    scope: str
    messages_discarded: int
    files_to_restore: list[str]
    files_skipped: list[str]
    undo_depth: int
    warnings: list[str]
    view_epoch: int
    target_desc: str
    target_user_event_id: str | None = None
    target_user_seq: int = 0

    def to_dict(self) -> dict:
        return {
            "plan_id": self.plan_id,
            "target_event_id": self.target_event_id,
            "target_seq": int(self.target_seq),
            "target_user_event_id": self.target_user_event_id,
            "target_user_seq": int(self.target_user_seq),
            "scope": self.scope,
            "messages_discarded": int(self.messages_discarded),
            "files_to_restore": list(self.files_to_restore),
            "files_skipped": list(self.files_skipped),
            "undo_depth": int(self.undo_depth),
            "warnings": list(self.warnings),
            "view_epoch": int(self.view_epoch),
            "target_desc": self.target_desc,
        }


@dataclass(frozen=True)
class RevertResult:
    view_epoch: int
    cursor: int
    messages_discarded: int
    files_restored: list[str]
    undo_depth: int
    no_op: bool = False
    files_skipped: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "view_epoch": int(self.view_epoch),
            "cursor": int(self.cursor),
            "messages_discarded": int(self.messages_discarded),
            "files_restored": list(self.files_restored),
            "undo_depth": int(self.undo_depth),
            "no_op": bool(self.no_op),
            "files_skipped": list(self.files_skipped),
        }


@dataclass(frozen=True)
class UndoResult:
    view_epoch: int
    cursor: int
    files_restored: list[str]
    undo_depth: int
    performed: bool

    def to_dict(self) -> dict:
        return {
            "view_epoch": int(self.view_epoch),
            "cursor": int(self.cursor),
            "files_restored": list(self.files_restored),
            "undo_depth": int(self.undo_depth),
            "performed": bool(self.performed),
        }


@dataclass(frozen=True)
class BranchInfo:
    session_id: str
    is_fork: bool
    fork_parent_session_id: str
    fork_root_session_id: str
    forked_from_event_id: str
    forked_at_seq: int
    fork_name: str
    cost_policy: str
    inherited_cost: dict[str, float]
    branch_cost: dict[str, float]
    revert_depth: int
    view_epoch: int
    head_event_id: str | None
    head_seq: int
    target_user_event_id: str | None = None
    target_user_seq: int = 0

    def to_dict(self) -> dict:
        return {
            "session_id": self.session_id,
            "is_fork": bool(self.is_fork),
            "fork_parent_session_id": self.fork_parent_session_id,
            "fork_root_session_id": self.fork_root_session_id,
            "forked_from_event_id": self.forked_from_event_id,
            "forked_at_seq": int(self.forked_at_seq),
            "fork_name": self.fork_name,
            "cost_policy": self.cost_policy,
            "inherited_cost": dict(self.inherited_cost),
            "branch_cost": dict(self.branch_cost),
            "revert_depth": int(self.revert_depth),
            "view_epoch": int(self.view_epoch),
            "head_event_id": self.head_event_id,
            "head_seq": int(self.head_seq),
            "target_user_event_id": self.target_user_event_id,
            "target_user_seq": int(self.target_user_seq),
        }


def cost_totals(events: Iterable[Any]) -> dict[str, float]:
    """事件成本汇总（unit → amount；只作展示/分支归属，不参与回退）。"""
    from deeparche.llm.pricing import SessionCostReport
    report = SessionCostReport.from_events(list(events), owner="main")
    return {str(unit): float(money.amount)
            for unit, money in report.totals_by_unit.items()}


def _event_dict(event: Any) -> dict:
    """事件 → 可写 dict（保留 event_id/seq/kind/payload 原值）。"""
    if isinstance(event, dict):
        return copy.deepcopy(event)
    if hasattr(event, "to_dict"):
        return copy.deepcopy(event.to_dict())
    raise TypeError(f"无法复制事件对象: {type(event)!r}")


def _unpaired_tool_calls(events: list[dict]) -> list[str]:
    """可见 prefix 中 assistant tool_call 未配对 tool_result 的 call id。"""
    from deeparche.orch.transcript import DisplayProjector, turn_from_payload
    pending: list[str] = []
    for rec in DisplayProjector.project(events):
        if not rec.visible or rec.kind != "turn":
            continue
        turn = turn_from_payload(rec.payload)
        if turn is None:
            continue
        if turn.role == "assistant":
            for part in turn.parts:
                if part.type == "tool_call" and part.tool_call_id:
                    pending.append(str(part.tool_call_id))
        elif turn.role == "tool":
            for part in turn.parts:
                if part.type == "tool_result" and part.tool_call_id:
                    cid = str(part.tool_call_id)
                    if cid in pending:
                        pending.remove(cid)
    return pending


def _filter_usage_ledger(ledger: dict | None,
                         event_ids: set[str]) -> dict:
    """只保留 prefix 事件对应的 usage_ledger 条目（不伪造空账本）。"""
    return {str(eid): dict(rec)
            for eid, rec in (ledger or {}).items()
            if str(eid) in event_ids and isinstance(rec, dict)}


def _cut_checkpoint(checkpoint: dict | None, boundary_seq: int) -> dict:
    """按 boundary 物理裁切 checkpoint 的 seq 坐标状态。

    - `turns` / `points`：只保留 `seq <= boundary`；
    - `revert_stack`：只保留 target/branch_head 都在 prefix 内的条目；
    - 没有可判定 seq 的条目 ⇒ fail-visible（旧/损坏坐标，不猜裁切）。
    """
    cp = copy.deepcopy(checkpoint or {})

    def _seq(entry: Any, key: str) -> int:
        if not isinstance(entry, dict) or entry.get(key) is None:
            raise BranchCheckpointNotCuttable(
                f"checkpoint 条目缺少可判定坐标 {key}: {entry!r}")
        try:
            return int(entry.get(key))
        except (TypeError, ValueError) as exc:
            raise BranchCheckpointNotCuttable(
                f"checkpoint 条目坐标非法 {key}: {entry!r}") from exc

    for key in ("turns", "points"):
        entries = cp.get(key)
        if entries is None:
            continue
        if not isinstance(entries, list):
            raise BranchCheckpointNotCuttable(
                f"checkpoint {key} 不是列表，无法裁切")
        kept = []
        for entry in entries:
            seq = _seq(entry, "seq")
            if seq <= int(boundary_seq):
                kept.append(entry)
        cp[key] = kept
    stack = cp.get("revert_stack")
    if isinstance(stack, list):
        kept_stack = []
        for entry in stack:
            target_seq = _seq(entry, "target_seq")
            head_seq = _seq(entry, "branch_head_seq")
            if (target_seq <= int(boundary_seq)
                    and head_seq <= int(boundary_seq)):
                kept_stack.append(entry)
        cp["revert_stack"] = kept_stack
    return cp


def _task_child_refs(events: Iterable[dict]) -> list[str]:
    """事件中的 task 子会话引用（sys_subagent_result payload）。"""
    refs: list[str] = []
    for ev in events:
        if str(ev.get("kind") or "") != "sys_subagent_result":
            continue
        payload = ev.get("payload") or {}
        if not isinstance(payload, dict):
            continue
        for key in ("session_id", "subagent_id"):
            value = str(payload.get(key) or "")
            if value and value not in refs:
                refs.append(value)
    return refs


def _rewrite_task_refs(event: dict, remap: dict[str, str]) -> dict:
    """复制事件并把 task 子会话引用重映射到新会话 id。"""
    out = copy.deepcopy(event)
    if not remap:
        return out
    payload = out.get("payload")
    if not isinstance(payload, dict):
        return out
    for key in ("session_id", "subagent_id"):
        value = payload.get(key)
        if value is not None and str(value) in remap:
            payload[key] = remap[str(value)]
    turn = payload.get("turn")
    if isinstance(turn, dict):
        for part in turn.get("parts") or []:
            if not isinstance(part, dict):
                continue
            if part.get("type") != "tool_result":
                continue
            text = part.get("tool_result")
            if not isinstance(text, str):
                continue
            for old, new in remap.items():
                text = text.replace(f'session="{old}"',
                                    f'session="{new}"')
            part["tool_result"] = text
    return out


class SessionBranchService:
    """唯一 fork / revert / undo 语义入口（命令与 API 共用）。"""

    def __init__(self, host: Any) -> None:
        self.host = host
        self.context = getattr(host, "context", None)
        self.loop = getattr(host, "loop", None)
        self.session = getattr(host, "session", None)
        self.components = getattr(host, "components", None)
        self.session_mgr = getattr(host, "session_mgr", None)
        self.messages_log = getattr(host, "messages_log", None)
        self.work_dir = str(getattr(host, "work_dir", "") or "")
        self.session_ref = str(
            getattr(host, "current_session_id", "") or "")

    # ------------------------------------------------------------ 基础
    def _require_session(self, session_ref: str) -> None:
        if str(session_ref or "") != self.session_ref:
            raise BranchError(
                f"会话不匹配：{session_ref!r} != {self.session_ref!r}")

    def _event_journal(self):
        return getattr(self.context, "event_journal", None)

    def _require_active(self):
        journal = self._event_journal()
        if journal is None:
            raise BranchSessionInactive(
                "当前会话尚未建立事件真源（无 EventJournal）"
                "——拒绝在未激活会话上解析目标")
        return journal

    def _timeline(self) -> tuple[TimelineIndex, Any]:
        journal = self._event_journal()
        if journal is not None:
            flush = getattr(self.context, "flush_event_journal", None)
            if callable(flush):
                flush()
            return TimelineIndex.from_events(journal.iter_events()), journal
        return TimelineIndex.from_events(
            getattr(self.context, "events", ()) or ()), None

    def _checkpoint(self) -> dict:
        return (getattr(self.session, "checkpoint", None) or {})

    def _view_epoch(self) -> int:
        return int(self._timeline()[0].view_epoch)

    def _windows_head(self):
        journal = self._event_journal()
        if journal is not None:
            return (journal.latest_seq() or 0)
        events = list(getattr(self.context, "events", ()) or ())
        return int(events[-1].seq) if events else 0

    # ------------------------------------------------------ 目标解析
    def resolve_event(self, session_ref: str,
                      event_id: str) -> BranchPoint:
        self._require_session(session_ref)
        self._require_active()
        eid = str(event_id or "")
        if not eid:
            raise BranchTargetNotFound("目标事件为空", eid or None)
        timeline, journal = self._timeline()
        if journal is not None:
            from deeparche.orch.event_journal import EventNotFoundError
            try:
                journal.get_event(eid)
            except EventNotFoundError as exc:
                raise BranchTargetNotFound(
                    f"目标事件不存在: {eid}", eid) from exc
        elif not timeline.knows_event(eid):
            raise BranchTargetNotFound(f"目标事件不存在: {eid}", eid)
        node = timeline.node(eid)
        if node is None:
            if not timeline.is_visible_event(eid):
                raise BranchTargetNotVisible(
                    f"目标事件在当前分支不可见: {eid}", eid)
            raise BranchTargetNotUserTurn(
                f"目标事件不是 user turn start: {eid}", eid)
        if not timeline.is_visible_node(node):
            raise BranchTargetNotVisible(
                f"目标事件在当前分支不可见: {eid}", eid)
        if (node.kind != "turn" or node.control or node.residual
                or node.role != "user"):
            raise BranchTargetNotUserTurn(
                f"目标事件不是 user turn start"
                f"（assistant/tool/control 不是独立回滚坐标）: {eid}", eid)
        return BranchPoint(event_id=node.event_id, seq=node.seq,
                           kind=node.kind, role=node.role, visible=True,
                           residual=node.residual, safe_cut=True,
                           control=node.control)

    def resolve_turn(self, session_ref: str, n: int) -> BranchPoint:
        self._require_session(session_ref)
        cut = self._turn_cut(n)
        return cut.point or BranchPoint(
            event_id=None, seq=0, kind="", role="", visible=True,
            residual=False, safe_cut=True)

    def resolve_checkpoint(self, session_ref: str,
                           label: str) -> BranchPoint:
        self._require_session(session_ref)
        cut = self._checkpoint_cut(label)
        return cut.point or BranchPoint(
            event_id=None, seq=0, kind="", role="", visible=True,
            residual=False, safe_cut=True)

    def _point_for(self, timeline: TimelineIndex,
                   event_id: str | None) -> BranchPoint | None:
        if event_id is None:
            return None
        node = timeline.node(event_id)
        if node is None:
            return BranchPoint(event_id=str(event_id), seq=0,
                               kind="", role="", visible=False,
                               residual=False, safe_cut=False)
        return BranchPoint(event_id=node.event_id, seq=node.seq,
                           kind=node.kind, role=node.role,
                           visible=timeline.is_visible_node(node),
                           residual=node.residual,
                           safe_cut=not node.control and not node.residual,
                           control=node.control)

    def _head_fields(self, timeline: TimelineIndex
                     ) -> tuple[str | None, int]:
        head = timeline.head()
        return ((head.event_id, head.seq) if head is not None
                else (None, 0))

    def _source_window_id(self) -> str | None:
        window = getattr(self.context, "context_window", None)
        return str(window.window_id) if window is not None else None

    def _turn_cut(self, n: int) -> BranchCut:
        self._require_active()
        timeline, journal = self._timeline()
        targets = timeline.turn_targets(int(n))
        if not targets:
            raise ValueError("回退目标为空")
        final = targets[-1]
        head_id = targets[0]["branch_head_event_id"]
        head_seq = int(targets[0]["branch_head_seq"] or 0)
        user_id = final.get("user_event_id")
        user_seq = int(final.get("user_seq") or 0)
        point = self._point_for(timeline, user_id)
        return BranchCut(
            point=point,
            branch_head_event_id=head_id,
            branch_head_seq=head_seq,
            source_window_id=self._source_window_id(),
            target_seq=int(final["target_seq"] or 0),
            target_event_id=final["target_event_id"],
            boundary_event_id=final["target_event_id"],
            boundary_seq=int(final["target_seq"] or 0),
            mode="turn", count=int(n),
            target_desc=f"{int(n)} 轮（用户轮次 {user_id} 起隐藏）",
            steps=tuple(dict(t) for t in targets),
            messages=timeline.visible_after(final["target_seq"]),
            target_user_event_id=user_id,
            target_user_seq=user_seq)

    def _checkpoint_cut(self, label: str) -> BranchCut:
        self._require_active()
        timeline, journal = self._timeline()
        resolved = resolve_checkpoint_target(
            timeline, self._checkpoint(), str(label))
        point = self._point_for(timeline, resolved["target_event_id"])
        return BranchCut(
            point=point,
            branch_head_event_id=resolved["head_event_id"],
            branch_head_seq=int(resolved["head_seq"] or 0),
            source_window_id=self._source_window_id(),
            target_seq=int(resolved["target_seq"] or 0),
            target_event_id=resolved["target_event_id"],
            boundary_event_id=resolved["target_event_id"],
            boundary_seq=int(resolved["target_seq"] or 0),
            mode="checkpoint", count=1,
            target_desc=f"检查点 {label}",
            steps=(dict(resolved),),
            restore_hash=resolved["hash"] or None,
            messages=timeline.visible_after(resolved["target_seq"]))

    def _event_cut(self, event_id: str) -> BranchCut:
        """user turn start 的 cut-before（目标 user event 及其后全部隐藏）。

        `target_event_id` 是实际 cut boundary（previous visible），
        `target_user_event_id` 是用户选择的 user turn start。
        """
        self._require_active()
        point = self.resolve_event(self.session_ref, event_id)
        timeline, _journal = self._timeline()
        boundary = timeline.previous_visible(point.event_id or "")
        boundary_id = boundary.event_id if boundary is not None else None
        boundary_seq = int(boundary.seq if boundary is not None else 0)
        head_id, head_seq = self._head_fields(timeline)
        step = {
            "target_event_id": boundary_id,
            "target_seq": boundary_seq,
            "branch_head_event_id": head_id,
            "branch_head_seq": head_seq,
            "user_event_id": point.event_id,
            "user_seq": int(point.seq),
        }
        return BranchCut(
            point=point,
            branch_head_event_id=head_id,
            branch_head_seq=head_seq,
            source_window_id=self._source_window_id(),
            target_seq=boundary_seq,
            target_event_id=boundary_id,
            boundary_event_id=boundary_id,
            boundary_seq=boundary_seq,
            mode="event", count=1,
            target_desc=f"用户轮次 {point.event_id}",
            steps=(step,),
            messages=timeline.visible_after(boundary_seq),
            target_user_event_id=point.event_id,
            target_user_seq=int(point.seq))

    # ---------------------------------------------------------- fork
    def _head_cut(self) -> BranchCut:
        self._require_active()
        timeline, _journal = self._timeline()
        head_id, head_seq = self._head_fields(timeline)
        target_seq = int(timeline.max_seq) + 1
        return BranchCut(
            point=None,
            branch_head_event_id=head_id,
            branch_head_seq=head_seq,
            source_window_id=self._source_window_id(),
            target_seq=target_seq,
            mode="head", target_desc="当前会话头",
            steps=())

    def plan_fork(self, session_ref: str,
                  cut: BranchCut | None = None) -> BranchPlan:
        self._require_session(session_ref)
        self._require_active()
        actual = cut if cut is not None else self._head_cut()
        timeline, _journal = self._timeline()
        head_id, head_seq = self._head_fields(timeline)
        return BranchPlan(
            plan_id=f"branch-{uuid.uuid4().hex[:12]}",
            session_ref=self.session_ref, operation="fork", cut=actual,
            expected_view_epoch=int(timeline.view_epoch),
            expected_head_event_id=head_id,
            expected_max_seq=int(timeline.max_seq),
            metadata={"head_event_id": head_id, "head_seq": int(head_seq)})

    def plan_fork_event(self, session_ref: str,
                        event_id: str) -> BranchPlan:
        return self.plan_fork(session_ref, self._event_cut(event_id))

    def plan_fork_head(self, session_ref: str) -> BranchPlan:
        return self.plan_fork(session_ref, self._head_cut())

    def _check_plan_fresh(self, plan: BranchPlan) -> TimelineIndex:
        timeline, journal = self._timeline()
        if (int(timeline.view_epoch) != int(plan.expected_view_epoch)
                or timeline.max_seq != int(plan.expected_max_seq)
                or (timeline.head().event_id if timeline.head() else None)
                != plan.expected_head_event_id):
            raise BranchPlanStale(
                "分支计划已过期（视图/会话头已变化）——请重新生成计划")
        return timeline

    def _parent_session_meta(self, session_id: str) -> Any:
        lister = getattr(self.session_mgr, "list_sessions", None)
        if not callable(lister):
            return None
        for meta in lister():
            if str(getattr(meta, "session_id", "")) == str(session_id):
                return meta
        return None

    def _load_session_data(self, session_id: str) -> dict | None:
        loader = getattr(self.session_mgr, "load_window", None)
        if not callable(loader):
            return None
        loaded = loader(str(session_id))
        return loaded if isinstance(loaded, dict) else None

    def _parent_cost_data(self, tracker: Any, session_id: str) -> dict:
        data = {}
        if tracker is not None:
            to_dict = getattr(tracker, "to_dict", None)
            if callable(to_dict):
                raw = to_dict()
                if isinstance(raw, dict) and raw:
                    data = raw
        if data:
            return copy.deepcopy(data)
        loaded = self._load_session_data(session_id) or {}
        raw = loaded.get("cost_data")
        return copy.deepcopy(raw) if isinstance(raw, dict) else {}

    def _active_task_ids(self) -> set[str]:
        active: set[str] = set()
        manager = getattr(self.host, "subagent_mgr", None)
        lister = getattr(manager, "list_active", None)
        if not callable(lister):
            return active
        for item in list(lister() or []):
            if isinstance(item, dict):
                sid = str(item.get("subagent_id") or "")
                if sid:
                    active.add(sid)
        return active

    def _allocate_child_session_id(self, parent_sid: str) -> str:
        base = f"sub-{str(parent_sid)[:8] or 'nosess'}-"
        reserve = getattr(self.session_mgr, "reserve_sid", None)
        if callable(reserve):
            for n in range(1, 10000):
                candidate = f"{base}{n}"
                try:
                    if reserve(candidate):
                        return candidate
                except Exception:                       # noqa: BLE001
                    break
        from deeparche.orch.session import new_session_id
        return new_session_id()

    def _delete_session_products(self, session_id: str) -> None:
        """尽力删除会话产物（失败 cleanup；不掩盖原始异常）。"""
        if not session_id:
            return
        delete = getattr(self.session_mgr, "delete", None)
        if callable(delete):
            try:
                delete(session_id)
                return
            except Exception:                           # noqa: BLE001
                pass
        store = getattr(self.session_mgr, "_store", None)
        delete = getattr(store, "delete", None)
        if callable(delete):
            try:
                delete(session_id)
            except Exception:                           # noqa: BLE001
                pass

    def _copy_sidecars(self, old_sid: str, new_sid: str) -> int:
        sessions_dir = getattr(self.session_mgr, "sessions_dir", None)
        if not sessions_dir:
            return 0
        from deeparche.product.orch.session_store import fork_sidecars
        return int(fork_sidecars(str(sessions_dir), str(old_sid),
                                 str(new_sid), strict=True))

    def _write_copied_child(self, old_child: str, new_child: str,
                            events: list[dict], loaded: dict,
                            checkpoint: dict, *, parent: str, root: str,
                            lineage: list[str]) -> int:
        cp = copy.deepcopy(checkpoint)
        cp.update({"parent": parent, "root": root,
                   "lineage": list(lineage),
                   "agent_type": "subagent"})
        meta = loaded.get("meta")
        name = str(getattr(meta, "name", "") or "")
        created = float(getattr(meta, "created_at", 0.0) or 0.0)
        count = int(getattr(meta, "message_count", 0) or 0)
        estimate = bool(getattr(meta, "count_is_estimate", True))
        from deeparche.orch.event_journal import EventJournal
        sessions_dir = getattr(self._event_journal(), "sessions_dir", None)
        if sessions_dir is None:
            raise BranchSessionInactive("事件日志缺少会话目录——拒绝复制任务子会话")
        lease = None
        acquire = getattr(self.session_mgr, "acquire_writer", None)
        if callable(acquire):
            lease = acquire(new_child)
        new_journal = None
        try:
            new_journal = EventJournal(sessions_dir, new_child, lease=lease)
            new_journal.sync_existing(events)
        except BaseException:
            if new_journal is not None:
                try:
                    new_journal.close()
                except Exception:                       # noqa: BLE001
                    pass
            if lease is not None:
                release = getattr(self.session_mgr, "release_writer", None)
                if callable(release):
                    release(new_child)
            self._delete_session_products(new_child)
            raise
        try:
            new_journal.close()
        except Exception:                               # noqa: BLE001
            pass
        try:
            self.session_mgr.save_index(
                new_child, name=name,
                system_prompt=str(loaded.get("system_prompt") or ""),
                system_spec=loaded.get("system_spec"),
                cost_data=copy.deepcopy(loaded.get("cost_data") or {}),
                checkpoint=cp,
                message_count=max(0, count),
                count_is_estimate=estimate,
                fork=(loaded.get("fork") or None),
                created_at=(created if created > 0 else None))
            copied = self._copy_sidecars(old_child, new_child)
        except BaseException:
            self._delete_session_products(new_child)
            raise
        finally:
            if lease is not None:
                release = getattr(self.session_mgr, "release_writer", None)
                if callable(release):
                    release(new_child)
        return copied

    def _copy_task_children(self, events: list[dict], *, new_parent: str,
                            root: str, lineage: list[str],
                            active: set[str], cleanup_ids: list[str],
                            seen: set[str] | None = None
                            ) -> tuple[dict[str, str], int]:
        """复制/remap 终止 task 子会话；in-flight/未落盘引用不复制。"""
        remap: dict[str, str] = {}
        sidecars = 0
        seen = set(seen or ())
        for old_child in _task_child_refs(events):
            if old_child in remap or old_child in seen:
                continue
            if old_child in active:
                continue
            loaded = self._load_session_data(old_child)
            if not isinstance(loaded, dict):
                continue
            cp = loaded.get("checkpoint")
            if not isinstance(cp, dict) or cp.get("agent_type") != "subagent":
                continue
            if str(cp.get("status") or "") in (
                    "running", "pending", "in_progress"):
                continue
            sessions_dir = getattr(self._event_journal(), "sessions_dir", None)
            if sessions_dir is None:
                raise BranchSessionInactive(
                    "事件日志缺少会话目录——拒绝复制任务子会话")
            from deeparche.orch.event_journal import EventJournal
            old_journal = EventJournal(sessions_dir, old_child)
            try:
                child_events = [_event_dict(ev)
                                for ev in old_journal.iter_events()]
            finally:
                try:
                    old_journal.close()
                except Exception:                       # noqa: BLE001
                    pass
            new_child = self._allocate_child_session_id(new_parent)
            cleanup_ids.append(new_child)
            child_remap, child_sidecars = self._copy_task_children(
                child_events, new_parent=new_child, root=root,
                lineage=[*lineage, new_child], active=active,
                cleanup_ids=cleanup_ids, seen=seen | {old_child})
            rewritten = [_rewrite_task_refs(ev, child_remap)
                         for ev in child_events]
            sidecars += self._write_copied_child(
                old_child, new_child, rewritten, loaded, cp,
                parent=new_parent, root=root, lineage=lineage)
            sidecars += child_sidecars
            remap[old_child] = new_child
        return remap, sidecars

    def _cost_data_totals(self, cost_data: dict) -> dict[str, float]:
        from deeparche.llm.pricing import CostTracker, SessionCostReport
        tracker = CostTracker.from_dict(cost_data or {})
        report = SessionCostReport.from_turn_costs(
            tracker.structured_turns,
            extra_entries=tracker.keepalive_entries)
        return {str(unit): float(money.amount)
                for unit, money in report.totals_by_unit.items()}

    def _keepalive_totals(self, cost_data: dict) -> dict[str, float]:
        """既有 cost_data 中 keepalive entries 的按 unit 汇总（不新建账本）。"""
        from deeparche.llm.pricing import CostTracker, SessionCostReport
        tracker = CostTracker.from_dict(cost_data or {})
        report = SessionCostReport.from_turn_costs(
            (), extra_entries=tracker.keepalive_entries)
        return {str(unit): float(money.amount)
                for unit, money in report.totals_by_unit.items()}

    def _cleanup_fork_products(self, new_sid: str, new_journal: Any,
                               copied_children: list[str]) -> None:
        if new_journal is not None:
            try:
                new_journal.close()
            except Exception:                           # noqa: BLE001
                pass
        self._delete_session_products(new_sid)
        for child in copied_children:
            self._delete_session_products(child)

    def _capture_host_state(self) -> dict:
        tracker = getattr(self.host, "cost_tracker", None)
        cost_data = None
        if tracker is not None:
            to_dict = getattr(tracker, "to_dict", None)
            if callable(to_dict):
                try:
                    cost_data = copy.deepcopy(to_dict())
                except Exception:                       # noqa: BLE001
                    cost_data = None
        return {
            "context": self.context,
            "loop": self.loop,
            "scope": getattr(self.host, "scope", None),
            "host_context": getattr(self.host, "context", None),
            "host_loop": getattr(self.host, "loop", None),
            "session_id": getattr(self.session, "session_id", None),
            "checkpoint": getattr(self.session, "checkpoint", None),
            "created_at": getattr(self.session, "created_at", None),
            "current_session_id": getattr(
                self.host, "current_session_id", None),
            "pending_session": getattr(
                self.host, "pending_session", False),
            "cost_data": cost_data,
        }

    def _rollback_host(self, state: dict, new_context: Any) -> None:
        """安装/落盘失败时把 host 从新上下文回滚到旧上下文（尽力、不抛）。"""
        old_context = state.get("context")
        old_loop = state.get("loop")
        if old_context is None or old_loop is None:
            return
        if (self.context is not new_context
                and getattr(self.loop, "context", None) is not new_context
                and getattr(self.host, "context", None) is not new_context):
            return
        try:
            bind = getattr(old_loop, "bind_context", None)
            if callable(bind):
                bind(old_context)
            else:
                old_loop.context = old_context
            self.context = old_context
            self.host.loop = old_loop
            self.host.context = old_context
            self.host.scope = state.get("scope")
            self.host.current_session_id = state.get("current_session_id")
            self.host.pending_session = bool(state.get("pending_session"))
            if hasattr(self.session, "session_id"):
                self.session.session_id = state.get("session_id")
            if hasattr(self.session, "checkpoint"):
                self.session.checkpoint = state.get("checkpoint")
            if hasattr(self.session, "created_at"):
                self.session.created_at = state.get("created_at")
            tracker = getattr(self.host, "cost_tracker", None)
            restore = getattr(tracker, "restore_from", None)
            if callable(restore) and isinstance(
                    state.get("cost_data"), dict):
                restore(state["cost_data"])
            from deeparche.product.orch.actions.base import (
                _rebind_resume_approval, rebind_loop_components,
            )
            from deeparche.orch.scope import SessionScope
            scope = state.get("scope") or SessionScope(
                session_id=str(state.get("current_session_id") or ""))
            _rebind_resume_approval(
                old_loop=old_loop, old_context=new_context,
                context=old_context, loop=old_loop, scope=scope,
                session_id=str(state.get("current_session_id") or ""),
                work_dir=self.work_dir)
            rebind_loop_components(self.components, old_loop, old_context)
            self.session = getattr(self.host, "session", self.session)
            self._refresh_messages(old_context)
        except Exception:                               # noqa: BLE001
            pass

    def commit_fork(self, plan: BranchPlan) -> ForkResult:
        if plan.operation != "fork":
            raise BranchError(f"非法 fork 计划: {plan.operation!r}")
        if plan.session_ref != self.session_ref:
            raise BranchPlanStale("fork 计划与会话不匹配")
        self._require_active()
        timeline = self._check_plan_fresh(plan)
        journal = self._event_journal()
        journal.flush()
        # event fork：target_event_id 是实际 cut boundary（最后保留事件），
        # 前缀必须包含 boundary 本身；head fork：target_seq = max_seq+1。
        boundary_seq = int(plan.cut.target_seq)
        if plan.cut.mode == "head":
            prefix = [_event_dict(ev) for ev in journal.iter_events()
                      if int(ev.get("seq") or 0) < boundary_seq]
            fork_seq = boundary_seq
        else:
            prefix = [_event_dict(ev) for ev in journal.iter_events()
                      if int(ev.get("seq") or 0) <= boundary_seq]
            fork_seq = (boundary_seq + 1
                        if plan.cut.target_event_id is not None else 1)
            pending = _unpaired_tool_calls(prefix)
            if pending:
                raise BranchForkNotSettled(
                    "fork 前缀存在未配对工具调用（half-closed tool call："
                    f"{', '.join(pending)}）——拒绝把半闭合调用带入新会话")
        forked_from = (plan.cut.point.event_id
                       if plan.cut.point is not None else None)
        from deeparche.orch.session import new_session_id
        new_sid = new_session_id()
        old_sid = self.session_ref
        _sessions_dir = getattr(journal, "sessions_dir", None)
        if _sessions_dir is None:
            raise BranchSessionInactive("事件日志缺少会话目录——拒绝分叉")

        parent_meta = self._parent_session_meta(old_sid)
        parent_name = str(getattr(parent_meta, "name", "") or "")
        parent_created = float(getattr(parent_meta, "created_at", 0.0) or 0.0)
        tracker = getattr(self.host, "cost_tracker", None)
        parent_cost = self._parent_cost_data(tracker, old_sid)
        if plan.cut.mode == "head":
            fork_cost = copy.deepcopy(parent_cost)
        else:
            from deeparche.orch.session import rebuild_cost_data
            # event 前缀是物理裁切：无 terminal ⇒ 空成本（不得保留父缓存）；
            # keepalive 无事件坐标 ⇒ 不复制、不伪造 boundary 前 ping。
            fork_cost = rebuild_cost_data(
                parent_cost, prefix,
                preserve_cache_on_empty=False, include_keepalive=False)
        usage = self.context.export_usage()
        if not usage:
            usage = dict(self._checkpoint().get("usage_ledger") or {})
        if plan.cut.mode == "head":
            usage_ledger = copy.deepcopy(usage)
        else:
            usage_ledger = _filter_usage_ledger(
                usage, {str(ev.get("event_id") or "") for ev in prefix})
        if plan.cut.mode == "head":
            checkpoint = copy.deepcopy(self._checkpoint())
        else:
            checkpoint = _cut_checkpoint(self._checkpoint(), boundary_seq)
        checkpoint["usage_ledger"] = copy.deepcopy(usage_ledger)

        # 新分支元数据（独立于 subagent lineage：不复用 parent/root/depth）
        parent_fork_meta = self._parent_fork_meta(old_sid)
        root = str(parent_fork_meta.get("root_session_id") or "") or old_sid
        fork_block = {
            "parent_session_id": old_sid,
            "root_session_id": root,
            "from_event_id": forked_from,
            "from_seq": int(fork_seq),
            "name": parent_name,
        }
        # 终止 task 子会话复制/remap；运行中的 task 不继续/不复制。
        copied_children: list[str] = []
        active_tasks = self._active_task_ids()
        try:
            remap, child_sidecars = self._copy_task_children(
                prefix, new_parent=new_sid, root=root, lineage=[new_sid],
                active=active_tasks, cleanup_ids=copied_children)
        except BaseException:
            for child in copied_children:
                self._delete_session_products(child)
            raise
        if remap:
            prefix = [_rewrite_task_refs(ev, remap) for ev in prefix]

        from deeparche.orch.event_journal import EventJournal
        lease = None
        acquired_here = False
        acquire = getattr(self.session_mgr, "acquire_writer", None)
        if callable(acquire):
            held = getattr(self.session_mgr, "writer_lease", None)
            already = bool(held(new_sid) is not None) if callable(held) else False
            lease = acquire(new_sid)
            acquired_here = not already
        new_journal = None
        new_context = None
        try:
            new_journal = EventJournal(_sessions_dir, new_sid, lease=lease)
            new_journal.sync_existing(prefix)
            next_seq = (max(int(ev.get("seq") or 0) for ev in prefix) + 1
                        if prefix else 1)
            from deeparche.core.context import ContextManager
            system = (getattr(self.context, "system_message", "")
                      or getattr(self.session, "system_message", "") or "")
            spec = getattr(self.context, "spec", None)
            cleanup = getattr(self.context, "cleanup_settings", None)
            persistent = ()
            lister = getattr(self.context, "list_persistent", None)
            if callable(lister):
                persistent = tuple(lister() or ())
            new_context = ContextManager.from_branch(
                system, prefix, next_seq=next_seq,
                usage_ledger=usage_ledger, spec=spec, cleanup=cleanup,
                persistent=persistent)
            new_context.attach_event_journal(new_journal, sync=False)
            # event fork 到“首个 user turn 之前”时 prefix 为空：新会话必须
            # 有自己的 epoch 才能 resume；head fork 不追加任何事件（完整复制）。
            if plan.cut.mode != "head" and not prefix:
                new_context.ensure_epoch(system, [])
        except BaseException:
            self._cleanup_fork_products(new_sid, new_journal, copied_children)
            if lease is not None and acquired_here:
                release = getattr(self.session_mgr, "release_writer", None)
                if callable(release):
                    release(new_sid)
            raise

        old_state = self._capture_host_state()
        copied = 0
        try:
            self._install_forked_context(
                old_sid=old_sid, new_sid=new_sid, old_context=self.context,
                new_context=new_context, new_journal=new_journal,
                fork_block=fork_block, checkpoint=checkpoint,
                cost_data=fork_cost, name=parent_name,
                created_at=(parent_created if parent_created > 0 else None),
                restore_cost=(plan.cut.mode != "head"))
            copied = self._copy_sidecars(old_sid, new_sid)
        except BaseException:
            self._rollback_host(old_state, new_context)
            self._cleanup_fork_products(new_sid, new_journal, copied_children)
            if lease is not None and acquired_here:
                release = getattr(self.session_mgr, "release_writer", None)
                if callable(release):
                    release(new_sid)
            raise

        # 旧 journal 收口（事件已 durable）；旧会话租约释放。
        try:
            self._old_context_detach_close(old_sid)
        except Exception:                               # noqa: BLE001
            pass
        if old_sid and old_sid != new_sid:
            release_old = getattr(self.session_mgr, "release_writer", None)
            if callable(release_old):
                release_old(old_sid)

        cursor = max((int(ev.get("seq") or 0) for ev in prefix), default=0)
        totals = self._cost_data_totals(fork_cost)
        return ForkResult(
            new_session_id=new_sid, new_attachment_id=None,
            cursor=int(cursor), view_epoch=int(timeline.view_epoch),
            fork_parent_session_id=old_sid,
            fork_root_session_id=root,
            forked_from_event_id=forked_from,
            forked_at_seq=int(fork_seq), fork_name=parent_name,
            inherited_cost=dict(totals), branch_cost=dict(totals),
            sidecars_copied=int(copied + child_sidecars),
            cost_policy="own")

    def _parent_fork_meta(self, session_id: str) -> dict:
        try:
            for meta in self.session_mgr.list_sessions():
                if str(getattr(meta, "session_id", "")) == str(session_id):
                    return {
                        "parent_session_id": str(getattr(
                            meta, "fork_parent_session_id", "") or ""),
                        "root_session_id": str(getattr(
                            meta, "fork_root_session_id", "") or ""),
                    }
        except Exception:                               # noqa: BLE001
            return {}
        return {}

    def _install_forked_context(self, *, old_sid: str, new_sid: str,
                                old_context: Any, new_context: Any,
                                new_journal: Any,
                                fork_block: dict,
                                checkpoint: dict,
                                cost_data: dict,
                                name: str,
                                created_at: float | None,
                                restore_cost: bool) -> None:
        self._forked_from_context = old_context
        old_loop = self.loop
        bind = getattr(old_loop, "bind_context", None)
        if callable(bind):
            bind(new_context)
        else:
            old_loop.context = new_context
        # M1.2e：fork 换 session id，approval owner 换新 scope/service。
        from deeparche.orch.scope import SessionScope
        from deeparche.product.orch.actions.base import (
            _rebind_resume_approval, rebind_loop_components, save_session,
        )
        old_port = (getattr(old_loop, "approval", None)
                    or getattr(old_context, "approval_port", None))
        if old_port is not None:
            try:
                old_port.close()
            except Exception:                           # noqa: BLE001
                pass
            old_loop.approval = None
            old_context.approval_port = None
            setattr(old_context, "_approval_pending", None)
        new_scope = SessionScope(session_id=new_sid)
        _rebind_resume_approval(
            old_loop=old_loop, old_context=old_context,
            context=new_context, loop=old_loop, scope=new_scope,
            session_id=new_sid, work_dir=self.work_dir)
        rebind_loop_components(self.components, old_loop, new_context)
        # host 切换（命令上下文/API 桥接源同形字段）
        self.host.loop = old_loop
        self.host.context = new_context
        self.host.scope = new_scope
        self.host.current_session_id = new_sid
        self.host.pending_session = False
        setattr(self.session, "session_id", new_sid)
        if hasattr(self.session, "checkpoint"):
            self.session.checkpoint = checkpoint
        if hasattr(self.session, "created_at") and created_at:
            try:
                self.session.created_at = float(created_at)
            except (TypeError, ValueError):
                pass
        # 成本归属：head fork 完整复制父 tracker（不清零）；
        # event fork 只保留重建后的 prefix 成本。
        tracker = getattr(self.host, "cost_tracker", None)
        if restore_cost:
            restore = getattr(tracker, "restore_from", None)
            if callable(restore):
                restore(cost_data)
        # 更新展示缓存（事件投影，不是第二内容源）。
        self._refresh_messages(new_context)
        save_session(self.host, session_id=new_sid, name=name,
                     fork=fork_block, cost_data=cost_data,
                     checkpoint=checkpoint, created_at=created_at,
                     usage_ledger=checkpoint.get("usage_ledger"))
        self.context = new_context

    def _old_context_detach_close(self, old_sid: str) -> None:
        # 旧 Context/Journal 已由 host 切换；关闭旧 journal。
        old_context = getattr(self, "_forked_from_context", None)
        if old_context is not None:
            journal = getattr(old_context, "event_journal", None)
            if journal is not None:
                old_context.detach_event_journal()
                journal.close()

    # -------------------------------------------------------- revert
    def plan_revert(self, session_ref: str, cut: BranchCut, scope: str
                    ) -> BranchPlan:
        self._require_session(session_ref)
        if scope not in BRANCH_SCOPES:
            raise ValueError(f"非法回退范围: {scope!r}")
        self._require_active()
        timeline, journal = self._timeline()
        engine_scope = SCOPE_TO_ENGINE[scope]
        boundary_seq = int(cut.boundary_seq)
        head_seq = int(cut.branch_head_seq)
        files = segment_files(self._checkpoint(), boundary_seq, head_seq,
                              None, journal=journal)
        has_hash = bool(restorable_snapshot(
            self._checkpoint(), boundary_seq, cut.restore_hash))
        warnings: list[str] = []
        if scope == "files":
            if not files:
                warnings.append("无文件变更（上下文保持现状）")
            elif not has_hash:
                warnings.append("目标点无可用文件快照，无法回滚文件")
        if scope == "context" and files:
            warnings.append(f"未回滚 {len(files)} 个文件（工作区保持现状）")
        return BranchPlan(
            plan_id=f"branch-{uuid.uuid4().hex[:12]}",
            session_ref=self.session_ref, operation="revert", cut=cut,
            scope=scope, expected_view_epoch=int(timeline.view_epoch),
            expected_head_event_id=(timeline.head().event_id
                                    if timeline.head() else None),
            expected_max_seq=int(timeline.max_seq),
            metadata={"engine_scope": engine_scope,
                      "boundary_seq": boundary_seq,
                      "head_seq": head_seq},
            warnings=warnings)

    def _plan_revert_cut(self, cut: BranchCut, scope: str,
                         *, metadata: dict | None = None) -> BranchPlan:
        plan = self.plan_revert(self.session_ref, cut, scope)
        plan.metadata.update(dict(metadata or {}))
        plan.cut = BranchCut(
            point=cut.point,
            branch_head_event_id=cut.branch_head_event_id,
            branch_head_seq=cut.branch_head_seq,
            source_window_id=cut.source_window_id,
            target_seq=cut.target_seq,
            target_event_id=cut.target_event_id,
            target_user_event_id=cut.target_user_event_id,
            target_user_seq=cut.target_user_seq,
            boundary_event_id=cut.boundary_event_id,
            boundary_seq=cut.boundary_seq,
            mode=cut.mode, count=cut.count, target_desc=cut.target_desc,
            steps=cut.steps, restore_hash=cut.restore_hash,
            files=tuple(segment_files(
                self._checkpoint(), cut.boundary_seq,
                cut.branch_head_seq, None, journal=self._event_journal())),
            messages=int(cut.messages))
        plan.warnings = list(plan.warnings)
        return plan

    def plan_revert_event(self, session_ref: str, event_id: str,
                          scope: str) -> BranchPlan:
        cut = self._event_cut(event_id)
        return self._plan_revert_cut(cut, scope)

    def plan_revert_turn(self, session_ref: str, n: int,
                         scope: str) -> BranchPlan:
        cut = self._turn_cut(int(n))
        return self._plan_revert_cut(cut, scope)

    def plan_revert_checkpoint(self, session_ref: str, label: str,
                               scope: str) -> BranchPlan:
        cut = self._checkpoint_cut(str(label))
        return self._plan_revert_cut(cut, scope, metadata={"label": str(label)})

    def public_revert_plan(self, plan: BranchPlan) -> RevertPlan:
        cut = plan.cut
        files = list(cut.files)
        return RevertPlan(
            plan_id=plan.plan_id,
            target_event_id=cut.target_event_id,
            target_seq=int(cut.target_seq),
            scope=str(plan.scope or ""),
            messages_discarded=int(cut.messages),
            files_to_restore=files,
            files_skipped=[],
            undo_depth=(len(self._checkpoint().get("revert_stack") or [])
                        + (int(cut.count or 1)
                           if plan.scope != "files" or files else 0)),
            warnings=list(plan.warnings),
            view_epoch=int(plan.expected_view_epoch),
            target_desc=cut.target_desc,
            target_user_event_id=cut.target_user_event_id,
            target_user_seq=int(cut.target_user_seq or 0))

    def _in_place_ok(self, target_id: str | None,
                     target_seq: int) -> bool:
        context = self.context
        if target_id is None:
            return True
        ids = {str(getattr(ev, "event_id", "") or "")
               for ev in context.events}
        if str(target_id) not in ids:
            return False
        boundary = getattr(context, "window_boundary_seq", None)
        if boundary is None:
            return True
        return int(target_seq) >= int(boundary)

    def _build_branch_context(self, journal, target_seq: int):
        from deeparche.core.context import ContextManager
        store = self.session_mgr
        loader = getattr(store, "load_window_at", None)
        if not callable(loader):
            raise RuntimeError(
                "会话存储不支持跨窗口回滚（缺少 FileSessionStore.load_window_at）")
        loaded = loader(self.session_ref, int(target_seq))
        if loaded is None:
            raise RuntimeError(
                f"目标分支加载失败：会话事件不存在（{self.session_ref}）")
        events = list(loaded.get("events") or [])
        ledger = dict(self._checkpoint().get("usage_ledger") or {})
        exporter = getattr(self.context, "export_usage", None)
        if callable(exporter):
            ledger.update(exporter())
        context = ContextManager.from_branch(
            getattr(self.context, "system_message", ""), events,
            next_seq=int(loaded.get("next_seq") or 0),
            usage_ledger=ledger,
            spec=getattr(self.context, "spec", None),
            cleanup=getattr(self.context, "cleanup_settings", None),
            persistent=tuple(self.context.list_persistent() or ()))
        if journal is not None:
            context.attach_event_journal(journal, sync=False)
        return context, loaded

    def _prepare_context_revert(self, journal, target_id: str | None,
                                target_seq: int) -> dict:
        if self._in_place_ok(target_id, target_seq):
            return {"kind": "inplace", "context": None, "loaded": None}
        context, loaded = self._build_branch_context(journal, target_seq)
        ids = {str(getattr(ev, "event_id", "") or "")
               for ev in context.events}
        if str(target_id) not in ids:
            raise ValueError(f"回滚目标不在目标分支中: {target_id}")
        return {"kind": "branch", "context": context, "loaded": loaded}

    def _swap_context(self, context, journal) -> None:
        old = self.context
        old_loop = self.loop
        bind = getattr(old_loop, "bind_context", None)
        if callable(bind):
            bind(context)
        else:
            old_loop.context = context
        self.context = context
        self.host.context = context
        from deeparche.product.orch.actions.base import (
            rebind_loop_components,
        )
        rebind_loop_components(self.components, old_loop, context)
        self.loop = old_loop
        port = getattr(old, "approval_port", None)
        if port is not None:
            context.approval_port = port
            if getattr(port, "context", None) is old:
                port.context = context
        if hasattr(old, "_approval_pending"):
            setattr(context, "_approval_pending",
                    getattr(old, "_approval_pending"))
        if hasattr(old, "tool_host"):
            setattr(context, "tool_host", getattr(old, "tool_host"))
        scope = getattr(self.host, "scope", None)
        if scope is not None:
            try:
                scope.own("context", context)
                scope.own("loop", old_loop)
            except Exception:                       # noqa: BLE001
                pass
        if journal is not None and getattr(old, "event_journal", None) is journal:
            old.detach_event_journal()

    def _commit_context_revert(self, plan: dict, target_id: str | None, *,
                               target_seq: int, branch_head_event_id:
                               str | None, reason: str = "revert",
                               target_user_event_id: str | None = None,
                               target_user_seq: int = 0) -> None:
        from deeparche.orch.transcript import DisplayProjector, turn_dicts
        if plan["kind"] == "branch":
            context = plan["context"]
            window = getattr(context, "context_window", None)
            source = str(window.window_id) if window is not None else None
            context.apply_branch_revert(
                target_id, target_seq=int(target_seq),
                source_window_id=source,
                branch_head_event_id=branch_head_event_id, reason=reason,
                target_user_event_id=target_user_event_id,
                target_user_seq=int(target_user_seq or 0))
            self._swap_context(context, self._event_journal())
        else:
            window = getattr(self.context, "context_window", None)
            source = str(window.window_id) if window is not None else None
            self.context.apply_branch_revert(
                target_id, target_seq=int(target_seq),
                source_window_id=source,
                branch_head_event_id=branch_head_event_id, reason=reason,
                target_user_event_id=target_user_event_id,
                target_user_seq=int(target_user_seq or 0))
        events = tuple(getattr(self.context, "events", ()) or ())
        if self.messages_log is not None:
            self.messages_log[:] = turn_dicts(
                DisplayProjector.project(events))

    def _refresh_messages(self, context: Any) -> None:
        if self.messages_log is None:
            return
        from deeparche.orch.transcript import DisplayProjector, turn_dicts
        events = tuple(getattr(context, "events", ()) or ())
        self.messages_log[:] = turn_dicts(DisplayProjector.project(events))

    def commit_revert(self, plan: BranchPlan) -> RevertResult:
        if plan.operation != "revert":
            raise BranchError(f"非法 revert 计划: {plan.operation!r}")
        if plan.session_ref != self.session_ref:
            raise BranchPlanStale("revert 计划与会话不匹配")
        self._require_active()
        timeline = self._check_plan_fresh(plan)
        journal = self._event_journal()
        scope = str(plan.scope or "")
        engine_scope = SCOPE_TO_ENGINE[scope]
        files = list(plan.cut.files)
        _has_hash = bool(restorable_snapshot(
            self._checkpoint(), int(plan.cut.boundary_seq),
            plan.cut.restore_hash))
        if scope == "files" and files and not _has_hash:
            raise BranchRevertFailed(
                "目标点无可用文件快照，无法回滚文件")
        if scope == "files" and not files:
            return RevertResult(
                view_epoch=int(timeline.view_epoch),
                cursor=int(plan.cut.branch_head_seq or 0),
                messages_discarded=0, files_restored=[],
                undo_depth=len(self._checkpoint().get("revert_stack")
                               or []),
                no_op=True)
        boundary_id = plan.cut.boundary_event_id
        boundary_seq = int(plan.cut.boundary_seq)
        plan_ctx: dict | None = None
        if scope != "files":
            plan_ctx = self._prepare_context_revert(
                journal, boundary_id, boundary_seq)
        steps = []
        rolled: list[str] = []
        skipped: list[str] = []
        try:
            if plan.cut.mode == "event":
                step = revert_target(
                    self._checkpoint(), self.components,
                    target_event_id=boundary_id, target_seq=boundary_seq,
                    head_event_id=plan.cut.branch_head_event_id,
                    head_seq=int(plan.cut.branch_head_seq),
                    scope=engine_scope,
                    restore_hash=plan.cut.restore_hash,
                    messages=int(plan.cut.messages), journal=journal)
                steps = [step]
                rolled = list(step.files) if step.hash else []
                skipped = list(step.skipped)
            elif plan.cut.mode == "turn":
                steps, _all_files, _final = revert_turns(
                    timeline, self._checkpoint(), self.components,
                    int(plan.cut.count), scope=engine_scope,
                    journal=journal)
                rolled = list(dict.fromkeys(
                    f for s in steps if s.hash for f in s.files))
                skipped = list(dict.fromkeys(
                    f for s in steps for f in s.skipped))
            elif plan.cut.mode == "checkpoint":
                step = revert_checkpoint(
                    timeline, self._checkpoint(), self.components,
                    str(plan.metadata.get("label") or
                        plan.cut.target_desc.replace("检查点 ", "", 1)),
                    scope=engine_scope, journal=journal)
                steps = [step]
                rolled = list(step.files) if step.hash else []
                skipped = list(step.skipped)
            else:
                raise BranchError(f"未知回退模式: {plan.cut.mode!r}")
        except (ValueError, KeyError):
            raise
        if scope == "files":
            from deeparche.product.orch.actions.base import save_session
            save_session(self.host)
            return RevertResult(
                view_epoch=int(plan.expected_view_epoch),
                cursor=int(plan.cut.branch_head_seq or 0),
                messages_discarded=0,
                files_restored=(rolled if scope != "context" else []),
                undo_depth=len(self._checkpoint().get("revert_stack")
                               or []),
                no_op=not rolled, files_skipped=skipped)
        assert plan_ctx is not None
        self._commit_context_revert(
            plan_ctx, boundary_id, target_seq=boundary_seq,
            branch_head_event_id=plan.cut.branch_head_event_id,
            target_user_event_id=plan.cut.target_user_event_id,
            target_user_seq=int(plan.cut.target_user_seq or 0))
        from deeparche.product.orch.actions.base import save_session
        save_session(self.host)
        return RevertResult(
            view_epoch=int(plan.expected_view_epoch) + 1,
            cursor=int(boundary_seq),
            messages_discarded=int(plan.cut.messages),
            files_restored=(rolled if scope != "context" else []),
            undo_depth=len(self._checkpoint().get("revert_stack") or []),
            files_skipped=skipped)

    # ----------------------------------------------------------- undo
    def undo_revert(self, session_ref: str,
                    steps: int | str = 1) -> UndoResult:
        self._require_session(session_ref)
        stack = list(self._checkpoint().get("revert_stack") or [])
        if not stack:
            timeline, _journal = self._timeline()
            return UndoResult(
                view_epoch=int(timeline.view_epoch),
                cursor=int(timeline.head().seq if timeline.head() else 0),
                files_restored=[], undo_depth=0, performed=False)
        if steps == "all":
            n = len(stack)
        elif isinstance(steps, int) and not isinstance(steps, bool) and steps >= 1:
            n = min(int(steps), len(stack))
        else:
            raise ValueError("undo 次数必须是 >= 1 的整数或 all")
        self._require_active()
        popped = stack[-n:]
        scopes: set[str] = set()
        for entry in popped:
            scope = str(entry.get("scope") or "")
            if scope not in ENGINE_TO_SCOPE:
                raise BranchRevertFailed(f"回退栈条目 scope 非法: {scope!r}")
            scopes.add(scope)
        context_changing = any(
            s in ("both", "context-only") for s in scopes)
        head_id, head_seq = engine_undo_head(self._checkpoint(), n)
        timeline, journal = self._timeline()
        pre_head = stack[-1].get("target_event_id")
        plan_ctx: dict | None = None
        if context_changing:
            if head_id is not None and not head_seq:
                head_seq = int(timeline.seq_of(head_id) or 0)
            plan_ctx = self._prepare_context_revert(
                journal, head_id, int(head_seq or 0))
        head, restored = engine_undo(
            self._checkpoint(), self.components, n)
        if context_changing:
            assert plan_ctx is not None
            self._commit_context_revert(
                plan_ctx, head, target_seq=int(head_seq or 0),
                branch_head_event_id=pre_head, reason="undo")
        from deeparche.product.orch.actions.base import save_session
        save_session(self.host)
        remaining = len(self._checkpoint().get("revert_stack") or [])
        return UndoResult(
            view_epoch=int(timeline.view_epoch) + (1 if context_changing else 0),
            cursor=int(head_seq or 0),
            files_restored=list(restored), undo_depth=int(remaining),
            performed=True)

    # ---------------------------------------------------- branch info
    def _fork_meta(self) -> dict:
        try:
            for meta in self.session_mgr.list_sessions():
                if str(getattr(meta, "session_id", "")) == self.session_ref:
                    return {
                        "parent_session_id": str(getattr(
                            meta, "fork_parent_session_id", "") or ""),
                        "root_session_id": str(getattr(
                            meta, "fork_root_session_id", "") or ""),
                        "from_event_id": str(getattr(
                            meta, "forked_from_event_id", "") or ""),
                        "from_seq": int(getattr(
                            meta, "forked_at_seq", 0) or 0),
                        "name": str(getattr(meta, "fork_name", "") or ""),
                    }
        except Exception:                               # noqa: BLE001
            return {}
        return {}

    def branch_info(self, session_ref: str) -> BranchInfo:
        self._require_session(session_ref)
        meta = self._fork_meta()
        timeline, _journal = self._timeline()
        head = timeline.head()
        forked_at = int(meta.get("from_seq") or 0)
        inherited: dict[str, float] = {}
        branch: dict[str, float] = {}
        target_user_event_id: str | None = None
        target_user_seq = 0
        journal = self._event_journal()
        if journal is not None:
            events = list(journal.iter_events())
            if forked_at > 0:
                # inherited = 复制进来的 prefix 成本；
                # branch_cost = 本会话 own 累计（clone 成本 + fork 后新增）。
                inherited = cost_totals(
                    ev for ev in events
                    if int(ev.get("seq") or 0) < forked_at)
                branch = cost_totals(events)
            else:
                branch = cost_totals(events)
            # head fork 是完整物理克隆：会话级 keepalive 随复制进入新会话。
            # event fork 不携带 keepalive（复制时已清零，无事件坐标可裁切）。
            # keepalive 只从既有 cost_data entries 取数，不新建账本。
            if (bool(meta.get("parent_session_id"))
                    and not str(meta.get("from_event_id") or "")):
                keepalive = self._keepalive_totals(
                    self._parent_cost_data(
                        getattr(self.host, "cost_tracker", None),
                        self.session_ref))
                for unit, amount in keepalive.items():
                    inherited[unit] = inherited.get(unit, 0.0) + amount
                    branch[unit] = branch.get(unit, 0.0) + amount
            last_branch = next(
                (ev for ev in reversed(events)
                 if str(ev.get("kind") or "") == "sys_branch"), None)
            if last_branch is not None:
                payload = last_branch.get("payload") or {}
                raw_user = payload.get("target_user_event_id")
                target_user_event_id = (str(raw_user)
                                        if raw_user is not None else None)
                target_user_seq = int(
                    payload.get("target_user_seq") or 0)
        return BranchInfo(
            session_id=self.session_ref,
            is_fork=bool(meta.get("parent_session_id")),
            fork_parent_session_id=str(meta.get("parent_session_id") or ""),
            fork_root_session_id=str(meta.get("root_session_id") or ""),
            forked_from_event_id=str(meta.get("from_event_id") or ""),
            forked_at_seq=forked_at,
            fork_name=str(meta.get("name") or ""),
            cost_policy="own",
            inherited_cost=inherited,
            branch_cost=branch,
            revert_depth=len(self._checkpoint().get("revert_stack") or []),
            view_epoch=int(timeline.view_epoch),
            head_event_id=(head.event_id if head is not None else None),
            head_seq=int(head.seq if head is not None else 0),
            target_user_event_id=target_user_event_id,
            target_user_seq=int(target_user_seq))


__all__ = [
    "SCOPE_TO_ENGINE", "ENGINE_TO_SCOPE", "BRANCH_SCOPES",
    "BranchError", "BranchSessionInactive", "BranchPlanStale",
    "BranchRevertFailed", "BranchForkNotSettled",
    "BranchCheckpointNotCuttable", "BranchTargetError",
    "BranchTargetNotFound", "BranchTargetNotVisible", "BranchTargetNotSafe",
    "BranchTargetNotUserTurn",
    "BranchPoint", "BranchCut", "BranchPlan", "ForkResult",
    "RevertPlan", "RevertResult", "UndoResult", "BranchInfo",
    "SessionBranchService", "cost_totals",
]
