"""UI/审计转录与展示投影（Phase B 2026-10-23；T3 2026-10-31 重写投影）。

**两条视图，一个事件源**
- 模型视图：`core.context.ContextManager`（`turns` / `RequestProjector`）；
  按 compaction **折叠**——被折叠区间在模型侧不存在；
- 展示视图：本模块 `DisplayProjector`——压缩前的消息**仍然展示**，压缩点
  在原 seq 位置插入卡片，revert/reset 只把后段标 `visible=False`（不删除）。

T3 前展示是 `build_transcript(events, ctx.turns)`：直接复用**模型 turns**，
压缩前的历史因此永久看不见。现在展示只由 EventLog 投影，`messages_log`
降级为 `TranscriptCache` 的**物化缓存**。

**语义对齐**

| 事件 | 模型投影（core） | 展示投影（DisplayProjector） |
|---|---|---|
| `turn` / `sys_recovery` | 追加 turn | 追加记录（visible） |
| `sys_notice` | user 文本 | 通知记录（visible） |
| `sys_command` / `sys_internal` / `sys_approval` | 不进模型 | 控制记录（visible，revert 不隐藏） |
| `sys_compaction` | 折叠为摘要 + prefix/pinned/tail | **不折叠**：保留历史 + 插压缩卡片 |
| `sys_reset` | 清空 | 既有 turn/notice 标不可见（控制记录保留） |
| `sys_branch` | 以 target 重建分支（同时 durable 分支坐标） | 目标之后标不可见（控制记录保留）；后续事件继续追加 |
| `sys_revert`（旧） | 旧双事件（B3 后加载 fail-visible） | 仅为旧数据诊断保留，不是新写入路径 |
| `sys_reclaim` | 去媒体 + 追加说明 | 同（记录级） |
| `text_revision` / `sys_turn_meta` | 就地更新 / no-op | 就地更新（展示字段） |

**边界**
- 不写盘、不写事件、不推进水位、不产生第二内容源；
- 中性 role 只有 `user` / `assistant` / `tool` / `control`——`product` 层负责把
  `control` 映射成展示 role（command/internal/notice）；
- `view_head`（可选）表达"展示头"：该事件之后的记录标不可见；None = 全量
  （revert 已在日志里，不需要再截）。
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping

from deeparche.core.compaction import (COMPACTION_FIELD, COMPACTION_KIND,
                                       normalize_compaction_source)
from deeparche.core.context import (KIND_BRANCH, KIND_CLEANUP,
                                    KIND_CLEANUP_RESTORE, KIND_COMPACTION,
                                    KIND_NOTICE, KIND_RECLAIM, KIND_RECOVERY,
                                    KIND_RESET, KIND_REVERT, KIND_TURN_META)
from deeparche.core.types import Part, Turn

#: 转录记录 role 取值（turn/notice/command/internal/compaction）。
ROLE_USER = "user"
ROLE_ASSISTANT = "assistant"
ROLE_TOOL = "tool"
ROLE_CONTROL = "control"
TRANSCRIPT_ROLES = frozenset({ROLE_USER, ROLE_ASSISTANT, ROLE_TOOL, ROLE_CONTROL})

#: 控制事件：不参与模型上下文，但**revert/reset 不隐藏**（审计/命令历史）。
#: cleanup/restore 也作为控制记录保留：展示投影显示原文 + 清理标记（PLAN-000073）。
CONTROL_KINDS = frozenset({"sys_command", "sys_internal", "sys_approval",
                           KIND_CLEANUP, KIND_CLEANUP_RESTORE})

#: 页基线/展示状态控制事件（`extend_page_base` 与增量缓存共用单源）。
PAGE_BASE_KINDS = frozenset({
    KIND_RESET, KIND_REVERT, KIND_BRANCH, KIND_RECLAIM, KIND_TURN_META,
    "text_revision",
})

#: 自动压缩 actual attempt 的只读投影状态（CONTRACT §4 / DEC-000142 D1/D4）。
#: 这是**重放投影**：孤立 start 收敛为 interrupted，缺字段/非法状态收敛为
#: unknown；不重写 durable 事件、不推断成功。
COMPACTION_OP_INTERRUPTED = "interrupted"
COMPACTION_OP_UNKNOWN = "unknown"
COMPACTION_OP_END_STATUSES = frozenset({
    "succeeded", "failed", "cancelled", "interrupted",
})


def _plain_copy(value: Any) -> Any:
    """冻结 payload → 可写深拷贝（MappingProxyType 不能被 deepcopy）。"""
    if isinstance(value, Mapping):
        return {k: _plain_copy(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_plain_copy(v) for v in value]
    if isinstance(value, tuple):
        return tuple(_plain_copy(v) for v in value)
    return copy.deepcopy(value)


@dataclass(frozen=True)
class TranscriptRecord:
    """中性转录记录（事件封套 + 投影 payload）。"""

    event_id: str
    ts: str
    kind: str
    role: str
    payload: dict
    visible: bool = True

    def __post_init__(self) -> None:
        if self.role not in TRANSCRIPT_ROLES:
            raise ValueError(f"非法 transcript role={self.role!r}")
        # payload 由构建器持有（turn.to_dict()/控制 payload 已是新对象）；
        # 浅层 dict 足够隔离记录本身，避免长跑二次深拷贝放大 RSS。
        object.__setattr__(self, "payload", dict(self.payload or {}))

    def to_dict(self) -> dict:
        return {"event_id": self.event_id, "ts": self.ts,
                "kind": self.kind, "role": self.role,
                "payload": _plain_copy(self.payload),
                "visible": bool(self.visible)}


# ----------------------------------------------------------------------
# 单事件 → 记录（投影与缓存共用；无第二套映射）
# ----------------------------------------------------------------------


def turn_from_payload(payload: dict) -> Turn | None:
    """记录 payload → `Turn`（无 turn / 结构非法 → None，不炸展示）。"""
    raw = (payload or {}).get("turn")
    if not isinstance(raw, Mapping):
        return None
    try:
        return Turn.from_dict(raw)
    except Exception:
        return None


def notice_payload(ev: dict) -> dict:
    """`sys_notice` 事件 → 展示 payload。"""
    p = ev.get("payload") or {}
    return {"text": str(p.get("text") or ""),
            "notice_kind": str(p.get("kind") or "system"),
            "anchor": p.get("anchor")}


def record_for_turn(turn: Turn, ev: dict) -> TranscriptRecord:
    """普通 turn 记录（notice/compaction 由投影层各自构造）。

    `ev` 来自 `_event_view` 时 `payload.turn` 是 EventLog 的冻结 payload；
    直接共享，不再 `turn.to_dict()` 复制。外部 dict 路径仍可用。
    """
    raw = (ev.get("payload") or {}).get("turn")
    if not isinstance(raw, Mapping):
        raw = turn.to_dict()
    return TranscriptRecord(
        event_id=str(ev.get("event_id") or ""),
        ts=str(ev.get("ts") or ""), kind="turn", role=turn.role,
        payload={"turn": raw}, visible=True)


def record_for_control(ev: dict) -> TranscriptRecord:
    """控制事件记录（command/internal/approval——revert 不隐藏）。"""
    return TranscriptRecord(
        event_id=str(ev.get("event_id") or ""),
        ts=str(ev.get("ts") or ""), kind=str(ev.get("kind") or ""),
        role=ROLE_CONTROL, payload=dict(ev.get("payload") or {}),
        visible=True)


def _compaction_record(ev: dict, payload: dict) -> TranscriptRecord:
    """压缩卡片记录：摘要 turn（兼容既有渲染）+ typed `compaction` 字段。"""
    eid = str(ev.get("event_id") or "")
    summary = str(payload.get("summary") or "")
    turn = Turn(role="user", kind=COMPACTION_KIND,
                parts=[Part(type="text", text=summary)], event_id=eid)
    return TranscriptRecord(
        event_id=eid, ts=str(ev.get("ts") or ""), kind=COMPACTION_KIND,
        role=ROLE_USER,
        payload={"turn": turn.to_dict(),
                 COMPACTION_FIELD: {
                     "index": int(payload.get("index") or 0),
                     "source": normalize_compaction_source(payload.get("source")),
                     "schema_status": str(
                         payload.get("schema_status") or ""),
                     "summary": summary}},
        visible=True)


def _event_dict(ev: Any) -> dict:
    """事件读取视图（不复制 payload；DisplayProjector 只读）。"""
    if hasattr(ev, "payload") and hasattr(ev, "kind"):
        seq = getattr(ev, "seq", None)
        return {
            "event_id": str(getattr(ev, "event_id", "") or ""),
            "seq": int(seq) if isinstance(seq, int) else None,
            "ts": str(getattr(ev, "ts", "") or ""),
            "kind": str(getattr(ev, "kind", "") or ""),
            "payload": getattr(ev, "payload", None) or {},
        }
    if hasattr(ev, "to_dict"):
        return ev.to_dict()
    return dict(ev or {})


def _event_seq(ev: Mapping, fallback: int) -> int:
    seq = ev.get("seq")
    return int(seq) if isinstance(seq, int) else int(fallback)


# ----------------------------------------------------------------------
# 自动压缩 actual attempt：只读生命周期投影（T6；sys_internal 单源）
# ----------------------------------------------------------------------


def _non_negative_int(value: Any) -> int | None:
    """合法非负 int（排除 bool）；其余 = unknown（None）。"""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value >= 0 else None


def _bool_or_none(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


@dataclass(frozen=True)
class CompactionOperation:
    """一条自动压缩 actual attempt 的只读重放投影（T6）。

    数据只来自 durable `sys_internal`（kind=compaction，T5 映射）：
    - start/end 按 `operation_id` 配对；重复 phase 只保留首个事件，
      其余 event_id 记入 `duplicate_event_ids`（展示层去重，不重写 durable）；
    - start 无 end => `interrupted`（不伪造成功）；end 状态合法则原样
      透传；缺字段/非法状态 => `unknown`（不推断、不补 0）；
    - `context_changed`/`duration_ms` 只来自真实 end 字段，缺失 = None；
    - `text` 是 durable 文案透传（end 优先），不是事实来源；
      产品展示可按状态替换为恢复文案（T6 display/transcript 单源）。
    """

    operation_id: str
    status: str
    source: str = ""
    index: int | None = None
    start_event_id: str = ""
    end_event_id: str = ""
    started_at: str = ""
    finished_at: str = ""
    duration_ms: int | None = None
    context_changed: bool | None = None
    stage: str = ""
    error_code: str = ""
    summary_event_id: str = ""
    start_text: str = ""
    end_text: str = ""
    duplicate_event_ids: tuple[str, ...] = ()
    event_ids: tuple[str, ...] = ()

    @property
    def text(self) -> str:
        """durable 文案（end 优先）；不是生命周期事实本身。"""
        return self.end_text or self.start_text

    @property
    def orphan(self) -> bool:
        """是否有 start 而缺 end（重放这只是未完成，不代表成功）。"""
        return bool(self.start_event_id) and not self.end_event_id

    def to_dict(self) -> dict:
        return {
            "operation_id": self.operation_id,
            "status": self.status,
            "source": self.source,
            "index": self.index,
            "start_event_id": self.start_event_id,
            "end_event_id": self.end_event_id,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "duration_ms": self.duration_ms,
            "context_changed": self.context_changed,
            "stage": self.stage,
            "error_code": self.error_code,
            "summary_event_id": self.summary_event_id,
            "text": self.text,
            "start_text": self.start_text,
            "end_text": self.end_text,
            "duplicate_event_ids": list(self.duplicate_event_ids),
            "event_ids": list(self.event_ids),
        }


def project_compaction_operations(events: Iterable[Any]) -> list[CompactionOperation]:
    """把 `sys_internal` compaction 生命周期投影成只读操作列表（T6）。

    - 只读：不写事件、不迁移、不改 payload；
    - 按 operation_id 配对 start/end；同一 phase 的重复事件只保留首个，
      其余记入 `duplicate_event_ids`（展示层去重）；
    - start 无 end => interrupted；end 缺状态/非法 => unknown；
      缺少 operation_id/phase 的事件 => 独立 unknown 操作（不推断成功）；
    - 结果按首个事件 seq 升序（同 seq 保持输入顺序）。
    """
    entries: list[tuple[int, int, dict]] = []
    for position, raw in enumerate(events):
        ev = _event_dict(raw)
        if str(ev.get("kind") or "") != "sys_internal":
            continue
        payload = ev.get("payload") or {}
        if not isinstance(payload, Mapping):
            continue
        if str(payload.get("kind") or "") != "compaction":
            continue
        seq = ev.get("seq")
        order = int(seq) if isinstance(seq, int) else int(position)
        entries.append((order, position, {
            "event_id": str(ev.get("event_id") or ""),
            "operation_id": str(payload.get("operation_id") or ""),
            "phase": str(payload.get("phase") or ""),
            "source": str(payload.get("source") or ""),
            "status": str(payload.get("status") or ""),
            "index": _non_negative_int(payload.get("index")),
            "started_at": str(payload.get("started_at") or ""),
            "finished_at": str(payload.get("finished_at") or ""),
            "duration_ms": _non_negative_int(payload.get("duration_ms")),
            "context_changed": _bool_or_none(payload.get("context_changed")),
            "stage": str(payload.get("stage") or ""),
            "error_code": str(payload.get("error_code") or ""),
            "summary_event_id": str(payload.get("summary_event_id") or ""),
            "text": str(payload.get("text") or ""),
        }))
    entries.sort(key=lambda row: (row[0], row[1]))

    groups: dict[str, dict] = {}
    order_keys: list[str] = []
    for _order, _position, info in entries:
        operation_id = info["operation_id"]
        key = operation_id or f"::event::{info['event_id']}"
        group = groups.get(key)
        if group is None:
            group = {"operation_id": operation_id, "start": None,
                     "end": None, "duplicates": [], "event_ids": [],
                     "first": info}
            groups[key] = group
            order_keys.append(key)
        group["event_ids"].append(info["event_id"])
        phase = info["phase"]
        if phase == "start" and group["start"] is None:
            group["start"] = info
        elif phase == "end" and group["end"] is None:
            group["end"] = info
        elif phase in ("start", "end"):
            group["duplicates"].append(info["event_id"])
        # phase 缺失/非法：不进 start/end，但事件仍归入本组（unknown 投影）。

    operations: list[CompactionOperation] = []
    for key in order_keys:
        group = groups[key]
        start = group["start"]
        end = group["end"]
        if end is not None:
            status = str(end["status"] or "")
            if status not in COMPACTION_OP_END_STATUSES:
                status = COMPACTION_OP_UNKNOWN
        elif start is not None:
            # 有 operation_id 的孤立 start = 生命周期中断；缺身份字段
            # （legacy）无法配对/判定 => unknown，不推断。
            status = (COMPACTION_OP_INTERRUPTED if group["operation_id"]
                      else COMPACTION_OP_UNKNOWN)
        else:
            status = COMPACTION_OP_UNKNOWN
        head = start or end or group["first"] or {}
        tail = end or {}
        operations.append(CompactionOperation(
            operation_id=group["operation_id"],
            status=status,
            source=str(head.get("source") or tail.get("source") or ""),
            index=head.get("index"),
            start_event_id=str((start or {}).get("event_id") or ""),
            end_event_id=str((end or {}).get("event_id") or ""),
            started_at=str((start or {}).get("started_at")
                           or tail.get("started_at") or ""),
            finished_at=str(tail.get("finished_at") or ""),
            duration_ms=tail.get("duration_ms"),
            context_changed=tail.get("context_changed"),
            stage=str(tail.get("stage") or ""),
            error_code=str(tail.get("error_code") or ""),
            summary_event_id=str(tail.get("summary_event_id") or ""),
            start_text=str((start or {}).get("text") or ""),
            end_text=str(tail.get("text") or ""),
            duplicate_event_ids=tuple(group["duplicates"]),
            event_ids=tuple(group["event_ids"]),
        ))
    return operations


def _hidden(rec: TranscriptRecord) -> TranscriptRecord:
    """同一记录标不可见（frozen dataclass ⇒ 造新对象）。"""
    return TranscriptRecord(
        event_id=rec.event_id, ts=rec.ts, kind=rec.kind, role=rec.role,
        payload=rec.payload, visible=False)


def _with_payload(rec: TranscriptRecord, payload: dict) -> TranscriptRecord:
    return TranscriptRecord(
        event_id=rec.event_id, ts=rec.ts, kind=rec.kind, role=rec.role,
        payload=payload, visible=rec.visible)


def _reclaim_record(rec: TranscriptRecord, note: str) -> TranscriptRecord:
    """reclaim overlay（全量/分页共用）：去媒体 + 追加说明。"""
    turn = turn_from_payload(rec.payload)
    if turn is None:
        return rec
    turn.parts = [p for p in turn.parts
                  if not (p.media_base64 or p.media_url)]
    target_part = next((p for p in turn.parts
                        if p.type == "tool_result"), None)
    if target_part is not None:
        target_part.tool_result = f"{target_part.tool_result or ''}{note}"
    else:
        text_part = next((p for p in turn.parts if p.type == "text"), None)
        if text_part is not None:
            text_part.text = f"{text_part.text or ''}{note}"
        elif note.strip():
            turn.parts.append(Part(type="text", text=note.strip()))
    body = dict(rec.payload)
    body["turn"] = turn.to_dict()
    return _with_payload(rec, body)


def _turn_meta_record(rec: TranscriptRecord, payload: dict) -> TranscriptRecord:
    """turn_meta overlay：展示字段更新（不改变模型/事件）。"""
    body = dict(rec.payload)
    body["meta"] = _plain_copy(payload)
    return _with_payload(rec, body)


def _text_revision_record(rec: TranscriptRecord,
                          text: str) -> TranscriptRecord:
    """text_revision overlay：替换文本 part。"""
    turn = turn_from_payload(rec.payload)
    if turn is None:
        return rec
    turn.parts = ([p for p in turn.parts if p.type != "text"]
                  + [Part(type="text", text=text)])
    body = dict(rec.payload)
    body["turn"] = turn.to_dict()
    return _with_payload(rec, body)


def _apply_overlay_op(rec: TranscriptRecord, kind: str,
                      payload: Mapping) -> TranscriptRecord:
    if kind == "reclaim":
        return _reclaim_record(rec, str(payload.get("note") or ""))
    if kind == "turn_meta":
        return _turn_meta_record(rec, dict(payload))
    if kind == "text_revision":
        return _text_revision_record(rec, str(payload.get("text") or ""))
    return rec


# ----------------------------------------------------------------------
# 展示投影
# ----------------------------------------------------------------------


def is_page_boundary(ev: Any) -> bool:
    """事件是否可作为**展示页起点**（完整回合/tool 批次边界）。

    - 只认真正的回合起点：用户 turn / notice / 压缩卡片；
    - assistant / tool turn 不是起点（它们属于此前 user 打开的回合，若从
      它们切页就会拆散 assistant(tool_calls) 与 tool result）；
    - approval / command / internal / reset / revert / reclaim /
      turn_meta / text_revision 是控制/状态事件，不是回合起点
      （页读取向前吸收到最近的完整回合）。
    """
    data = _event_dict(ev)
    kind = str(data.get("kind") or "")
    if kind in (KIND_COMPACTION, KIND_NOTICE):
        return True
    if kind in ("turn", KIND_RECOVERY):
        turn = (data.get("payload") or {}).get("turn") or {}
        return str(turn.get("role") or "") == ROLE_USER
    return False


@dataclass
class DisplayPageBase:
    """展示页的**纯派生**基线（只含元数据，不含记录/事件内容）。

    `seq` 是全局稳定坐标（EventJournal 的 `seq`；不是 list 下标）：

    - `view_epoch`：reset/revert 次数（展示纪元；每发生一次 +1）；
    - `cut_seq`/`cut_at_seq`：最后一个有效 revert 的分支切点（`-1` = 空视图）；
    - `last_reset_seq`：最后一次 reset；`seq <= last_reset_seq` 的非控制记录
      在正常视图中不存在（reset 语义是移除，不是 visible=false）；
    - `order_by_id`：只保存**目标**（revert/overlay）event_id → seq；页内
      记录由 `project_page` 临时补入，不常驻；
    - `overlays`：target_event_id → 有序 overlay 操作（跨页仍生效）；
    - `last_seq`：基线覆盖到的最后一个事件 seq。
    """

    view_epoch: int = 0
    cut_seq: int | None = None
    cut_at_seq: int | None = None
    last_reset_seq: int | None = None
    order_by_id: dict[str, int] = field(default_factory=dict)
    overlays: dict[str, list[tuple[str, dict]]] = field(default_factory=dict)
    last_seq: int = 0


@dataclass
class DisplayPage:
    """一页展示记录（派生视图；`before/after` 游标用于读相邻页）。"""

    records: list[TranscriptRecord]
    start_seq: int
    end_seq: int
    has_more: bool
    before_cursor: int | None = None
    after_cursor: int | None = None
    view_epoch: int = 0
    #: 本页事件范围内的统一工具执行耗时（sys_tool_timing 派生；
    #: 与 records 同页读取，不另读事件源）。
    tool_timings: list[dict] = field(default_factory=list)
    #: 会话级自动压缩生命周期只读投影（sys_internal 派生；T6）。
    #: 与 records 由同一个 journal 读取；不是第二状态源，跨页配对完整。
    compaction_operations: list[CompactionOperation] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "records": [r.to_dict() for r in self.records],
            "start_seq": int(self.start_seq),
            "end_seq": int(self.end_seq),
            "has_more": bool(self.has_more),
            "before_cursor": self.before_cursor,
            "after_cursor": self.after_cursor,
            "view_epoch": int(self.view_epoch),
            "tool_timings": [dict(t) for t in self.tool_timings],
            "compaction_operations": [
                op.to_dict() for op in self.compaction_operations],
        }


@dataclass
class DisplayState:
    """投影状态（`records`/`orders` 平行数组；order = 事件在日志中的下标）。"""

    records: list[TranscriptRecord]
    orders: list[int]
    order_by_id: dict[str, int]
    count: int = 0
    #: 当前分支头（事件 order）；`None` = 全量，`-1` = 空视图。
    #: **非破坏性**：undo 前移分支头即恢复可见，不需要重放事件。
    cut: int | None = None
    #: 该分支头由哪条 revert 事件建立（其后的新分支记录仍可见）
    cut_at: int | None = None

    @classmethod
    def empty(cls) -> "DisplayState":
        return cls(records=[], orders=[], order_by_id={}, count=0)


class DisplayProjector:
    """展示投影（纯函数式增量；不读写外部状态）。

    模型侧不受影响——`ContextManager.build_messages` 仍只由 events + 自己的
    投影决定；本类只产展示记录。
    """

    @staticmethod
    def project(events: Iterable[Any], *,
                view_head: str | None = None) -> list[TranscriptRecord]:
        """全量投影 → 展示记录（`visible=False` = revert/reset 后段）。

        Args:
            events: EventLog（按时间顺序；`ConversationEvent` 或 dict）
            view_head: 可选展示头（event_id）——该事件之后的记录标不可见；
                不存在 ⇒ `ValueError`（fail-visible，不静默截断）
        """
        state = DisplayState.empty()
        DisplayProjector.apply(state, events, start=0)
        if view_head is not None:
            DisplayProjector.hide_after(state, str(view_head))
        return list(state.records)

    @staticmethod
    def apply(state: DisplayState, events: Iterable[Any], *,
              start: int = 0) -> DisplayState:
        """增量应用事件（`start` = 首个事件的日志下标）。"""
        evs = events if isinstance(events, (list, tuple)) else list(events)
        stamp = False
        for offset, raw in enumerate(evs):
            order = start + offset
            ev = _event_dict(raw)
            eid = str(ev.get("event_id") or "")
            if eid:
                state.order_by_id[eid] = order
            kind = str(ev.get("kind") or "")
            if kind in PAGE_BASE_KINDS:
                stamp = True
            DisplayProjector._apply_one(state, ev, order)
        state.count = max(state.count, start + len(evs))
        if stamp:
            DisplayProjector._stamp(state)
        return state

    @staticmethod
    def hide_after(state: DisplayState, event_id: str) -> None:
        """把 `event_id` 之后的记录标不可见（display view head）。"""
        limit = state.order_by_id.get(str(event_id))
        if limit is None:
            raise ValueError(f"display view_head 不存在: {event_id}")
        state.cut = limit
        state.cut_at = state.count - 1
        DisplayProjector._stamp(state)

    @staticmethod
    def _stamp(state: DisplayState) -> None:
        """按 `state.cut` 重算 visible（revert 分支头之外不可见；控制记录恒可见）。"""
        cut, cut_at = state.cut, state.cut_at
        for i, order in enumerate(state.orders):
            rec = state.records[i]
            if rec.role == ROLE_CONTROL:
                continue
            hidden_by_branch = (cut is not None and cut_at is not None
                                and cut < order <= cut_at)
            want = not hidden_by_branch
            if rec.visible != want:
                state.records[i] = TranscriptRecord(
                    event_id=rec.event_id, ts=rec.ts, kind=rec.kind,
                    role=rec.role, payload=rec.payload, visible=want)

    # -- 分页基线 / 页投影 ---------------------------------------------

    @staticmethod
    def empty_page_base() -> DisplayPageBase:
        return DisplayPageBase()

    @staticmethod
    def extend_page_base(
        base: DisplayPageBase,
        events: Iterable[Any],
        *,
        resolve_seq: Callable[[str], int | None] | None = None,
        resolve_seqs: Callable[
            [tuple[str, ...]], Mapping[str, int]] | None = None,
        seq_by_id: Mapping[str, int] | None = None,
        through_seq: int | None = None,
    ) -> DisplayPageBase:
        """把一段事件并入页基线（纯元数据；不保留记录内容）。

        `seq_by_id`：调用方单次扫描/增量维护的 event_id → 全局 seq 映射；
        提供时优先使用（不发 `get_event`）。`resolve_seq`：映射未命中时的
        解析回调（journal `get_event`）。`resolve_seqs`：批量解析回调（一次
        返回全部未命中目标；索引路径用它避免逐目标查询）。`through_seq`：
        本段只含控制事件时显式声明基线已覆盖到的日志末尾 seq。两者都没有
        且 `events` 不是 list/tuple 时无法解析跨段目标。目标缺失 ⇒
        `ValueError`（fail-visible，不静默丢）。
        """
        order_by_id = dict(base.order_by_id)
        overlays = {k: list(v) for k, v in base.overlays.items()}
        view_epoch = int(base.view_epoch)
        last_reset_seq = base.last_reset_seq
        covered_seq = int(base.last_seq)
        state_ops: list[tuple[str, int, str | None]] = []
        unresolved: list[str] = []

        def _remember_target(tid: str) -> None:
            if tid not in order_by_id and tid not in unresolved:
                unresolved.append(tid)

        offset = 0
        for raw in events:
            ev = _event_dict(raw)
            seq = _event_seq(ev, covered_seq + offset + 1)
            offset += 1
            kind = str(ev.get("kind") or "")
            payload = ev.get("payload") or {}
            if kind == KIND_RESET:
                state_ops.append(("reset", seq, None))
                last_reset_seq = seq
            elif kind in (KIND_REVERT, KIND_BRANCH):
                target = payload.get("target_event_id")
                tid = None if target is None else str(target)
                state_ops.append(("revert", seq, tid))
                if tid is not None:
                    _remember_target(tid)
            elif kind == KIND_RECLAIM:
                note = str(payload.get("note") or "")
                for target in payload.get("target_event_ids") or []:
                    tid = str(target)
                    overlays.setdefault(tid, []).append(
                        ("reclaim", {"note": note}))
                    _remember_target(tid)
            elif kind == KIND_TURN_META:
                tid = str(payload.get("target_event_id") or "")
                if tid:
                    overlays.setdefault(tid, []).append(
                        ("turn_meta", _plain_copy(payload)))
                    _remember_target(tid)
            elif kind == "text_revision":
                tid = str(payload.get("target_event_id") or "")
                if tid:
                    overlays.setdefault(tid, []).append(
                        ("text_revision",
                         {"text": str(payload.get("text") or "")}))
                    _remember_target(tid)
            covered_seq = max(covered_seq, seq)

        def _second_pass(tid: str) -> int | None:
            if not isinstance(events, (list, tuple)):
                return None
            for raw in events:
                ev = _event_dict(raw)
                if str(ev.get("event_id") or "") != tid:
                    continue
                seq = ev.get("seq")
                return int(seq) if isinstance(seq, int) else None
            return None

        batch_resolved: dict[str, int] = {}
        if unresolved and resolve_seqs is not None:
            missing = tuple(
                tid for tid in unresolved
                if tid not in order_by_id
                and (seq_by_id is None or tid not in seq_by_id))
            if missing:
                fetched = resolve_seqs(missing)
                if fetched is None:
                    fetched = {}
                if not isinstance(fetched, Mapping):
                    raise TypeError("resolve_seqs 必须返回 Mapping[str, int]")
                for tid, seq in fetched.items():
                    if isinstance(seq, int) and not isinstance(seq, bool):
                        batch_resolved[str(tid)] = int(seq)

        def _resolve(tid: str) -> int:
            if tid in order_by_id:
                return int(order_by_id[tid])
            seq = seq_by_id.get(tid) if seq_by_id is not None else None
            if seq is None:
                seq = batch_resolved.get(tid)
            if seq is None and resolve_seq is not None:
                seq = resolve_seq(tid)
            if seq is None:
                seq = _second_pass(tid)
            if seq is None:
                raise ValueError(
                    f"展示页目标事件不存在（无法跨页解析）: {tid}")
            order_by_id[tid] = int(seq)
            return int(seq)

        for tid in unresolved:
            _resolve(tid)

        cut_seq, cut_at_seq = base.cut_seq, base.cut_at_seq
        for op, seq, tid in state_ops:
            view_epoch += 1
            if op == "reset":
                cut_seq = cut_at_seq = None
            elif tid is None:
                cut_seq, cut_at_seq = -1, seq
            else:
                cut_seq, cut_at_seq = _resolve(tid), seq

        if through_seq is not None:
            if (isinstance(through_seq, bool)
                    or not isinstance(through_seq, int)
                    or through_seq < 0):
                raise ValueError(f"非法 through_seq={through_seq!r}")
            covered_seq = max(covered_seq, through_seq)

        return DisplayPageBase(
            view_epoch=view_epoch,
            cut_seq=cut_seq,
            cut_at_seq=cut_at_seq,
            last_reset_seq=last_reset_seq,
            order_by_id=order_by_id,
            overlays=overlays,
            last_seq=covered_seq,
        )

    @staticmethod
    def project_page(
        events: Iterable[Any],
        base: DisplayPageBase,
        *,
        start_seq: int | None = None,
        view_head: str | None = None,
        view_head_seq: int | None = None,
    ) -> list[TranscriptRecord]:
        """用**最终**页基线投影一页事件（与全量 `project()` 逐条一致）。

        页事件仍按事件顺序物化记录；reset 移除（`seq <= last_reset_seq` 的
        非控制记录不出现）、revert visible、跨页 overlay 由 `base` 统一施加。
        """
        evs = events if isinstance(events, (list, tuple)) else list(events)
        if not evs:
            return []
        first_seq = 0 if start_seq is None else int(start_seq)
        order_by_id = dict(base.order_by_id)
        head = view_head_seq
        if view_head is not None:
            if head is None:
                head = order_by_id.get(str(view_head))
            if head is None:
                for raw in evs:
                    ev = _event_dict(raw)
                    if str(ev.get("event_id") or "") == str(view_head):
                        seq = ev.get("seq")
                        if isinstance(seq, int):
                            head = int(seq)
                            break
            if head is None:
                raise ValueError(
                    f"display view_head 不存在（无法跨页解析）: {view_head}")

        out: list[TranscriptRecord] = []
        for offset, raw in enumerate(evs):
            ev = _event_dict(raw)
            seq = _event_seq(ev, first_seq + offset)
            rec = DisplayProjector._record_for_event(ev)
            if rec is None:
                continue
            if (rec.role != ROLE_CONTROL
                    and base.last_reset_seq is not None
                    and seq <= int(base.last_reset_seq)):
                continue
            visible = True
            if (rec.role != ROLE_CONTROL and base.cut_seq is not None
                    and base.cut_at_seq is not None):
                visible = not (int(base.cut_seq) < seq
                               <= int(base.cut_at_seq))
            if head is not None and rec.role != ROLE_CONTROL:
                visible = not (int(head) < seq <= int(base.last_seq))
            for op_kind, op_payload in base.overlays.get(rec.event_id, ()):
                rec = _apply_overlay_op(rec, op_kind, op_payload)
            if rec.visible != visible:
                rec = TranscriptRecord(
                    event_id=rec.event_id, ts=rec.ts, kind=rec.kind,
                    role=rec.role, payload=rec.payload, visible=visible)
            out.append(rec)
        return out

    # -- 单事件 --------------------------------------------------------

    @staticmethod
    def _record_for_event(ev: dict) -> TranscriptRecord | None:
        """单事件 → 记录（无状态映射；全量/分页共用，避免两套语义）。"""
        kind = str(ev.get("kind") or "")
        eid = str(ev.get("event_id") or "")
        payload = ev.get("payload") or {}
        if kind == KIND_COMPACTION:
            return _compaction_record(ev, payload)
        if kind == KIND_NOTICE:
            return TranscriptRecord(
                event_id=eid, ts=str(ev.get("ts") or ""), kind="notice",
                role=ROLE_USER, payload=notice_payload(ev), visible=True)
        if kind in CONTROL_KINDS:
            return record_for_control(ev)
        if kind in ("turn", KIND_RECOVERY):
            turn = turn_from_payload(payload)
            if turn is None:
                return None
            return record_for_turn(turn, ev)
        return None

    @staticmethod
    def record_for_event(ev: Any) -> "TranscriptRecord | None":
        """单事件 → 展示记录（纯状态/overlay 事件返回 None）。"""
        return DisplayProjector._record_for_event(_event_dict(ev))

    @staticmethod
    def has_record(ev: Any) -> bool:
        """事件是否产出展示记录（纯状态/overlay 事件返回 False）。"""
        return DisplayProjector.record_for_event(ev) is not None

    @staticmethod
    def _apply_one(state: DisplayState, ev: dict, order: int) -> None:
        kind = str(ev.get("kind") or "")
        payload = ev.get("payload") or {}

        if kind == KIND_RESET:
            DisplayProjector._hide_all_turns(state)
            return
        if kind in (KIND_REVERT, KIND_BRANCH):
            DisplayProjector._apply_revert(state, payload, order)
            return
        if kind == KIND_RECLAIM:
            DisplayProjector._apply_reclaim(state, payload)
            return
        if kind == KIND_TURN_META:
            DisplayProjector._apply_turn_meta(state, payload)
            return
        if kind == "text_revision":
            DisplayProjector._apply_text_revision(state, payload)
            return
        rec = DisplayProjector._record_for_event(ev)
        if rec is not None:
            DisplayProjector._append(state, order, rec)
        # 未知 sys_* / 元事件（epoch/sys_request/sys_model_result…）：不进展示。

    @staticmethod
    def _append(state: DisplayState, order: int,
                rec: TranscriptRecord) -> None:
        state.records.append(rec)
        state.orders.append(order)

    @staticmethod
    def _index_of(state: DisplayState, event_id: str) -> int | None:
        for i, rec in enumerate(state.records):
            if rec.event_id == event_id:
                return i
        return None

    @staticmethod
    def _hide_all_turns(state: DisplayState) -> None:
        """reset：清空既有 turn/notice（控制记录保留）；分支头归零。"""
        keep = [(o, r) for o, r in zip(state.orders, state.records)
                if r.role == ROLE_CONTROL]
        state.orders = [o for o, _ in keep]
        state.records = [r for _, r in keep]
        state.cut = state.cut_at = None

    @staticmethod
    def _apply_revert(state: DisplayState, payload: dict, order: int) -> None:
        """revert = **分支切换**：只移动可见性切点，不重放/复制事件。

        undo 会 `sys_branch(branch_head)` 向前移动切点 ⇒ 记录本身保留，
        仅按 `cut/cut_at` 重算 visible；第二次 revert 之后的 undo 仍可见。
        模型侧同一语义（`_proj_revert` 重新 `project(0, target+1)`）。
        """
        target = payload.get("target_event_id")
        if target is None:
            # 空视图：隐藏本事件之前的全部非控制记录；后续新分支 > order 可见。
            state.cut, state.cut_at = -1, int(order)
        else:
            tid = str(target)
            limit = state.order_by_id.get(tid)
            if limit is None:
                raise ValueError(f"sys_branch 目标不存在: {tid}")
            state.cut, state.cut_at = limit, int(order)
        DisplayProjector._stamp(state)

    @staticmethod
    def _apply_reclaim(state: DisplayState, payload: dict) -> None:
        targets = set(payload.get("target_event_ids") or [])
        note = str(payload.get("note") or "")
        for i, rec in enumerate(state.records):
            if rec.event_id in targets:
                state.records[i] = _reclaim_record(rec, note)

    @staticmethod
    def _apply_turn_meta(state: DisplayState, payload: dict) -> None:
        target = str(payload.get("target_event_id") or "")
        i = DisplayProjector._index_of(state, target)
        if i is None:
            return
        state.records[i] = _turn_meta_record(state.records[i], payload)

    @staticmethod
    def _apply_text_revision(state: DisplayState, payload: dict) -> None:
        target = str(payload.get("target_event_id") or "")
        i = DisplayProjector._index_of(state, target)
        if i is None:
            return
        state.records[i] = _text_revision_record(
            state.records[i], str(payload.get("text") or ""))


# ----------------------------------------------------------------------
# 读取面
# ----------------------------------------------------------------------


def visible_records(records: Iterable[TranscriptRecord]) -> list[TranscriptRecord]:
    return [r for r in records if r.visible]


def visible_count(records: Iterable[TranscriptRecord]) -> int:
    return sum(1 for r in records if r.visible)


def conversation_count(records: Iterable[TranscriptRecord]) -> int:
    """可见**对话 turn** 数（user/assistant；与 `turn_dicts` 同源）。

    A1 单一口径（2026-11-30）：会话消息数 = 对话 turn，不含命令/通知等
    控制记录（压缩卡片仍是 user turn，与 `turn_dicts` 一致）。索引
    `message_count`、`/sessions list`、`/sessions show` 头部与底部都取本函数。
    """
    return sum(
        1 for rec in records
        if rec.visible and rec.role != ROLE_CONTROL
        and rec.kind != "notice"
        and turn_from_payload(rec.payload) is not None)


def record_index(records: Iterable[TranscriptRecord]) -> dict[str, TranscriptRecord]:
    return {r.event_id: r for r in records if r.event_id}


def turn_dicts(records: Iterable[TranscriptRecord]) -> list[dict]:
    """可见协议 turn 的 message dict（供压缩序号解析/revert 定位）。

    只做中性映射：不含 command/internal/notice；compaction 标记保留字段。
    """
    out: list[dict] = []
    for rec in records:
        if not rec.visible or rec.role == ROLE_CONTROL:
            continue
        if rec.kind == "notice":
            continue
        turn = turn_from_payload(rec.payload)
        if turn is None:
            continue
        msg = turn.to_dict()
        msg["event_id"] = rec.event_id
        msg["ts"] = rec.ts
        # 便捷展示字段（不参与模型字节；session_info/命名过滤使用）。
        msg["content"] = turn.text or ""
        if turn.reasoning_text:
            msg["reasoning_content"] = turn.reasoning_text
        if rec.kind == COMPACTION_KIND:
            msg[COMPACTION_FIELD] = copy.deepcopy(
                rec.payload.get(COMPACTION_FIELD) or {})
        out.append(msg)
    return out


def _cache_version(raw: list) -> tuple[int, str]:
    return (len(raw),
            str(getattr(raw[-1], "event_id", "")) if raw else "")


class TranscriptCache:
    """每 context 一份的展示投影缓存（append-only 增量）。

    缓存键 = `context.event_version`（长度 + 末事件 ID）；事件只增时按增量
    应用（revert/reset 也是增量——它们只改可见性），结构变化才全量重建。
    """

    def __init__(self) -> None:
        self._version: tuple[int, str] | None = None
        self._raw_events: Any = ()
        self._state: DisplayState | None = None
        #: 展示消息增量缓存（product 层填充；只存派生消息，不存事件 payload）。
        self._messages: list[dict] | None = None
        self._messages_count = 0
        self._messages_full = True
        self._new_record_start = 0
        self._new_record_count = 0

    @property
    def records(self) -> list[TranscriptRecord]:
        return list(self._state.records) if self._state is not None else []

    def refresh(self, context: Any) -> list[TranscriptRecord]:
        raw = getattr(context, "events", ()) or ()
        version = getattr(context, "event_version", None) or _cache_version(raw)
        if self._version == version and len(self._raw_events) == len(raw):
            return self.records

        prev_len = len(self._raw_events)
        append_only = (
            self._state is not None
            and len(raw) >= prev_len
            and (prev_len == 0
                 or str(getattr(raw[prev_len - 1], "event_id", ""))
                 == str(getattr(self._raw_events[-1], "event_id", "")))
        )
        if append_only:
            # 只投影新增事件；不把全历史 to_dict/thaw 一遍。
            new_events = raw[prev_len:]
            prev_records = len(self._state.records)
            DisplayProjector.apply(self._state, new_events, start=prev_len)
            self._new_record_start = prev_records
            self._new_record_count = len(self._state.records) - prev_records
            self._messages_full = any(
                str(getattr(e, "kind", "")) in (
                    KIND_RESET, KIND_REVERT, KIND_BRANCH, KIND_RECLAIM,
                    KIND_TURN_META, "text_revision")
                for e in new_events)
        else:
            state = DisplayState.empty()
            DisplayProjector.apply(state, raw, start=0)
            self._state = state
            self._new_record_start = 0
            self._new_record_count = len(state.records)
            self._messages_full = True
        self._raw_events = raw
        self._version = version
        return self.records

    def messages(self) -> list[dict] | None:
        """最近一次展示消息缓存（None = 尚未由 product 层构建）。"""
        return self._messages

    def set_messages(self, messages: list[dict], *, full: bool) -> None:
        self._messages = messages
        self._messages_count = len(messages)
        self._messages_full = full
        self._new_record_start = len(self._state.records) if self._state else 0
        self._new_record_count = 0


__all__ = [
    "ROLE_USER", "ROLE_ASSISTANT", "ROLE_TOOL", "ROLE_CONTROL",
    "TRANSCRIPT_ROLES", "CONTROL_KINDS", "PAGE_BASE_KINDS",
    "COMPACTION_OP_INTERRUPTED", "COMPACTION_OP_UNKNOWN",
    "COMPACTION_OP_END_STATUSES", "CompactionOperation",
    "project_compaction_operations",
    "TranscriptRecord", "TranscriptCache",
    "DisplayProjector", "DisplayState", "DisplayPage", "DisplayPageBase",
    "is_page_boundary",
    "turn_from_payload", "notice_payload", "record_for_turn",
    "record_for_control", "visible_records", "visible_count",
    "conversation_count", "record_index", "turn_dicts",
]
