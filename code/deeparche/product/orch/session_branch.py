"""会话时间线分支领域服务（唯一 fork/revert/undo 语义入口）。

设计（PLAN-000399 / PROP-000095）：

- **单坐标**：一切以 EventLog 的 `event_id` / `seq` 为准；不读
  `messages_log` / `view_count` 反推坐标。
- **fork**：物理复制会话存储（PLAN-000449）——head 整库/整文件克隆；
  event 只复制 `seq <= boundary` 前缀（`SessionStore.clone_session_storage`
  + 隐藏 staging 改写 + `finalize_cloned_session` 原子发布；生产路径无
  logical 重建 fallback）；同时复制会话目录内状态（attachments/uploads、
  .state），终止 task 子会话递归物理复制并 remap；源会话与工作区不变
  （lease/.locks/附件锁/临时文件不复制）；源并行变更 stale fail-visible。
  不操作工作区文件；不提供 files/after/include-target。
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
from pathlib import Path
from typing import Any, Iterable

from deeparche.core.context import SessionWriteFence
from deeparche.product.orch.revert import (
    REVERT_JOURNAL_FIELD,
    TURN_PENDING_FIELD,
    IndexedTimeline,
    TimelineIndex,
    file_restore_status,
    new_revert_journal,
    recover_checkpoint_journal,
    resolve_checkpoint_target,
    revert_checkpoint,
    revert_target,
    revert_turns,
    segment_files,
    segment_gap,
    undo_entry_error,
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


class BranchPlanFenceLost(BranchPlanStale):
    """plan 的 session mutation fence 已丢失（PLAN-000455 T3）。

    无 mutation：旧 plan/被 abort 的 plan/外部 plan 一律不可 commit；
    调用方必须重新 plan（0 兼容，不做推断/复活）。
    """

    code = "plan_fence_lost"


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


class _DeferredCount:
    """按需求值的 int 兼容计数（plan 阶段不物化 cut.messages 全历史）。

    `to_dict()`/`int()`/格式化/比较时首次求值并缓存；fork plan 本身不读取
    `cut.messages`，因此不扫描全量 turn payload 计数。
    """

    __slots__ = ("_resolver", "_value")

    def __init__(self, resolver: Any) -> None:
        self._resolver = resolver
        self._value: int | None = None

    def _get(self) -> int:
        if self._value is None:
            self._value = int(self._resolver())
            self._resolver = None
        return int(self._value)

    def __int__(self) -> int:
        return self._get()

    def __index__(self) -> int:
        return self._get()

    def __bool__(self) -> bool:
        return bool(self._get())

    @staticmethod
    def _other(other: Any) -> Any:
        return other._get() if isinstance(other, _DeferredCount) else other

    def __eq__(self, other: object) -> bool:
        return self._get() == self._other(other)

    def __ne__(self, other: object) -> bool:
        return self._get() != self._other(other)

    def __lt__(self, other: Any) -> bool:
        return self._get() < self._other(other)

    def __le__(self, other: Any) -> bool:
        return self._get() <= self._other(other)

    def __gt__(self, other: Any) -> bool:
        return self._get() > self._other(other)

    def __ge__(self, other: Any) -> bool:
        return self._get() >= self._other(other)

    def __hash__(self) -> int:
        return hash(self._get())

    def __repr__(self) -> str:
        return repr(self._get())

    def __str__(self) -> str:
        return str(self._get())

    def __format__(self, spec: str) -> str:
        return format(self._get(), spec)

    def __add__(self, other: Any) -> int:
        return self._get() + self._other(other)

    def __radd__(self, other: Any) -> int:
        return self._other(other) + self._get()

    def __sub__(self, other: Any) -> int:
        return self._get() - self._other(other)

    def __rsub__(self, other: Any) -> int:
        return self._other(other) - self._get()

    def __mul__(self, other: Any) -> int:
        return self._get() * self._other(other)

    def __rmul__(self, other: Any) -> int:
        return self._other(other) * self._get()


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
    messages: int | _DeferredCount = 0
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
    """plan/commit 的不可变意图快照（plan_id + view/head 校验）。

    PLAN-000455 T3：`fence_id` / `expected_generation` 冻结该 plan 所属的
    session mutation fence（revert reservation 可跨 API 调用持有）；
    `fence` 是运行时释放句柄，不持久化、不进入任何投影/序列化。
    """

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
    fence_id: str | None = None
    expected_generation: int = 0
    fence: SessionWriteFence | None = field(
        default=None, repr=False, compare=False)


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
    report = SessionCostReport.from_events(events, owner="main")
    return {str(unit): float(money.amount)
            for unit, money in report.totals_by_unit.items()}


def _event_dict(event: Any) -> dict:
    """事件 → 可写 dict（保留 event_id/seq/kind/payload 原值）。"""
    if isinstance(event, dict):
        return copy.deepcopy(event)
    if hasattr(event, "to_dict"):
        return copy.deepcopy(event.to_dict())
    raise TypeError(f"无法复制事件对象: {type(event)!r}")


def _scan_event_prefix(journal: Any, boundary_seq: int, *,
                       need_ledger_projection: bool = False
                       ) -> dict[str, Any]:
    """窄读 prefix（kind/turn+recovery+compaction+控制）单源扫描。

    一次顺序流同时产出：
    - 可见 turn 流上的未配对 tool_call（DisplayProjector 分页投影单源）；
    - 展示投影口径的 message_count / count_is_estimate（有可见压缩窗）；
    - terminal-turn 窄成本输入（每个 user 轮只保留终态 assistant 的
      usage/step 字段；与 `terminal_turn_events` 语义等价，不保留全 prefix）；
    - 可选事件投影 ledger（源 durable checkpoint 缺 ledger 时的兜底）。
    """
    from deeparche.core.compaction import COMPACTION_KIND
    from deeparche.orch.transcript import (
        DisplayPageBase, DisplayProjector, PAGE_BASE_KINDS,
    )
    out: dict[str, Any] = {
        "pending": [],
        "message_count": 0,
        "count_is_estimate": False,
        "cost_events": [],
        "ledger_projection": {},
    }
    limit = int(boundary_seq)
    if limit <= 0:
        return out
    controls = journal.iter_events_by_kinds(
        PAGE_BASE_KINDS, after_seq=0, upto_seq=limit)
    base = DisplayProjector.extend_page_base(
        DisplayPageBase(), controls,
        resolve_seqs=journal.seqs_by_ids, through_seq=limit)
    pending: list[str] = out["pending"]
    cost_events: list[dict] = out["cost_events"]
    ledger_proj: dict[str, dict] = out["ledger_projection"]
    staged_assistant: dict | None = None

    def _flush_batch(batch: list[dict], start_seq: int) -> None:
        nonlocal staged_assistant
        records = DisplayProjector.project_page(
            batch, base, start_seq=start_seq)
        for rec in records:
            if not rec.visible:
                continue
            if rec.role == "control" or rec.kind == "notice":
                continue
            if rec.kind == COMPACTION_KIND:
                out["message_count"] += 1
                out["count_is_estimate"] = True
                continue
            if rec.kind != "turn":
                continue
            out["message_count"] += 1
            payload = rec.payload if isinstance(rec.payload, dict) else {}
            raw_turn = payload.get("turn")
            parts = (raw_turn.get("parts")
                     if isinstance(raw_turn, dict) else None) or ()
            if rec.role == "assistant":
                for part in parts:
                    if not isinstance(part, dict):
                        continue
                    if (part.get("type") == "tool_call"
                            and part.get("tool_call_id")):
                        pending.append(str(part.get("tool_call_id")))
            elif rec.role == "tool":
                for part in parts:
                    if not isinstance(part, dict):
                        continue
                    if (part.get("type") == "tool_result"
                            and part.get("tool_call_id")):
                        cid = str(part.get("tool_call_id"))
                        if cid in pending:
                            pending.remove(cid)
        for ev in batch:
            if str(ev.get("kind") or "") != "turn":
                continue
            payload = ev.get("payload") or {}
            if not isinstance(payload, dict):
                continue
            turn = payload.get("turn") or {}
            if not isinstance(turn, dict):
                continue
            role = str(turn.get("role") or "")
            if role == "user":
                if staged_assistant is not None:
                    cost_events.append(staged_assistant)
                    staged_assistant = None
                cost_events.append({
                    "event_id": str(ev.get("event_id") or ""),
                    "kind": "turn",
                    "payload": {"turn": {"role": "user"}},
                })
            elif role == "assistant":
                usage_raw = payload.get("usage")
                if not isinstance(usage_raw, dict):
                    continue
                compact: dict[str, Any] = {
                    "event_id": str(ev.get("event_id") or ""),
                    "kind": "turn",
                    "payload": {
                        "turn": {"role": "assistant"},
                        "usage": usage_raw,
                    },
                }
                for key in ("step_usages", "step_pricing",
                            "step_reported_cost"):
                    if key in payload:
                        compact["payload"][key] = payload.get(key)
                staged_assistant = compact
                if need_ledger_projection:
                    parts = turn.get("parts") or []
                    has_tool_call = any(
                        isinstance(part, dict)
                        and part.get("type") == "tool_call"
                        for part in parts)
                    if not has_tool_call:
                        steps = payload.get("step_usages")
                        last = (steps[-1] if isinstance(steps, list)
                                and steps else usage_raw)
                        rec: dict[str, Any] = {
                            "total": usage_raw,
                            "last": last,
                        }
                        if "context_window" in payload:
                            rec["context_window"] = payload.get(
                                "context_window")
                        if isinstance(steps, list) and steps:
                            rec["step_usages"] = steps
                        eid = str(ev.get("event_id") or "")
                        if eid:
                            ledger_proj[eid] = rec

    batch: list[dict] = []
    start_seq = 0
    for ev in journal.iter_events_by_kinds(
            ("turn", "sys_recovery", "sys_compaction"),
            after_seq=0, upto_seq=limit):
        if not batch:
            start_seq = int(ev.get("seq") or 0)
        batch.append(ev)
        if len(batch) >= 256:
            _flush_batch(batch, start_seq)
            batch = []
    if batch:
        _flush_batch(batch, start_seq)
    if staged_assistant is not None:
        cost_events.append(staged_assistant)
    return out


def _filter_usage_ledger_by_seq(ledger: dict | None, journal: Any,
                                boundary_seq: int) -> dict:
    """只保留 seq <= boundary 的 usage_ledger 条目（event_id->seq 索引）。"""
    if not isinstance(ledger, dict) or not ledger:
        return {}
    keys = [str(eid) for eid in ledger if str(eid or "")]
    seqs = journal.seqs_by_ids(keys) if keys else {}
    if not isinstance(seqs, dict):
        seqs = dict(seqs)
    out: dict[str, dict] = {}
    limit = int(boundary_seq)
    for eid, rec in ledger.items():
        if not isinstance(rec, dict):
            continue
        seq = seqs.get(str(eid))
        if (isinstance(seq, int) and not isinstance(seq, bool)
                and int(seq) <= limit):
            out[str(eid)] = copy.deepcopy(rec)
    return out


def _cut_checkpoint(checkpoint: dict | None, boundary_seq: int) -> dict:
    """按 boundary 物理裁切 checkpoint 的 seq 坐标状态。

    - `turns` / `points`：只保留 `seq <= boundary`；
    - `revert_stack`：只保留 target/branch_head 都在 prefix 内的条目；
    - **不继承**父会话 in-flight 事务状态（`revert_journal` /
      `turn_snapshot_pending`）——fork 能力按 cut 内持久状态复制；
    - 没有可判定 seq 的条目 ⇒ fail-visible（旧/损坏坐标，不猜裁切）。
    """
    cp = copy.deepcopy(checkpoint or {})
    cp.pop(REVERT_JOURNAL_FIELD, None)
    cp.pop(TURN_PENDING_FIELD, None)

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


def _new_hidden_staging_id() -> str:
    """产品 head 物理 fork 的隐藏 staging sid（`.` 前缀不被 list/scan 看见）。"""
    return f".staging-{uuid.uuid4().hex}"


def _staged_snapshot_values(store: Any, staging_id: str,
                            source_id: str) -> dict[str, Any]:
    """读取 staging 中复制自源的 A/B/D（平台公开 staged read）。"""
    reader = getattr(store, "read_staged_snapshot", None)
    if not callable(reader):
        raise BranchSessionInactive(
            "会话存储缺少 read_staged_snapshot（SessionStore 契约）——"
            "拒绝读取分叉 staging")
    snapshot = reader(str(staging_id), source_id=str(source_id))
    meta = snapshot.meta
    fork = {
        "parent_session_id": str(meta.fork_parent_session_id or ""),
        "root_session_id": str(meta.fork_root_session_id or ""),
        "from_event_id": str(meta.forked_from_event_id or ""),
        "from_seq": int(meta.forked_at_seq or 0),
        "name": str(meta.fork_name or ""),
    }
    return {
        "name": str(meta.name or ""),
        "created_at": float(meta.created_at or 0.0),
        "message_count": int(meta.message_count or 0),
        "count_is_estimate": bool(meta.count_is_estimate),
        "system_prompt": str(snapshot.state.system_prompt or ""),
        "system_spec": snapshot.state.system_spec,
        "checkpoint": dict(snapshot.state.checkpoint or {}),
        "cost_data": dict(snapshot.derived.cost_data or {}),
        "fork": fork if any(fork.values()) else {},
    }


def _fork_snapshot(captured: dict[str, Any], target_id: str) -> Any:
    """产品捕获值 → 平台 typed fork 快照（A/B/D 语义 DTO）。"""
    from deeparche.orch.session import (
        SessionDerivedWrite,
        SessionMetaWrite,
        SessionSnapshot,
        SessionStateWrite,
        derive_session_fork,
        derive_session_identity,
    )

    checkpoint = captured.get("checkpoint")
    checkpoint = (copy.deepcopy(checkpoint)
                  if isinstance(checkpoint, dict) else {})
    fork = captured.get("fork")
    fork = copy.deepcopy(fork) if isinstance(fork, dict) else {}
    was_created = captured.get("created_at")
    try:
        created = (float(was_created)
                   if was_created and float(was_created) > 0 else 0.0)
    except (TypeError, ValueError):
        created = 0.0
    spec = captured.get("system_spec")
    meta = SessionMetaWrite(
        session_id=str(target_id),
        name=str(captured.get("name") or ""),
        role="default",
        created_at=created,
        last_active=0.0,
        message_count=max(0, int(captured.get("message_count") or 0)),
        count_is_estimate=bool(captured.get("count_is_estimate")),
        **derive_session_identity(checkpoint).to_dict(),
        **derive_session_fork(fork).to_dict(),
    )
    return SessionSnapshot(
        meta=meta,
        state=SessionStateWrite(
            system_prompt=str(captured.get("system_prompt") or ""),
            system_spec=(copy.deepcopy(spec)
                         if isinstance(spec, dict) else None),
            checkpoint=checkpoint),
        derived=SessionDerivedWrite(
            cost_data=copy.deepcopy(captured.get("cost_data") or {})),
    )


def _task_ref_transform(remap: dict[str, str]) -> Any:
    """task 子会话引用定向重映射（staging 事件 transform 回调）。"""
    if not remap:
        return None
    from deeparche.orch.session import EventTransform

    def _rewrite(_kind: str, payload: dict) -> dict | None:
        rewritten = _rewrite_task_refs({"payload": payload}, remap)
        new_payload = rewritten.get("payload")
        return new_payload if isinstance(new_payload, dict) else None

    return EventTransform(
        rewrite=_rewrite,
        prefilter_tokens=tuple(str(old) for old in remap),
    )


def _epoch_event_writes(epoch_event: Any) -> tuple[Any, ...]:
    """空前缀 fork 的规范 epoch 事件（平台 append_events 写入）。"""
    if not isinstance(epoch_event, dict):
        return ()
    from deeparche.orch.session import EventWrite

    payload = epoch_event.get("payload")
    return (EventWrite(
        seq=int(epoch_event.get("seq") or 1),
        event_id=str(epoch_event.get("event_id") or ""),
        kind=str(epoch_event.get("kind") or "epoch"),
        payload=dict(payload) if isinstance(payload, dict) else {},
        ts=str(epoch_event.get("ts") or ""),
    ),)


def _apply_staged_fork(store: Any, staging_id: str, target_id: str, *,
                       captured: dict[str, Any],
                       remap: dict[str, str]) -> None:
    """产品 fork 语义 → 平台 staging typed mutation（A/B/D + 定向事件）。"""
    rewrite = getattr(store, "rewrite_staged_session", None)
    if not callable(rewrite):
        raise BranchSessionInactive(
            "会话存储缺少 rewrite_staged_session（SessionStore 契约）——"
            "拒绝复制会话状态")
    rewrite(
        str(staging_id),
        target_id=str(target_id),
        snapshot=_fork_snapshot(captured, str(target_id)),
        event_transform=_task_ref_transform(remap),
        append_events=_epoch_event_writes(captured.get("epoch_event")),
    )


def abort_branch_plan(plan: BranchPlan | None) -> None:
    """放弃未提交的分支计划（PLAN-000455 T3；幂等）。

    释放 plan 持有的 session mutation fence reservation；commit 已释放后
    再调用是 no-op。没有 reservation 的 plan 不做推断、直接忽略。
    """
    if plan is None:
        return
    fence = getattr(plan, "fence", None)
    plan.fence = None
    if fence is not None:
        fence.release()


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

    # ------------------------------------------ 会话写栅栏（PLAN-000455 T3）
    def _begin_mutation(self, owner: str) -> SessionWriteFence:
        """取得本次结构操作的 session mutation fence（成功即推进 generation）。"""
        begin = getattr(self.context, "begin_session_mutation", None)
        if not callable(begin):
            raise BranchError(
                "当前 Context 不支持会话写栅栏（ContextManager 契约缺失）")
        return begin(owner)

    def _attach_plan_fence(self, plan: BranchPlan,
                           fence: SessionWriteFence) -> BranchPlan:
        plan.fence = fence
        plan.fence_id = str(fence.fence_id)
        plan.expected_generation = int(fence.generation)
        return plan

    def _require_plan_fence(self, plan: BranchPlan) -> None:
        """commit 前校验 plan 仍持有当前 Context 的 active fence。"""
        fence = getattr(plan, "fence", None)
        active = getattr(self.context, "active_session_fence", None)
        if (fence is None
                or not getattr(plan, "fence_id", None)
                or active is None
                or str(getattr(active, "fence_id", ""))
                != str(plan.fence_id)
                or str(getattr(active, "context_id", ""))
                != str(getattr(fence, "context_id", ""))
                or int(getattr(self.context, "session_generation", 0))
                != int(plan.expected_generation)):
            raise BranchPlanFenceLost(
                "分支计划已失去会话写栅栏（已提交/被替代/会话已替换）"
                "——请重新生成计划")

    def abort_branch_plan(self, plan: BranchPlan | None) -> None:
        """放弃未提交计划（幂等；服务面/命令面 abort 收口共用）。"""
        abort_branch_plan(plan)

    def _release_plan_fence(self, plan: BranchPlan) -> None:
        """commit 结束（成功/失败）释放 reservation；幂等。"""
        fence = getattr(plan, "fence", None)
        plan.fence = None
        if fence is not None:
            fence.release()

    def _timeline_view(self) -> tuple[Any, Any]:
        """索引化时间线视图（fork/revert 计划与 fresh 校验共用；无全量事件）。"""
        journal = self._event_journal()
        if journal is not None:
            flush = getattr(self.context, "flush_event_journal", None)
            if callable(flush):
                flush()
            return IndexedTimeline(journal), journal
        return TimelineIndex.from_events(
            getattr(self.context, "events", ()) or ()), None

    def _checkpoint(self) -> dict:
        return (getattr(self.session, "checkpoint", None) or {})

    def _view_epoch(self) -> int:
        return int(self._timeline_view()[0].view_epoch)

    def _windows_head(self):
        journal = self._event_journal()
        if journal is not None:
            return (journal.latest_seq() or 0)
        events = list(getattr(self.context, "events", ()) or ())
        return int(events[-1].seq) if events else 0

    # ------------------------------------------------------ 目标解析
    def _resolve_event_with_view(
            self, timeline: Any, journal: Any, eid: str) -> BranchPoint:
        if journal is not None and isinstance(timeline, IndexedTimeline):
            from deeparche.orch.event_journal import EventNotFoundError
            try:
                event = journal.get_event(eid)
            except EventNotFoundError as exc:
                raise BranchTargetNotFound(
                    f"目标事件不存在: {eid}", eid) from exc
            node, visible_event = timeline.probe_event(event)
            if node is None:
                if not visible_event:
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

    def resolve_event(self, session_ref: str,
                      event_id: str) -> BranchPoint:
        self._require_session(session_ref)
        self._require_active()
        eid = str(event_id or "")
        if not eid:
            raise BranchTargetNotFound("目标事件为空", eid or None)
        timeline, journal = self._timeline_view()
        return self._resolve_event_with_view(timeline, journal, eid)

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

    def _point_for(self, timeline: Any,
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

    def _head_fields(self, timeline: Any
                     ) -> tuple[str | None, int]:
        head = timeline.head()
        return ((head.event_id, head.seq) if head is not None
                else (None, 0))

    def _source_window_id(self) -> str | None:
        window = getattr(self.context, "context_window", None)
        return str(window.window_id) if window is not None else None

    def _turn_cut_from_view(self, timeline: Any, n: int) -> BranchCut:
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
            messages=_DeferredCount(
                lambda seq=int(final["target_seq"]):
                timeline.visible_after(seq)),
            target_user_event_id=user_id,
            target_user_seq=user_seq)

    def _turn_cut(self, n: int) -> BranchCut:
        self._require_active()
        timeline, _journal = self._timeline_view()
        return self._turn_cut_from_view(timeline, n)

    def _checkpoint_cut_from_view(self, timeline: Any,
                                  label: str) -> BranchCut:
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
            restore_hash=resolved["hash"] or "",
            messages=_DeferredCount(
                lambda seq=int(resolved["target_seq"]):
                timeline.visible_after(seq)))

    def _checkpoint_cut(self, label: str) -> BranchCut:
        self._require_active()
        timeline, _journal = self._timeline_view()
        return self._checkpoint_cut_from_view(timeline, label)

    def _event_cut_from_view(self, timeline: Any, journal: Any,
                             event_id: str) -> BranchCut:
        """user turn start 的 cut-before（目标 user event 及其后全部隐藏）。

        `target_event_id` 是实际 cut boundary（previous visible），
        `target_user_event_id` 是用户选择的 user turn start。
        """
        eid = str(event_id or "")
        if not eid:
            raise BranchTargetNotFound("目标事件为空", eid or None)
        point = self._resolve_event_with_view(timeline, journal, eid)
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
            messages=_DeferredCount(
                lambda seq=int(boundary_seq):
                timeline.visible_after(seq)),
            target_user_event_id=point.event_id,
            target_user_seq=int(point.seq))

    def _event_cut(self, event_id: str) -> BranchCut:
        self._require_active()
        eid = str(event_id or "")
        if not eid:
            raise BranchTargetNotFound("目标事件为空", eid or None)
        timeline, journal = self._timeline_view()
        return self._event_cut_from_view(timeline, journal, eid)

    # ---------------------------------------------------------- fork
    def _head_cut_from_timeline(self, timeline: Any) -> BranchCut:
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

    def _head_cut(self) -> BranchCut:
        self._require_active()
        timeline, _journal = self._timeline_view()
        return self._head_cut_from_timeline(timeline)

    def _fork_plan_from(self, timeline: Any, cut: BranchCut,
                        fence: SessionWriteFence) -> BranchPlan:
        head_id, head_seq = self._head_fields(timeline)
        plan = BranchPlan(
            plan_id=f"branch-{uuid.uuid4().hex[:12]}",
            session_ref=self.session_ref, operation="fork", cut=cut,
            expected_view_epoch=int(timeline.view_epoch),
            expected_head_event_id=head_id,
            expected_max_seq=int(timeline.max_seq),
            metadata={"head_event_id": head_id, "head_seq": int(head_seq)})
        return self._attach_plan_fence(plan, fence)

    def plan_fork(self, session_ref: str,
                  cut: BranchCut | None = None) -> BranchPlan:
        """fork 计划：短 fence 内取快照（commit 结束释放 reservation）。

        同一 Context 已有 active fence（如未提交的 revert plan）⇒
        SessionMutationBusy（不排队）；caller 必须先 abort/commit。
        """
        self._require_session(session_ref)
        self._require_active()
        self._ensure_journal_settled()
        fence = self._begin_mutation("session_branch.fork")
        try:
            timeline, _journal = self._timeline_view()
            actual = (cut if cut is not None
                      else self._head_cut_from_timeline(timeline))
            return self._fork_plan_from(timeline, actual, fence)
        except BaseException:
            fence.release()
            raise

    def plan_fork_event(self, session_ref: str,
                        event_id: str) -> BranchPlan:
        self._require_session(session_ref)
        self._require_active()
        self._ensure_journal_settled()
        fence = self._begin_mutation("session_branch.fork")
        try:
            timeline, journal = self._timeline_view()
            cut = self._event_cut_from_view(timeline, journal, event_id)
            return self._fork_plan_from(timeline, cut, fence)
        except BaseException:
            fence.release()
            raise

    def plan_fork_head(self, session_ref: str) -> BranchPlan:
        self._require_session(session_ref)
        self._require_active()
        self._ensure_journal_settled()
        fence = self._begin_mutation("session_branch.fork")
        try:
            timeline, _journal = self._timeline_view()
            cut = self._head_cut_from_timeline(timeline)
            return self._fork_plan_from(timeline, cut, fence)
        except BaseException:
            fence.release()
            raise

    def _check_plan_fresh(self, plan: BranchPlan) -> Any:
        timeline, _journal = self._timeline_view()
        head_id = (timeline.head().event_id if timeline.head() else None)
        if (int(timeline.view_epoch) != int(plan.expected_view_epoch)
                or int(timeline.max_seq) != int(plan.expected_max_seq)
                or head_id != plan.expected_head_event_id):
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
        if not isinstance(loaded, dict):
            return None
        archive = loaded.pop("event_archive", None)
        if archive is not None:
            try:
                archive.close()
            except Exception:                           # noqa: BLE001
                pass
        return loaded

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
            except Exception:                           # noqa: BLE001
                pass
        store = getattr(self.session_mgr, "_store", None)
        store_delete = getattr(store, "delete", None)
        if callable(store_delete):
            try:
                store_delete(session_id)
            except Exception:                           # noqa: BLE001
                pass
        sessions_dir = getattr(self.session_mgr, "sessions_dir", None)
        if sessions_dir:
            safe = (str(session_id).replace("/", "_")
                    .replace("\\", "_").replace("..", "_"))
            path = Path(sessions_dir) / safe
            if path.exists():
                try:
                    import shutil
                    shutil.rmtree(path, ignore_errors=True)
                except Exception:                       # noqa: BLE001
                    pass

    def _capture_head_runtime(self) -> dict[str, Any]:
        """捕获源 runtime durable 值（head 保持父值语义；不依赖源 DB 已保存）。"""
        context = self.context
        flush = getattr(context, "flush_event_journal", None)
        if callable(flush):
            flush()
        journal = self._event_journal()
        if journal is not None:
            journal.flush()
        checkpoint = copy.deepcopy(self._checkpoint())
        if not isinstance(checkpoint, dict):
            checkpoint = {}
        # PLAN-000500 G2：fork 只复制 cut 内持久能力；in-flight 事务状态不继承。
        checkpoint.pop(REVERT_JOURNAL_FIELD, None)
        checkpoint.pop(TURN_PENDING_FIELD, None)
        usage: dict = {}
        exporter = getattr(context, "export_usage", None)
        if callable(exporter):
            raw_usage = exporter()
            if isinstance(raw_usage, dict) and raw_usage:
                usage = copy.deepcopy(raw_usage)
        if not usage:
            usage = copy.deepcopy(
                dict(checkpoint.get("usage_ledger") or {}))
        checkpoint["usage_ledger"] = copy.deepcopy(usage)
        lister = getattr(context, "list_persistent", None)
        if callable(lister):
            try:
                checkpoint["persistent"] = copy.deepcopy(
                    list(lister() or ()))
            except Exception:                           # noqa: BLE001
                pass
        events = tuple(getattr(context, "events", ()) or ())
        count = 0
        estimate = False
        if events:
            from deeparche.orch.transcript import (
                DisplayProjector, conversation_count)
            count = int(conversation_count(
                DisplayProjector.project(events)))
            estimate = bool(
                getattr(context, "context_window", None) is not None)
        else:
            mlog = getattr(self.host, "messages_log", None)
            if isinstance(mlog, list):
                count = len(mlog)
            estimate = False
        system_prompt = str(
            getattr(self.session, "system_message", "") or "")
        if not system_prompt:
            system_prompt = str(
                getattr(context, "system_message", "") or "")
        spec = getattr(self.session, "system_spec", None)
        if spec is not None:
            if hasattr(spec, "to_dict"):
                spec = spec.to_dict()
            elif isinstance(spec, dict):
                spec = copy.deepcopy(spec)
            else:
                spec = None
        if spec is None:
            ctx_spec = getattr(context, "spec", None)
            if ctx_spec is not None:
                if hasattr(ctx_spec, "to_dict"):
                    spec = ctx_spec.to_dict()
                elif isinstance(ctx_spec, dict):
                    spec = copy.deepcopy(ctx_spec)
        cost: dict = {}
        tracker = getattr(self.host, "cost_tracker", None)
        if tracker is not None:
            to_dict = getattr(tracker, "to_dict", None)
            if callable(to_dict):
                raw = to_dict()
                if isinstance(raw, dict) and raw:
                    # to_dict 每次返回全新 dict（序列化结构）；后续只做
                    # json 写入或 restore_from 读取，无需再深拷贝大账本。
                    cost = raw
        return {
            "checkpoint": checkpoint,
            "usage_ledger": copy.deepcopy(usage),
            "cost_data": cost,
            "message_count": int(count),
            "count_is_estimate": bool(estimate),
            "system_prompt": system_prompt,
            "system_spec": spec,
        }

    def _close_journal_quiet(self, journal: Any) -> None:
        if journal is None:
            return
        try:
            journal.close()
        except Exception:                               # noqa: BLE001
            pass

    def _copy_task_children_physical(
            self, refs: list[str], *, new_parent: str, root: str,
            lineage: list[str], active: set[str], cleanup_ids: list[str],
            sessions_dir: Any, seen: set[str] | None = None,
            ) -> tuple[dict[str, str], int]:
        """terminal task 子会话物理 clone + remap（active/in-flight 跳过）。"""
        from deeparche.product.orch.session_store import fork_session_state

        remap: dict[str, str] = {}
        sidecars = 0
        seen = set(seen or ())
        clone = getattr(self.session_mgr, "clone_session_storage", None)
        finalize = getattr(self.session_mgr, "finalize_cloned_session", None)
        if not callable(clone) or not callable(finalize):
            raise BranchSessionInactive(
                "会话存储缺少 clone/finalize（SessionStore 契约）——"
                "拒绝复制任务子会话")
        open_journal = getattr(self.session_mgr, "open_journal", None)
        if not callable(open_journal):
            raise BranchSessionInactive(
                "会话存储缺少 open_journal（SessionStore 契约）——"
                "拒绝复制任务子会话")
        load_detail = getattr(self.session_mgr, "load_detail", None)
        for old_child in refs:
            if old_child in remap or old_child in seen:
                continue
            if old_child in active:
                continue
            detail = (load_detail(old_child)
                      if callable(load_detail) else None)
            if not isinstance(detail, dict):
                continue
            cp = detail.get("checkpoint")
            if not isinstance(cp, dict) or cp.get("agent_type") != "subagent":
                continue
            if str(cp.get("status") or "") in (
                    "running", "pending", "in_progress"):
                continue
            old_journal = open_journal(old_child, read_only=True)
            try:
                nested_refs = _task_child_refs(
                    old_journal.iter_events_by_kinds(
                        ("sys_subagent_result",)))
            finally:
                self._close_journal_quiet(old_journal)
            new_child = self._allocate_child_session_id(new_parent)
            child_remap, child_sidecars = (
                self._copy_task_children_physical(
                    nested_refs, new_parent=new_child, root=root,
                    lineage=[*lineage, new_child], active=active,
                    cleanup_ids=cleanup_ids, sessions_dir=sessions_dir,
                    seen=seen | {old_child}))
            staging_child = _new_hidden_staging_id()
            cleanup_ids.append(staging_child)
            clone(old_child, staging_child, through_seq=None)
            state_copied = int(fork_session_state(
                str(sessions_dir), old_child, staging_child, strict=True,
                metadata_session_id=new_child))
            durable = _staged_snapshot_values(
                self.session_mgr, staging_child, old_child)
            cp_new = copy.deepcopy(cp)
            cp_new.update({
                "parent": new_parent, "root": root,
                "lineage": list(lineage), "agent_type": "subagent",
            })
            detail_meta = detail.get("meta")
            count_val = (getattr(detail_meta, "message_count", None)
                         if detail_meta is not None else None)
            if count_val is None:
                count_val = durable.get("message_count") or 0
            estimate_val = (getattr(detail_meta, "count_is_estimate", None)
                            if detail_meta is not None else None)
            if estimate_val is None:
                estimate_val = durable.get("count_is_estimate", True)
            captured_child = {
                "name": (durable.get("name")
                         or str(getattr(detail_meta, "name", "") or "")),
                "created_at": durable.get("created_at") or None,
                "system_prompt": durable.get("system_prompt") or "",
                "system_spec": durable.get("system_spec"),
                "cost_data": copy.deepcopy(durable.get("cost_data") or {}),
                "checkpoint": cp_new,
                "message_count": max(0, int(count_val)),
                "count_is_estimate": bool(estimate_val),
                "fork": copy.deepcopy(durable.get("fork") or {}),
            }
            _apply_staged_fork(
                self.session_mgr, staging_child, new_child,
                captured=captured_child, remap=child_remap)
            finalize(staging_child, new_child)
            cleanup_ids.append(new_child)
            sidecars += state_copied + child_sidecars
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

    def _capture_host_state(self, *,
                            cost_snapshot: dict | None = None) -> dict:
        tracker = getattr(self.host, "cost_tracker", None)
        cost_data = None
        if cost_snapshot is not None:
            cost_data = cost_snapshot
        elif tracker is not None:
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
            "messages_log": (list(self.messages_log)
                             if isinstance(self.messages_log, list)
                             else None),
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
            snapshot = state.get("messages_log")
            if isinstance(self.messages_log, list) and isinstance(
                    snapshot, list):
                self.messages_log[:] = list(snapshot)
        except Exception:                               # noqa: BLE001
            pass

    def commit_fork(self, plan: BranchPlan) -> ForkResult:
        if plan.operation != "fork":
            raise BranchError(f"非法 fork 计划: {plan.operation!r}")
        if plan.session_ref != self.session_ref:
            # 旧会话计划不可提交；释放 reservation，避免跨会话泄漏。
            abort_branch_plan(plan)
            raise BranchPlanStale("fork 计划与会话不匹配")
        self._require_active()
        try:
            self._require_plan_fence(plan)
            self._ensure_journal_settled()
            timeline = self._check_plan_fresh(plan)
            journal = self._event_journal()
            if journal is None:
                raise BranchSessionInactive(
                    "当前会话尚未建立事件真源（无 EventJournal）——拒绝分叉")
            journal.flush()
            # event fork：target_event_id 是实际 cut boundary（最后保留事件），
            # 前缀必须包含 boundary 本身；head fork：target_seq = max_seq+1。
            boundary_seq = int(plan.cut.target_seq)
            if plan.cut.mode == "head":
                return self._commit_fork_head(plan, timeline, boundary_seq)
            return self._commit_fork_event(plan, timeline, boundary_seq)
        finally:
            # 短 fence：commit 结束（成功/失败）释放；abort 幂等。
            self._release_plan_fence(plan)

    def _commit_fork_event(self, plan: BranchPlan, timeline: Any,
                           boundary_seq: int) -> ForkResult:
        """event fork 物理实现：clone(prefix) + 窄读精确变换 + 正常加载。"""
        old_sid = self.session_ref
        journal = self._event_journal()
        if journal is None:
            raise BranchSessionInactive(
                "当前会话尚未建立事件真源（无 EventJournal）——拒绝分叉")
        checkpoint_now = self._checkpoint()
        if not isinstance(checkpoint_now, dict):
            checkpoint_now = {}
        source_ledger = checkpoint_now.get("usage_ledger")
        need_ledger_projection = (
            not isinstance(source_ledger, dict) or not source_ledger)
        scan = _scan_event_prefix(
            journal, int(boundary_seq),
            need_ledger_projection=need_ledger_projection)
        pending = list(scan.get("pending") or [])
        if pending:
            raise BranchForkNotSettled(
                "fork 前缀存在未配对工具调用（half-closed tool call："
                f"{', '.join(pending)}）——拒绝把半闭合调用带入新会话")
        fork_seq = (int(boundary_seq) + 1
                    if plan.cut.target_event_id is not None else 1)
        forked_from = (plan.cut.point.event_id
                       if plan.cut.point is not None else None)
        parent_meta = self._parent_session_meta(old_sid)
        parent_name = str(getattr(parent_meta, "name", "") or "")
        parent_created = float(
            getattr(parent_meta, "created_at", 0.0) or 0.0)
        parent_fork_meta = self._parent_fork_meta(old_sid)
        root = (str(parent_fork_meta.get("root_session_id") or "")
                or old_sid)
        fork_block = {
            "parent_session_id": old_sid,
            "root_session_id": root,
            "from_event_id": forked_from,
            "from_seq": int(fork_seq),
            "name": parent_name,
        }
        ledger_src = source_ledger
        if not isinstance(ledger_src, dict) or not ledger_src:
            ledger_src = scan.get("ledger_projection") or {}
        usage_ledger = _filter_usage_ledger_by_seq(
            ledger_src, journal, int(boundary_seq))
        checkpoint = _cut_checkpoint(checkpoint_now, int(boundary_seq))
        checkpoint["usage_ledger"] = usage_ledger
        lister = getattr(self.context, "list_persistent", None)
        if callable(lister):
            try:
                checkpoint["persistent"] = copy.deepcopy(
                    list(lister() or ()))
            except Exception:                           # noqa: BLE001
                pass
        tracker = getattr(self.host, "cost_tracker", None)
        runtime_cost_raw: dict | None = None
        if tracker is not None:
            to_dict = getattr(tracker, "to_dict", None)
            if callable(to_dict):
                raw = to_dict()
                if isinstance(raw, dict) and raw:
                    runtime_cost_raw = raw
        if runtime_cost_raw is not None:
            parent_cost = runtime_cost_raw
        else:
            parent_cost = self._parent_cost_data(tracker, old_sid)
        from deeparche.orch.session import rebuild_cost_data
        fork_cost = rebuild_cost_data(
            parent_cost, list(scan.get("cost_events") or []),
            preserve_cache_on_empty=False, include_keepalive=False)
        system_prompt = str(
            getattr(self.session, "system_message", "") or "")
        if not system_prompt:
            system_prompt = str(
                getattr(self.context, "system_message", "") or "")
        epoch_system = str(
            getattr(self.context, "system_message", "") or "")
        if not epoch_system:
            epoch_system = system_prompt
        spec = getattr(self.session, "system_spec", None)
        if spec is not None:
            if hasattr(spec, "to_dict"):
                spec = spec.to_dict()
            elif isinstance(spec, dict):
                spec = copy.deepcopy(spec)
            else:
                spec = None
        if spec is None:
            ctx_spec = getattr(self.context, "spec", None)
            if ctx_spec is not None:
                if hasattr(ctx_spec, "to_dict"):
                    spec = ctx_spec.to_dict()
                elif isinstance(ctx_spec, dict):
                    spec = copy.deepcopy(ctx_spec)
        message_count = int(scan.get("message_count") or 0)
        count_is_estimate = bool(scan.get("count_is_estimate"))
        active_tasks = self._active_task_ids()
        from deeparche.orch.session import new_session_id
        new_sid = new_session_id()
        clone = getattr(self.session_mgr, "clone_session_storage", None)
        finalize = getattr(self.session_mgr, "finalize_cloned_session", None)
        if not callable(clone) or not callable(finalize):
            raise BranchSessionInactive(
                "会话存储缺少 clone/finalize（SessionStore 契约）——"
                "拒绝分叉（不做生产 logical fallback）")
        sessions_dir = getattr(self.session_mgr, "sessions_dir", None)
        if not sessions_dir:
            raise BranchSessionInactive(
                "会话存储缺少 sessions_dir——拒绝分叉")
        from deeparche.product.orch.session_store import fork_session_state

        cleanup_ids: list[str] = []
        new_lease = None
        acquired_new = False
        old_state: dict | None = None
        new_context = None
        loaded = None
        old_context = self.context
        old_loop = self.loop
        state_copied = 0
        child_sidecars = 0
        cursor = 0
        try:
            staging_id = _new_hidden_staging_id()
            cleanup_ids.append(staging_id)
            clone_result = clone(
                old_sid, staging_id, through_seq=int(boundary_seq))
            events_copied = int(
                getattr(clone_result, "events_copied", 0) or 0)
            max_seq = int(getattr(clone_result, "max_seq", 0) or 0)
            if max_seq != int(boundary_seq):
                raise BranchPlanStale(
                    "fork 前缀快照边界不一致（可能源会话并发变更）："
                    f"预期 max_seq={int(boundary_seq)}，实际 {max_seq}")
            cursor = max(0, max_seq)
            state_copied = int(fork_session_state(
                str(sessions_dir), old_sid, staging_id, strict=True,
                metadata_session_id=new_sid))
            refs = _task_child_refs(journal.iter_events_by_kinds(
                ("sys_subagent_result",), after_seq=0,
                upto_seq=int(boundary_seq)))
            remap, child_sidecars = self._copy_task_children_physical(
                refs, new_parent=new_sid, root=root, lineage=[new_sid],
                active=active_tasks, cleanup_ids=cleanup_ids,
                sessions_dir=sessions_dir, seen={old_sid})
            epoch_event = None
            if events_copied == 0:
                import time as _time
                from deeparche.core.context import Epoch
                ts = _time.strftime(
                    "%Y-%m-%dT%H:%M:%SZ", _time.gmtime())
                epoch_event = {
                    "event_id": f"evt-{1:06d}-{uuid.uuid4().hex[:8]}",
                    "seq": 1,
                    "kind": "epoch",
                    "payload": {
                        "epoch_id": Epoch.create(
                            epoch_system, []).epoch_id,
                        "system": epoch_system,
                        "tools": [],
                    },
                    "ts": ts,
                }
            captured_parent = {
                "name": parent_name,
                "created_at": (parent_created if parent_created > 0
                               else None),
                "system_prompt": system_prompt,
                "system_spec": spec,
                "cost_data": fork_cost,
                "checkpoint": checkpoint,
                "message_count": message_count,
                "count_is_estimate": count_is_estimate,
                "fork": fork_block,
                "epoch_event": epoch_event,
            }
            _apply_staged_fork(
                self.session_mgr, staging_id, new_sid,
                captured=captured_parent, remap=remap)
            finalize(staging_id, new_sid)
            cleanup_ids.append(new_sid)
            acquire = getattr(self.session_mgr, "acquire_writer", None)
            if callable(acquire):
                held = getattr(self.session_mgr, "writer_lease", None)
                already = (bool(held(new_sid) is not None)
                           if callable(held) else False)
                new_lease = acquire(new_sid)
                acquired_new = not already
            loader_at = getattr(self.session_mgr, "load_window_at", None)
            if not callable(loader_at):
                raise BranchSessionInactive(
                    "会话存储缺少 load_window_at（SessionStore 契约）")
            load_seq = int(boundary_seq) if events_copied > 0 else 1
            loaded_at = loader_at(new_sid, int(load_seq))
            if not isinstance(loaded_at, dict):
                raise BranchError(
                    "fork 目标会话加载失败（load_window_at 返回空）")
            detail_loader = getattr(self.session_mgr, "load_detail", None)
            detail = (detail_loader(new_sid)
                      if callable(detail_loader) else None)
            if not isinstance(detail, dict):
                raise BranchError("fork 目标会话元数据读取失败")
            events = list(loaded_at.get("events") or [])
            if not events:
                raise BranchError("fork 目标会话事件为空")
            epoch_system = ""
            window = loaded_at.get("context_window")
            branch_marker = None
            compaction_index = 0
            if isinstance(window, dict):
                through = int(window.get("through_seq") or 0)
                summary_eid = str(
                    window.get("summary_event_id") or "")
                for ev in events:
                    seq = int(ev.get("seq") or 0)
                    kind = str(ev.get("kind") or "")
                    payload = ev.get("payload") or {}
                    if (kind == "sys_compaction"
                            and str(ev.get("event_id") or "")
                            == summary_eid
                            and isinstance(payload, dict)):
                        compaction_index = int(
                            payload.get("index") or 0)
                    if (seq > through
                            and kind in ("sys_branch", "sys_revert")):
                        branch_marker = (
                            dict(payload)
                            if isinstance(payload, dict) and payload
                            else {"branch": True})
            for ev in events:
                if str(ev.get("kind") or "") == "epoch":
                    epoch_system = str(
                        (ev.get("payload") or {}).get("system") or "")
            target_system = epoch_system or system_prompt
            if not target_system:
                raise BranchError(
                    "fork 目标会话缺少 system prompt，无法装配运行时上下文")
            from deeparche.orch.transcript import DisplayProjector
            transcript = DisplayProjector.project(events)
            target_checkpoint = detail.get("checkpoint") or {}
            if not isinstance(target_checkpoint, dict):
                target_checkpoint = {}
            loaded = {
                "meta": detail.get("meta"),
                "system_prompt": target_system,
                "system_spec": spec,
                "transcript": transcript,
                "cost_data": fork_cost,
                "checkpoint": target_checkpoint,
                "fork": fork_block,
                "events": events,
                "windowed": bool(loaded_at.get("windowed")),
                "branch": branch_marker,
                "context_window": (copy.deepcopy(window)
                                   if isinstance(window, dict)
                                   else None),
                "compaction_index": int(compaction_index),
                "half_lines": int(loaded_at.get("half_lines") or 0),
                "event_archive": loaded_at.get("event_archive"),
                "next_seq": int(loaded_at.get("next_seq") or 0),
                "target_seq": int(loaded_at.get("target_seq") or 0),
            }
            from deeparche.orch.resume import rebuild_core
            new_context, _new_loop = rebuild_core(
                loaded, transcript, len(transcript),
                loop=old_loop, tools=getattr(old_loop, "tools", None),
                require_spec=False, lease=new_lease,
                session_store=self.session_mgr,
                recover_interrupted=False)
            loaded["event_archive"] = None
            new_journal = getattr(new_context, "event_journal", None)
            if (new_journal is None
                    or str(getattr(new_journal, "session_id", "")
                           or "") != new_sid):
                raise BranchError("fork 目标会话 journal 装配失败")
            from deeparche.core.tool_timing import project_tool_timings
            from deeparche.product.orch.transcript_view import (
                messages_from_transcript,
            )
            tool_timings = {
                t.call_id: t.duration_ms
                for t in project_tool_timings(events)
            }
            messages = messages_from_transcript(
                transcript, tool_timings=tool_timings)
            old_state = self._capture_host_state(
                cost_snapshot=runtime_cost_raw)
            self._install_forked_context(
                old_sid=old_sid, new_sid=new_sid,
                old_context=old_context, new_context=new_context,
                new_journal=new_journal, fork_block=fork_block,
                checkpoint=target_checkpoint,
                cost_data=fork_cost,
                name=parent_name,
                created_at=(parent_created if parent_created > 0
                            else None),
                restore_cost=True,
                messages=messages)
        except BaseException:
            if old_state is not None:
                self._rollback_host(old_state, new_context)
            if new_context is not None:
                self._close_journal_quiet(
                    getattr(new_context, "event_journal", None))
            if loaded is not None:
                self._close_journal_quiet(
                    loaded.get("event_archive"))
            if new_lease is not None and acquired_new:
                release = getattr(
                    self.session_mgr, "release_writer", None)
                if callable(release):
                    try:
                        release(new_sid)
                    except Exception:                   # noqa: BLE001
                        pass
            for sid in reversed(list(dict.fromkeys(cleanup_ids))):
                self._delete_session_products(sid)
            raise
        try:
            self._old_context_detach_close(old_sid)
        except Exception:                               # noqa: BLE001
            pass
        if old_sid and old_sid != new_sid:
            release_old = getattr(self.session_mgr, "release_writer", None)
            if callable(release_old):
                try:
                    release_old(old_sid)
                except Exception:                       # noqa: BLE001
                    pass
        totals = self._cost_data_totals(fork_cost)
        return ForkResult(
            new_session_id=new_sid, new_attachment_id=None,
            cursor=int(cursor), view_epoch=int(timeline.view_epoch),
            fork_parent_session_id=old_sid,
            fork_root_session_id=root,
            forked_from_event_id=forked_from,
            forked_at_seq=int(fork_seq), fork_name=parent_name,
            inherited_cost=dict(totals), branch_cost=dict(totals),
            sidecars_copied=int(state_copied + child_sidecars),
            cost_policy="own")

    def _commit_fork_head(self, plan: BranchPlan, timeline: Any,
                          boundary_seq: int) -> ForkResult:
        """head fork 物理实现：clone(head) + 精确改写 + 正常 load_window 装配。"""
        old_sid = self.session_ref
        journal = self._event_journal()
        if journal is None:
            raise BranchSessionInactive(
                "当前会话尚未建立事件真源（无 EventJournal）——拒绝分叉")
        parent_meta = self._parent_session_meta(old_sid)
        parent_name = str(getattr(parent_meta, "name", "") or "")
        parent_created = float(
            getattr(parent_meta, "created_at", 0.0) or 0.0)
        parent_fork_meta = self._parent_fork_meta(old_sid)
        root = (str(parent_fork_meta.get("root_session_id") or "")
                or old_sid)
        fork_seq = int(boundary_seq)
        fork_block = {
            "parent_session_id": old_sid,
            "root_session_id": root,
            "from_event_id": None,
            "from_seq": fork_seq,
            "name": parent_name,
        }
        active_tasks = self._active_task_ids()
        captured = self._capture_head_runtime()
        runtime_cost_raw = captured["cost_data"]
        fork_cost = runtime_cost_raw
        from deeparche.orch.session import new_session_id
        new_sid = new_session_id()
        clone = getattr(self.session_mgr, "clone_session_storage", None)
        finalize = getattr(self.session_mgr, "finalize_cloned_session", None)
        if not callable(clone) or not callable(finalize):
            raise BranchSessionInactive(
                "会话存储缺少 clone/finalize（SessionStore 契约）——"
                "拒绝分叉（不做生产 logical fallback）")
        sessions_dir = getattr(self.session_mgr, "sessions_dir", None)
        if not sessions_dir:
            raise BranchSessionInactive(
                "会话存储缺少 sessions_dir——拒绝分叉")
        from deeparche.product.orch.session_store import fork_session_state

        cleanup_ids: list[str] = []
        new_lease = None
        acquired_new = False
        old_state: dict | None = None
        new_context = None
        loaded = None
        old_context = self.context
        old_loop = self.loop
        state_copied = 0
        child_sidecars = 0
        try:
            staging_id = _new_hidden_staging_id()
            cleanup_ids.append(staging_id)
            clone_result = clone(old_sid, staging_id, through_seq=None)
            expected_head = int(boundary_seq) - 1
            actual_head = int(getattr(clone_result, "max_seq", 0) or 0)
            if actual_head != expected_head:
                raise BranchPlanStale(
                    "源会话头在 fork 期间已变化（并发 append）："
                    f"预期 max_seq={expected_head}，快照 {actual_head}")
            state_copied = int(fork_session_state(
                str(sessions_dir), old_sid, staging_id, strict=True,
                metadata_session_id=new_sid))
            if not fork_cost:
                durable = _staged_snapshot_values(
                    self.session_mgr, staging_id, old_sid)
                if isinstance(durable.get("cost_data"), dict):
                    fork_cost = durable["cost_data"]
            refs = _task_child_refs(journal.iter_events_by_kinds(
                ("sys_subagent_result",), after_seq=0,
                upto_seq=expected_head))
            remap, child_sidecars = self._copy_task_children_physical(
                refs, new_parent=new_sid, root=root, lineage=[new_sid],
                active=active_tasks, cleanup_ids=cleanup_ids,
                sessions_dir=sessions_dir, seen={old_sid})
            captured_parent = {
                "name": parent_name,
                "created_at": (parent_created if parent_created > 0
                               else None),
                "system_prompt": captured["system_prompt"],
                "system_spec": captured["system_spec"],
                "cost_data": fork_cost,
                "checkpoint": copy.deepcopy(captured["checkpoint"]),
                "message_count": int(captured["message_count"]),
                "count_is_estimate": bool(captured["count_is_estimate"]),
                "fork": copy.deepcopy(fork_block),
            }
            _apply_staged_fork(
                self.session_mgr, staging_id, new_sid,
                captured=captured_parent, remap=remap)
            finalize(staging_id, new_sid)
            cleanup_ids.append(new_sid)
            acquire = getattr(self.session_mgr, "acquire_writer", None)
            if callable(acquire):
                held = getattr(self.session_mgr, "writer_lease", None)
                already = (bool(held(new_sid) is not None)
                           if callable(held) else False)
                new_lease = acquire(new_sid)
                acquired_new = not already
            loader = getattr(self.session_mgr, "load_window", None)
            if not callable(loader):
                raise BranchSessionInactive(
                    "会话存储缺少 load_window（SessionStore 契约）")
            loaded = loader(new_sid)
            if not isinstance(loaded, dict):
                raise BranchError(
                    "fork 目标会话加载失败（load_window 返回空）")
            if not loaded.get("system_prompt"):
                raise BranchError(
                    "fork 目标会话缺少 system prompt，无法装配运行时上下文")
            from deeparche.orch.resume import rebuild_core
            transcript = list(loaded.get("transcript") or [])
            new_context, _new_loop = rebuild_core(
                loaded, transcript, len(transcript),
                loop=old_loop, tools=getattr(old_loop, "tools", None),
                require_spec=False, lease=new_lease,
                session_store=self.session_mgr,
                recover_interrupted=False)
            loaded["event_archive"] = None
            new_journal = getattr(new_context, "event_journal", None)
            if (new_journal is None
                    or str(getattr(new_journal, "session_id", "")
                           or "") != new_sid):
                raise BranchError("fork 目标会话 journal 装配失败")
            from deeparche.core.tool_timing import project_tool_timings
            from deeparche.product.orch.transcript_view import (
                messages_from_transcript,
            )
            tool_timings = {
                t.call_id: t.duration_ms for t in project_tool_timings(
                    list(loaded.get("events") or []))
            }
            messages = messages_from_transcript(
                transcript, tool_timings=tool_timings)
            loaded_checkpoint = copy.deepcopy(
                loaded.get("checkpoint") or {})
            loaded_cost = loaded.get("cost_data") or {}
            old_state = self._capture_host_state(
                cost_snapshot=runtime_cost_raw)
            self._install_forked_context(
                old_sid=old_sid, new_sid=new_sid,
                old_context=old_context, new_context=new_context,
                new_journal=new_journal, fork_block=fork_block,
                checkpoint=loaded_checkpoint, cost_data=loaded_cost,
                name=parent_name,
                created_at=(parent_created if parent_created > 0
                            else None),
                restore_cost=(bool(loaded_cost)
                              and not bool(runtime_cost_raw)),
                messages=messages)
        except BaseException:
            if old_state is not None:
                self._rollback_host(old_state, new_context)
            if new_context is not None:
                self._close_journal_quiet(
                    getattr(new_context, "event_journal", None))
            if loaded is not None:
                self._close_journal_quiet(
                    loaded.get("event_archive"))
            if new_lease is not None and acquired_new:
                release = getattr(
                    self.session_mgr, "release_writer", None)
                if callable(release):
                    try:
                        release(new_sid)
                    except Exception:                   # noqa: BLE001
                        pass
            for sid in reversed(list(dict.fromkeys(cleanup_ids))):
                self._delete_session_products(sid)
            raise
        try:
            self._old_context_detach_close(old_sid)
        except Exception:                               # noqa: BLE001
            pass
        if old_sid and old_sid != new_sid:
            release_old = getattr(self.session_mgr, "release_writer", None)
            if callable(release_old):
                try:
                    release_old(old_sid)
                except Exception:                       # noqa: BLE001
                    pass
        totals = self._cost_data_totals(fork_cost)
        cursor = int(boundary_seq) - 1 if int(boundary_seq) > 0 else 0
        return ForkResult(
            new_session_id=new_sid, new_attachment_id=None,
            cursor=int(cursor), view_epoch=int(timeline.view_epoch),
            fork_parent_session_id=old_sid,
            fork_root_session_id=root,
            forked_from_event_id=None,
            forked_at_seq=int(fork_seq), fork_name=parent_name,
            inherited_cost=dict(totals), branch_cost=dict(totals),
            sidecars_copied=int(state_copied + child_sidecars),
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
                                 restore_cost: bool,
                                 messages: list[dict] | None = None) -> None:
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
            _rebind_resume_approval, rebind_loop_components,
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
        if isinstance(self.messages_log, list):
            self.messages_log[:] = list(messages or [])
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
    def _revert_segment_files(self, cut: BranchCut) -> list[str]:
        return segment_files(
            self._checkpoint(), int(cut.boundary_seq),
            int(cut.branch_head_seq))

    def _revert_file_status(self, cut: BranchCut) -> tuple[bool, str]:
        cp = self._checkpoint()
        restore_hash = (cut.restore_hash
                        if str(cut.mode or "") == "checkpoint" else None)
        return file_restore_status(
            cp, target_seq=int(cut.boundary_seq),
            head_seq=int(cut.branch_head_seq), restore_hash=restore_hash)

    def _build_revert_plan(
            self, cut: BranchCut, scope: str, *, timeline: Any,
            files: list[str], fence: SessionWriteFence,
            metadata: dict | None = None) -> BranchPlan:
        boundary_seq = int(cut.boundary_seq)
        head_seq = int(cut.branch_head_seq)
        gap = segment_gap(self._checkpoint(), boundary_seq, head_seq)
        available, reason = self._revert_file_status(cut)
        if scope == "both" and gap:
            raise BranchRevertFailed(gap)
        if (scope == "both" and str(cut.mode or "") == "checkpoint"
                and not cut.restore_hash and files):
            raise BranchRevertFailed("检查点无可用文件快照（hash 为空）")
        warnings: list[str] = []
        if scope == "files":
            if not files:
                warnings.append("无文件变更（上下文保持现状）")
            elif not available:
                warnings.append(reason or "目标点无可用文件快照，无法回滚文件")
        if scope == "context" and files:
            warnings.append(f"未回滚 {len(files)} 个文件（工作区保持现状）")
        if scope == "both" and files and not available:
            warnings.append(
                f"未回滚 {len(files)} 个文件（{reason or '目标点无可用文件快照'}）")
        plan_meta = {
            "engine_scope": SCOPE_TO_ENGINE[scope],
            "boundary_seq": boundary_seq,
            "head_seq": head_seq,
        }
        if metadata:
            plan_meta.update(dict(metadata))
        head = timeline.head()
        plan = BranchPlan(
            plan_id=f"branch-{uuid.uuid4().hex[:12]}",
            session_ref=self.session_ref, operation="revert", cut=cut,
            scope=scope, expected_view_epoch=int(timeline.view_epoch),
            expected_head_event_id=(head.event_id
                                    if head is not None else None),
            expected_max_seq=int(timeline.max_seq),
            metadata=plan_meta,
            warnings=warnings)
        return self._attach_plan_fence(plan, fence)

    def plan_revert(self, session_ref: str, cut: BranchCut, scope: str
                    ) -> BranchPlan:
        self._require_session(session_ref)
        if scope not in BRANCH_SCOPES:
            raise ValueError(f"非法回退范围: {scope!r}")
        self._require_active()
        self._ensure_journal_settled()
        fence = self._begin_mutation("session_branch.revert")
        try:
            timeline, _journal = self._timeline_view()
            files = self._revert_segment_files(cut)
            return self._build_revert_plan(
                cut, scope, timeline=timeline, files=files, fence=fence)
        except BaseException:
            fence.release()
            raise

    def _plan_revert_cut(self, cut: BranchCut, scope: str,
                         *, fence: SessionWriteFence,
                         metadata: dict | None = None,
                         timeline: Any = None, journal: Any = None
                         ) -> BranchPlan:
        self._require_session(self.session_ref)
        if scope not in BRANCH_SCOPES:
            raise ValueError(f"非法回退范围: {scope!r}")
        self._require_active()
        if timeline is None or journal is None:
            timeline, journal = self._timeline_view()
        files = self._revert_segment_files(cut)
        plan_cut = BranchCut(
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
            files=tuple(files), messages=int(cut.messages))
        return self._build_revert_plan(
            plan_cut, scope, timeline=timeline, files=files,
            fence=fence, metadata=metadata)

    def plan_revert_event(self, session_ref: str, event_id: str,
                          scope: str) -> BranchPlan:
        self._require_active()
        self._ensure_journal_settled()
        fence = self._begin_mutation("session_branch.revert")
        try:
            eid = str(event_id or "")
            if not eid:
                raise BranchTargetNotFound("目标事件为空", eid or None)
            timeline, journal = self._timeline_view()
            cut = self._event_cut_from_view(timeline, journal, eid)
            return self._plan_revert_cut(
                cut, scope, timeline=timeline, journal=journal, fence=fence)
        except BaseException:
            fence.release()
            raise

    def plan_revert_turn(self, session_ref: str, n: int,
                         scope: str) -> BranchPlan:
        self._require_active()
        self._ensure_journal_settled()
        fence = self._begin_mutation("session_branch.revert")
        try:
            timeline, journal = self._timeline_view()
            cut = self._turn_cut_from_view(timeline, int(n))
            return self._plan_revert_cut(
                cut, scope, timeline=timeline, journal=journal, fence=fence)
        except BaseException:
            fence.release()
            raise

    def plan_revert_checkpoint(self, session_ref: str, label: str,
                               scope: str) -> BranchPlan:
        self._require_active()
        self._ensure_journal_settled()
        fence = self._begin_mutation("session_branch.revert")
        try:
            timeline, journal = self._timeline_view()
            cut = self._checkpoint_cut_from_view(timeline, str(label))
            return self._plan_revert_cut(
                cut, scope, timeline=timeline, journal=journal,
                fence=fence, metadata={"label": str(label)})
        except BaseException:
            fence.release()
            raise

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
                "会话存储不支持跨窗口回滚（缺少 SessionStore.load_window_at）")
        loaded = loader(self.session_ref, int(target_seq))
        if loaded is None:
            raise RuntimeError(
                f"目标分支加载失败：会话事件不存在（{self.session_ref}）")
        events = list(loaded.get("events") or [])
        archive = loaded.get("event_archive")
        if archive is not None:
            try:
                archive.close()
            except Exception:                           # noqa: BLE001
                pass
        ledger = dict(self._checkpoint().get("usage_ledger") or {})
        exporter = getattr(self.context, "export_usage", None)
        if callable(exporter):
            ledger.update(exporter())
        # 结构性 Context 替换必须继承旧 Context 已推进的 generation
        # （PLAN-000455 T1 契约；旧 token 仍因 context_id 不同而失效）。
        context = ContextManager.from_branch(
            getattr(self.context, "system_message", ""), events,
            next_seq=int(loaded.get("next_seq") or 0),
            generation=int(getattr(
                self.context, "session_generation", 0) or 0),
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

    def _persist_session(self) -> None:
        from deeparche.product.orch.actions.base import save_session
        save_session(self.host)

    def _journal_new_events(self, created_seq: int) -> tuple:
        """只读 journal 中 `seq > created_seq` 的事件（有界页；不全量）。"""
        journal = self._event_journal()
        if journal is not None:
            try:
                from deeparche.core.event_window import MAX_PAGE_LIMIT
                page = journal.page_after(
                    max(0, int(created_seq) - 1), limit=MAX_PAGE_LIMIT)
                return tuple(getattr(page, "events", ()) or ())
            except Exception:                           # noqa: BLE001
                pass
        return tuple(getattr(self.context, "events", ()) or ())

    def _ensure_journal_settled(self) -> None:
        """未决回退事务先恢复/补偿（resume/open 与命令前的共同守卫）。"""
        cp = self._checkpoint()
        journal = cp.get(REVERT_JOURNAL_FIELD)
        if not isinstance(journal, dict):
            return
        events = self._journal_new_events(int(journal.get("created_seq") or 0))
        result = recover_checkpoint_journal(cp, self.components, events)
        if result.get("needs_save"):
            try:
                self._persist_session()
            except Exception as exc:                    # noqa: BLE001
                raise BranchRevertFailed(
                    f"回退事务恢复结果持久化失败：{exc}") from exc
        if result.get("error"):
            raise BranchRevertFailed(str(result["error"]))

    def _finish_txn(self, txn: dict) -> None:
        """成功：journal=committed → save → 清 journal → save（F5b 补偿点）。"""
        cp = self._checkpoint()
        txn["state"] = "committed"
        cp[REVERT_JOURNAL_FIELD] = txn
        self._persist_session()
        cp.pop(REVERT_JOURNAL_FIELD, None)
        self._persist_session()

    def _fail_txn(self, exc: Exception) -> BranchRevertFailed:
        """失败：按 journal 恢复（补完/补偿），保证可见且不覆盖未决状态。"""
        cp = self._checkpoint()
        journal = cp.get(REVERT_JOURNAL_FIELD)
        if not isinstance(journal, dict):
            if isinstance(exc, BranchRevertFailed):
                return exc
            return BranchRevertFailed(f"回退失败: {exc}")
        events = self._journal_new_events(int(journal.get("created_seq") or 0))
        result = recover_checkpoint_journal(cp, self.components, events)
        detail = str(result.get("error") or "")
        if result.get("needs_save"):
            try:
                self._persist_session()
            except Exception as save_exc:               # noqa: BLE001
                detail = (detail + "；" if detail else "") + (
                    f"恢复结果持久化失败: {save_exc}")
        if result.get("completed"):
            text = f"回退已生效但状态持久化失败（恢复已补齐）：{exc}"
        else:
            text = f"回退失败（未提交/已补偿）：{exc}"
        if detail:
            text += f"；{detail}"
        return BranchRevertFailed(text)

    def commit_revert(self, plan: BranchPlan) -> RevertResult:
        if plan.operation != "revert":
            raise BranchError(f"非法 revert 计划: {plan.operation!r}")
        if plan.session_ref != self.session_ref:
            abort_branch_plan(plan)
            raise BranchPlanStale("revert 计划与会话不匹配")
        self._require_active()
        try:
            self._require_plan_fence(plan)
            self._ensure_journal_settled()
            timeline = self._check_plan_fresh(plan)
            journal = self._event_journal()
            scope = str(plan.scope or "")
            engine_scope = SCOPE_TO_ENGINE[scope]
            files = list(plan.cut.files)
            cp = self._checkpoint()
            gap = segment_gap(cp, int(plan.cut.boundary_seq),
                              int(plan.cut.branch_head_seq))
            available, reason = self._revert_file_status(plan.cut)
            if scope in ("files", "both") and gap:
                raise BranchRevertFailed(gap)
            if (scope == "both" and str(plan.cut.mode or "") == "checkpoint"
                    and not plan.cut.restore_hash and files):
                raise BranchRevertFailed("检查点无可用文件快照（hash 为空）")
            if scope == "files" and files and not available:
                raise BranchRevertFailed(
                    reason or "目标点无可用文件快照，无法回滚文件")
            if scope == "files" and not files:
                return RevertResult(
                    view_epoch=int(timeline.view_epoch),
                    cursor=int(plan.cut.branch_head_seq or 0),
                    messages_discarded=0, files_restored=[],
                    undo_depth=len(cp.get("revert_stack") or []),
                    no_op=True)
            boundary_id = plan.cut.boundary_event_id
            boundary_seq = int(plan.cut.boundary_seq)
            plan_ctx: dict | None = None
            if scope != "files":
                plan_ctx = self._prepare_context_revert(
                    journal, boundary_id, boundary_seq)
            txn = new_revert_journal(
                kind="revert", scope=engine_scope,
                target_event_id=boundary_id, target_seq=boundary_seq,
                branch_head_event_id=plan.cut.branch_head_event_id,
                branch_head_seq=int(plan.cut.branch_head_seq),
                created_seq=int(timeline.max_seq))
            try:
                steps = []
                rolled: list[str] = []
                skipped: list[str] = []
                if plan.cut.mode == "event":
                    step = revert_target(
                        cp, self.components,
                        target_event_id=boundary_id, target_seq=boundary_seq,
                        head_event_id=plan.cut.branch_head_event_id,
                        head_seq=int(plan.cut.branch_head_seq),
                        scope=engine_scope,
                        restore_hash=plan.cut.restore_hash,
                        messages=int(plan.cut.messages),
                        txn=txn, persist=self._persist_session)
                    steps = [step]
                    rolled = list(step.files) if step.hash else []
                    skipped = list(step.skipped)
                elif plan.cut.mode == "turn":
                    steps, _all_files, _final = revert_turns(
                        timeline, cp, self.components,
                        int(plan.cut.count), scope=engine_scope,
                        txn=txn, persist=self._persist_session)
                    rolled = list(dict.fromkeys(
                        f for s in steps if s.hash for f in s.files))
                    skipped = list(dict.fromkeys(
                        f for s in steps for f in s.skipped))
                elif plan.cut.mode == "checkpoint":
                    step = revert_checkpoint(
                        timeline, cp, self.components,
                        str(plan.metadata.get("label") or
                            plan.cut.target_desc.replace("检查点 ", "", 1)),
                        scope=engine_scope,
                        txn=txn, persist=self._persist_session)
                    steps = [step]
                    rolled = list(step.files) if step.hash else []
                    skipped = list(step.skipped)
                else:
                    raise BranchError(f"未知回退模式: {plan.cut.mode!r}")
                if scope == "files":
                    self._finish_txn(txn)
                    return RevertResult(
                        view_epoch=int(plan.expected_view_epoch),
                        cursor=int(plan.cut.branch_head_seq or 0),
                        messages_discarded=0,
                        files_restored=rolled,
                        undo_depth=len(cp.get("revert_stack") or []),
                        no_op=not rolled, files_skipped=skipped)
                assert plan_ctx is not None
                self._commit_context_revert(
                    plan_ctx, boundary_id, target_seq=boundary_seq,
                    branch_head_event_id=plan.cut.branch_head_event_id,
                    target_user_event_id=plan.cut.target_user_event_id,
                    target_user_seq=int(plan.cut.target_user_seq or 0))
                self._finish_txn(txn)
                return RevertResult(
                    view_epoch=int(plan.expected_view_epoch) + 1,
                    cursor=int(boundary_seq),
                    messages_discarded=int(plan.cut.messages),
                    files_restored=(rolled if scope != "context" else []),
                    undo_depth=len(cp.get("revert_stack") or []),
                    files_skipped=skipped)
            except Exception as exc:
                raise self._fail_txn(exc) from exc
        finally:
            # reservation 从 plan 持有到 commit（成功/失败）或 abort。
            self._release_plan_fence(plan)

    # ----------------------------------------------------------- undo
    def undo_revert(self, session_ref: str,
                    steps: int | str = 1) -> UndoResult:
        self._require_session(session_ref)
        self._ensure_journal_settled()
        stack = list(self._checkpoint().get("revert_stack") or [])
        if not stack:
            # 空栈 no-op：不取 fence（不推进 generation）。
            timeline, _journal = self._timeline_view()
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
        fence = self._begin_mutation("session_branch.undo")
        try:
            popped = stack[-n:]
            scopes: set[str] = set()
            for entry in popped:
                scope = str(entry.get("scope") or "")
                if scope not in ENGINE_TO_SCOPE:
                    raise BranchRevertFailed(
                        f"回退栈条目 scope 非法: {scope!r}")
                error = undo_entry_error(entry)
                if error:
                    raise BranchRevertFailed(error)
                scopes.add(scope)
            context_changing = any(
                s in ("both", "context-only") for s in scopes)
            head_id, head_seq = engine_undo_head(self._checkpoint(), n)
            timeline, journal = self._timeline_view()
            pre_head = stack[-1].get("target_event_id")
            plan_ctx: dict | None = None
            if context_changing:
                if head_id is not None and not head_seq:
                    head_seq = int(timeline.seq_of(head_id) or 0)
                plan_ctx = self._prepare_context_revert(
                    journal, head_id, int(head_seq or 0))
            # 与 engine undo 同序：栈顶（最近一次回退）先恢复，逐层向外。
            file_entries = [
                e for e in reversed(popped)
                if str(e.get("scope") or "") in ("both", "files-only")
                and e.get("hash") and e.get("files")]
            restored: list[str] = []
            txn = new_revert_journal(
                kind="undo",
                scope="both" if context_changing else "files-only",
                target_event_id=head_id, target_seq=int(head_seq or 0),
                branch_head_event_id=pre_head,
                branch_head_seq=int(popped[-1].get("branch_head_seq") or 0),
                created_seq=int(timeline.max_seq))
            txn["entries"] = [dict(e) for e in popped]
            if file_entries:
                repo = getattr(self.components, "checkpoint", None)
                if repo is None:
                    raise BranchRevertFailed("无快照仓库，无法撤销文件")
                pre = str(repo.checkpoint("pre-undo") or "")
                if not pre:
                    raise BranchRevertFailed("pre-undo 快照不可用（空 hash）")
                txn["op_pre_hash"] = pre
                txn["files"] = list(dict.fromkeys(
                    str(f) for e in file_entries for f in e["files"]))
            cp = self._checkpoint()
            cp[REVERT_JOURNAL_FIELD] = txn
            try:
                self._persist_session()
            except Exception as exc:                    # noqa: BLE001
                cp.pop(REVERT_JOURNAL_FIELD, None)
                raise BranchRevertFailed(
                    f"undo journal 持久化失败（未改状态）: {exc}") from exc
            try:
                repo = getattr(self.components, "checkpoint", None)
                for entry in file_entries:
                    result = repo.revert(entry["hash"], list(entry["files"]))
                    restored.extend(result.restored + result.deleted)
                    if result.failed:
                        raise RuntimeError(
                            "文件撤销失败: " + ", ".join(result.failed[:5]))
                if context_changing:
                    assert plan_ctx is not None
                    self._commit_context_revert(
                        plan_ctx, head_id, target_seq=int(head_seq or 0),
                        branch_head_event_id=pre_head, reason="undo")
                del cp["revert_stack"][-n:]
                self._finish_txn(txn)
                remaining = len(cp.get("revert_stack") or [])
                return UndoResult(
                    view_epoch=int(timeline.view_epoch) + (
                        1 if context_changing else 0),
                    cursor=int(head_seq or 0),
                    files_restored=list(restored), undo_depth=int(remaining),
                    performed=True)
            except Exception as exc:
                raise self._fail_txn(exc) from exc
        finally:
            # undo 全程持有 fence；结束（成功/失败）释放。
            fence.release()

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
        timeline, journal = self._timeline_view()
        head = timeline.head()
        forked_at = int(meta.get("from_seq") or 0)
        inherited: dict[str, float] = {}
        branch: dict[str, float] = {}
        target_user_event_id: str | None = None
        target_user_seq = 0
        if journal is not None:
            latest = int(timeline.max_seq)
            if latest > 0:
                # 成本只读 turn 事件（terminal_turn_events 单源）；
                # 不构造全量事件列表、不重放其他 kind 的 payload。
                branch = cost_totals(journal.iter_events_by_kinds(
                    ("turn",), after_seq=0, upto_seq=latest))
            if forked_at > 0:
                # inherited = 复制进来的 prefix 成本；
                # branch_cost = 本会话 own 累计（clone 成本 + fork 后新增）。
                if forked_at > latest:
                    inherited = dict(branch)
                else:
                    inherited = cost_totals(journal.iter_events_by_kinds(
                        ("turn",), after_seq=0,
                        upto_seq=int(forked_at) - 1))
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
            last_branch = None
            if latest > 0:
                for ev in journal.iter_events_by_kinds(
                        ("sys_branch",), after_seq=0, upto_seq=latest):
                    last_branch = ev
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
    "BranchPlanFenceLost",
    "BranchRevertFailed", "BranchForkNotSettled",
    "BranchCheckpointNotCuttable", "BranchTargetError",
    "BranchTargetNotFound", "BranchTargetNotVisible", "BranchTargetNotSafe",
    "BranchTargetNotUserTurn", "abort_branch_plan",
    "BranchPoint", "BranchCut", "BranchPlan", "ForkResult",
    "RevertPlan", "RevertResult", "UndoResult", "BranchInfo",
    "SessionBranchService", "cost_totals",
]
