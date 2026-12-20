"""API 展示面值对象与错误（不依赖具体 Display/Channel）。"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
import time
from typing import Any, TypedDict

from deeparche.product.orch.approval_api import ApprovalView


class ToolTimingView(TypedDict):
    """统一工具执行耗时（API 展示面；sys_tool_timing 派生）。"""

    call_id: str
    tool_name: str
    duration_ms: int
    read_only: bool


class TurnTimingView(TypedDict, total=False):
    """回合 timing 只读投影（`sys_turn_meta.timing` 派生；T3/T6 单源）。

    顶层 `duration_ms`/`generation_ms` 继续 canonical；本视图只含
    queue_wait/tool_total/approval_wait/compaction/steps[]，不含
    total_ms/generation_ms 副本；缺失键 = unknown。
    """

    queue_wait_ms: int
    tool_total_ms: int
    approval_wait_ms: int
    compaction_ms: int
    steps: list[dict]


class CompactionOperationView(TypedDict):
    """自动压缩 actual attempt 只读投影（`sys_internal` 派生；T6）。"""

    operation_id: str
    status: str
    source: str
    index: int | None
    start_event_id: str
    end_event_id: str
    started_at: str
    finished_at: str
    duration_ms: int | None
    context_changed: bool | None
    stage: str
    error_code: str
    summary_event_id: str
    text: str
    start_text: str
    end_text: str
    duplicate_event_ids: list[str]
    event_ids: list[str]


class AttachmentError(RuntimeError):
    """展示 attachment 生命周期错误基类。"""


class SessionNotOpen(AttachmentError):
    """请求的 session 没有被 RuntimeOwner 打开。"""


class StaleGeneration(AttachmentError):
    """SessionRef.generation 与当前 runtime 不匹配。"""


class AttachConflict(AttachmentError):
    """controller lease 已被占用。"""


class PermissionDenied(AttachmentError):
    """observer 尝试写操作。"""


@dataclass(frozen=True)
class SessionRef:
    """稳定 session 引用（work_dir + session_id + binding generation）。"""

    work_dir: str
    session_id: str
    generation: int = 0


@dataclass(frozen=True)
class Attachment:
    """展示层连接句柄（registry/lease 由 ProductRuntime 持有）。"""

    attachment_id: str
    session_ref: SessionRef
    role: str = "observer"          # controller | observer
    lease_id: str | None = None
    cursor: int = 0


@dataclass(frozen=True)
class ApprovalInfo:
    """工具审批确认的公共身份与展示字段（on_approval 单参契约）。

    身份字段（`request_id`/`session_id`/`call_id`/`args_hash`/`source`）直接
    来自确认事件（与 loop ticket 同一份），展示字段（`tool_name`/`args_display`/
    `risk_line`/`model_reason`/`system_reason`）只用于面板/总线；`status` 对
    实时确认是 `"requested"`。调用方不得把展示字符串当身份反查。
    """

    request_id: str = ""
    session_id: str = ""
    call_id: str = ""
    args_hash: str = ""
    source: str = ""
    tool_name: str = ""
    args_display: str = ""
    risk_line: str = ""
    model_reason: str = ""
    system_reason: str = ""
    status: str = ""


@dataclass(frozen=True)
class EventEnvelope:
    """EventLog 的唯一 wire 事件形状。"""

    session_ref: SessionRef
    seq: int
    event_id: str
    kind: str
    payload: dict = field(default_factory=dict)
    ts: str = ""


@dataclass(frozen=True)
class EventBatch:
    """events_since 的增量批次。"""

    events: list[EventEnvelope] = field(default_factory=list)
    next_cursor: int = 0
    truncated: bool = False
    snapshot_required: bool = False
    has_more: bool = False


@dataclass(frozen=True)
class Snapshot:
    """展示快照（EventLog 派生，不是第二内容真源）。

        `state["transcript"]` 是**尾页**记录（与 `HistoryPage.records` 同形，
    经完整展示投影；语义字段不裁切；大 `media_base64` 以 `media_ref`
    表示（`retrieval="event.detail"`），原始完整 payload 用
    `event.detail(handle, event_id=...)` 读取）；尾页按
    `DISPLAY_PAGE_MAX_BYTES`（8 MiB）完整问答对 unit 预算选择：至少 1 个
    完整 unit；预算内最多；已选 >=1 后候选超预算则整对留在下一页
    （不裁切、不跳过）。
    `state["compaction_operations"]` 是会话级自动压缩生命周期只读投影
    （sys_internal 派生；与 `HistoryPage.compaction_operations` 同源）。
    旧页通过 `history_page(cursor=before_cursor)` 读取。`cursor` 是尾页
    **最新选中完整 unit 的 end_seq**（unit 边界；PLAN-000458 T0 契约），
    `before_cursor` 是当前页最旧选中完整 unit 的 start_seq（仍有更旧
    unit 时；否则 None）；下一次 `before(before_cursor)` 会进入候选 unit
    （候选更旧，不裁切/不跳过）。`has_more` 表示仍有更旧的历史页。
    `view_epoch` 与 `HistoryPage.view_epoch` 同源；`latest_seq` 是当前事件
    日志最新 seq（`event.since` 坐标）——尾部存在非展示事件时可与
    `cursor` 不同，两者不得互相替代。只有一个当前契约；
    不携带格式 version 字段，也不提供全量 transcript 回退。
    """

    session_ref: SessionRef
    cursor: int
    state: dict
    ts: str
    before_cursor: int | None = None
    has_more: bool = False
    view_epoch: int = 0
    latest_seq: int = 0


@dataclass(frozen=True)
class HistoryPage:
    """历史展示页（EventLog 派生；有界页，不是第二内容真源）。

    `before_cursor`/`after_cursor` 可直接回传 `history_page(cursor=...)`；
    两者只落完整 unit 边界（不裁切/不跳过 unit）；`cursor` 是本页最新
    选中完整 unit 的 end_seq。tail/before 页：`before_cursor` 是本页最旧
    选中完整 unit 的 start_seq（仍有更旧 unit 时；否则 None），下一次
    `before(before_cursor)` 会进入候选 unit（候选更旧）。after 页：
    `after_cursor` 是本页最新选中完整 unit 的 end_seq（仍有更新 unit 时；
    否则 None），下一次 `after(after_cursor)` 会进入候选 unit（候选更新）。
    after 页 `has_more` 仍表示“仍有更旧历史”，不是“有更新候选”。
    `records` 形状 = `TranscriptRecord.to_dict()`
    （与 snapshot.transcript 同形）的完整展示投影：语义字段不裁切；
    大 `media_base64` 以 `media_ref`（`retrieval="event.detail"`）表示，
    part 上不内联大二进制。
    页预算 = `DISPLAY_PAGE_MAX_BYTES`（8 MiB，unit 展示记录 JSON UTF-8
    字节）：至少 1 个完整 unit；预算内最多；已选 >=1 后候选超预算整对
    留在下一页（候选不裁切/不跳过）。`limit` 只控制内部事件扫描页大小，
    不是返回 unit 数。
    原始事件不变；完整 payload 走 `event.detail`。
    `compaction_operations` 是会话级只读生命周期投影（sys_internal 派生；
    与 snapshot.state["compaction_operations"] 同源，不是第二状态源）。
    """

    session_ref: SessionRef
    cursor: int
    before_cursor: int | None
    after_cursor: int | None
    has_more: bool
    records: list[dict] = field(default_factory=list)
    tool_timings: list[ToolTimingView] = field(default_factory=list)
    view_epoch: int = 0
    compaction_operations: list[CompactionOperationView] = field(
        default_factory=list)


@dataclass(frozen=True)
class UsageInfo:
    input_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    cache_read_tokens: int = 0
    cache_miss_tokens: int = 0
    cache_write_tokens: int = 0
    image_tokens: int = 0
    audio_tokens: int = 0
    video_tokens: int = 0
    estimated: bool = False
    elapsed: float = 0.0
    calls: int = 0

    def to_dict(self) -> dict:
        return {
            "input_tokens": int(self.input_tokens),
            "output_tokens": int(self.output_tokens),
            "reasoning_tokens": int(self.reasoning_tokens),
            "cache_read_tokens": int(self.cache_read_tokens),
            "cache_miss_tokens": int(self.cache_miss_tokens),
            "cache_write_tokens": int(self.cache_write_tokens),
            "image_tokens": int(self.image_tokens),
            "audio_tokens": int(self.audio_tokens),
            "video_tokens": int(self.video_tokens),
            "estimated": bool(self.estimated),
            "elapsed": float(self.elapsed),
            "calls": int(self.calls),
        }


@dataclass(frozen=True)
class MoneyInfo:
    amount: str | None = None
    unit: str = ""
    priced: bool = False

    def to_dict(self) -> dict:
        return {"amount": self.amount, "unit": self.unit}


@dataclass(frozen=True)
class CostComponentInfo:
    kind: str = ""
    tokens: int = 0
    rate_per_million: str | None = None
    amount: MoneyInfo | None = None

    def to_dict(self) -> dict:
        return {
            "kind": self.kind,
            "tokens": int(self.tokens),
            "rate_per_million": self.rate_per_million,
            "amount": self.amount.to_dict() if self.amount is not None else None,
        }


@dataclass(frozen=True)
class PricingInfo:
    provider: str = ""
    model: str = ""
    source: str = ""
    unit: str = ""
    rates: dict[str, str] = field(default_factory=dict)
    tier: int | None = None
    captured_at: float = 0.0
    reported: bool = False

    def to_dict(self) -> dict:
        return {
            "provider": self.provider,
            "model": self.model,
            "source": self.source,
            "unit": self.unit,
            "rates": dict(self.rates),
            "tier": self.tier,
            "captured_at": float(self.captured_at),
            "reported": bool(self.reported),
        }


@dataclass(frozen=True)
class TurnCostInfo:
    turn_id: str | None = None
    event_id: str | None = None
    step_id: str | None = None
    step_index: int | None = None
    owner: str = "main"
    state: str = ""
    usage: UsageInfo = field(default_factory=UsageInfo)
    step_ids: tuple[str, ...] = ()
    totals_by_unit: dict[str, str] = field(default_factory=dict)
    pricing_snapshot: PricingInfo | None = None
    components: tuple[CostComponentInfo, ...] = ()
    total: MoneyInfo | None = None
    priced: bool = False
    unpriced: bool = False
    partial: bool = False
    diagnostics: tuple[dict, ...] = ()
    text: str = ""

    @property
    def assistant_event_id(self) -> str | None:
        return self.event_id

    @property
    def step_count(self) -> int:
        if self.step_ids:
            return len(self.step_ids)
        return 1 if self.step_id else 0

    def to_dict(self) -> dict:
        return {
            "turn_id": self.turn_id,
            "event_id": self.event_id,
            "assistant_event_id": self.event_id,
            "step_id": self.step_id,
            "step_index": self.step_index,
            "owner": self.owner,
            "state": self.state,
            "usage": self.usage.to_dict(),
            "step_ids": list(self.step_ids),
            "step_count": self.step_count,
            "totals_by_unit": dict(self.totals_by_unit),
            "pricing_snapshot": (self.pricing_snapshot.to_dict()
                                 if self.pricing_snapshot is not None else None),
            "components": [c.to_dict() for c in self.components],
            "total": self.total.to_dict() if self.total is not None else None,
            "priced": bool(self.priced),
            "unpriced": bool(self.unpriced),
            "partial": bool(self.partial),
            "diagnostics": [dict(d) for d in self.diagnostics],
            "text": self.text,
        }


@dataclass(frozen=True)
class CostReportInfo:
    schema: int = 1
    session_id: str = ""
    source: str = "derived"
    verified: bool = False
    as_of: float = 0.0
    usage: UsageInfo = field(default_factory=UsageInfo)
    totals_by_unit: dict[str, str] = field(default_factory=dict)
    by_owner: dict[str, dict[str, str]] = field(default_factory=dict)
    unpriced_usage: dict[str, int] = field(default_factory=dict)
    mixed_currency: bool = False
    partial: bool = False
    diagnostics: tuple[dict, ...] = ()
    turn_count: int = 0
    turn_rows: tuple[TurnCostInfo, ...] = ()
    turn_rows_has_more: bool = False
    turn_rows_next_before_turn_id: str | None = None

    @property
    def unpriced(self) -> int:
        return int((self.unpriced_usage or {}).get("entries", 0) or 0)

    def to_dict(self) -> dict:
        return {
            "schema": int(self.schema),
            "session_id": self.session_id,
            "source": self.source,
            "verified": bool(self.verified),
            "as_of": float(self.as_of),
            "usage": self.usage.to_dict(),
            "totals_by_unit": dict(self.totals_by_unit),
            "by_owner": {owner: dict(units)
                         for owner, units in self.by_owner.items()},
            "unpriced_usage": dict(self.unpriced_usage),
            "mixed_currency": bool(self.mixed_currency),
            "partial": bool(self.partial),
            "diagnostics": [dict(d) for d in self.diagnostics],
            "turn_count": int(self.turn_count),
            "turn_rows": [row.to_dict() for row in self.turn_rows],
            "turn_rows_has_more": bool(self.turn_rows_has_more),
            "turn_rows_next_before_turn_id":
                self.turn_rows_next_before_turn_id,
        }


@dataclass(frozen=True)
class CostTurnsPage:
    session_id: str = ""
    owner: str = "main"
    turns: tuple[TurnCostInfo, ...] = ()
    next_before_turn_id: str | None = None
    has_more: bool = False
    diagnostics: tuple[dict, ...] = ()
    source: str = "derived"

    def to_dict(self) -> dict:
        return {
            "session_id": self.session_id,
            "owner": self.owner,
            "turns": [row.to_dict() for row in self.turns],
            "next_before_turn_id": self.next_before_turn_id,
            "has_more": bool(self.has_more),
            "diagnostics": [dict(d) for d in self.diagnostics],
            "source": self.source,
        }


@dataclass(frozen=True)
class CostStepsPage:
    schema: int = 1
    session_id: str = ""
    owner: str = "main"
    steps: tuple[TurnCostInfo, ...] = ()
    partial: dict | None = None
    diagnostics: tuple[dict, ...] = ()
    next_before_step_id: str | None = None
    has_more: bool = False
    source: str = "history"

    def to_dict(self) -> dict:
        return {
            "schema": int(self.schema),
            "session_id": self.session_id,
            "owner": self.owner,
            "steps": [row.to_dict() for row in self.steps],
            "partial": dict(self.partial) if self.partial is not None else None,
            "diagnostics": [dict(d) for d in self.diagnostics],
            "next_before_step_id": self.next_before_step_id,
            "has_more": bool(self.has_more),
            "source": self.source,
        }


EVENTS_SINCE_DEFAULT_LIMIT = 500
EVENTS_SINCE_MAX_LIMIT = 2000


def validate_history_limit(limit: Any) -> int:
    """展示/历史页 limit 校验（正整数，排除 bool；复用 core 单源）。"""
    from deeparche.core.event_window import validate_page_limit
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError(f"limit 必须是正整数：{limit!r}")
    return validate_page_limit(limit)


def validate_history_cursor(cursor: Any) -> int | None:
    """历史游标校验：None 或非负整数（排除 bool/浮点/字符串）。"""
    if cursor is None:
        return None
    if (isinstance(cursor, bool) or not isinstance(cursor, int)
            or cursor < 0):
        raise ValueError(f"非法 history cursor={cursor!r}")
    return int(cursor)


def validate_events_since_limit(limit: Any) -> int:
    """events.since/stream 的每批上限校验（1..EVENTS_SINCE_MAX_LIMIT）。"""
    if (isinstance(limit, bool) or not isinstance(limit, int)
            or not 1 <= limit <= EVENTS_SINCE_MAX_LIMIT):
        raise ValueError(
            f"limit 必须在 1..{EVENTS_SINCE_MAX_LIMIT}")
    return int(limit)


def is_event_not_found_error(exc: BaseException) -> bool:
    """是否为事件不存在错误（不把 core 异常类型泄漏到 facade 导入面）。"""
    from deeparche.core.event_window import EventNotFoundError
    return isinstance(exc, EventNotFoundError)


def turn_timing_view(meta: Any) -> TurnTimingView | None:
    """`sys_turn_meta` payload（或 record 的 meta overlay）→ timing 只读视图。

    委托 T3 单源 `orch.turn.turn_timing_from_meta`：旧会话/缺 timing/
    非法形状 = None（unknown，不推断、不补 0）；不写事件、不进模型字节。
    """
    from deeparche.orch.turn import turn_timing_from_meta
    timing = turn_timing_from_meta(meta)
    return dict(timing.to_dict()) if timing is not None else None


def record_turn_timing(record: Any) -> TurnTimingView | None:
    """展示记录 dict（TranscriptRecord.to_dict）→ 其 meta.timing 只读视图。"""
    if not isinstance(record, Mapping):
        return None
    payload = record.get("payload")
    if not isinstance(payload, Mapping):
        return None
    return turn_timing_view(payload.get("meta"))


def compaction_operation_view(operation: Any) -> CompactionOperationView:
    """`orch.transcript.CompactionOperation` → 公共只读视图（含恢复文案）。"""
    from deeparche.product.orch.transcript_view import (
        compaction_operation_text)
    data = (operation.to_dict() if hasattr(operation, "to_dict")
            else dict(operation))
    data["text"] = compaction_operation_text(operation)
    return data


def compaction_operations_from_events(
        events: Iterable[Any]) -> list[CompactionOperationView]:
    """事件（或记录）→ 自动压缩生命周期只读视图列表（T6 公共投影）。

    委托 `orch.transcript.project_compaction_operations`：按 operation_id
    配对 start/end、去重重复事件、孤立 start => interrupted、缺字段 =>
    unknown；不写事件、不迁移、不推断成功。
    """
    from deeparche.orch.transcript import project_compaction_operations
    return [compaction_operation_view(op)
            for op in project_compaction_operations(events)]


def _page_operation_views(page: Any) -> list[CompactionOperationView]:
    return [compaction_operation_view(op)
            for op in getattr(page, "compaction_operations", ()) or ()]


def snapshot_from_window(window: Any, session_ref: Any,
                         command_visibility: Any = None) -> Snapshot:
    """从展示窗口尾页构造 Snapshot（完整 unit/8 MiB 页预算与 history_page 同源）。"""
    page = window.tail()
    from deeparche.product.orch.transcript_view import (
        display_record,
        filter_display_records,
    )

    records = filter_display_records(
        page.records, command_visibility)
    state = {
        "transcript": [display_record(r) for r in records],
        "tool_timings": [dict(t) for t in page.tool_timings],
        "compaction_operations": _page_operation_views(page),
    }
    return Snapshot(
        session_ref=session_ref,
        cursor=int(page.end_seq),
        state=state,
        ts=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        before_cursor=page.before_cursor,
        has_more=bool(page.has_more),
        view_epoch=int(page.view_epoch),
        # snapshot.cursor 是页内最新选中 unit 的 end_seq（T0 契约）；
        # latest_seq 仍是 journal 最新事件 seq（event.since 坐标），
        # 二者在尾部存在非展示事件时可以不同（不得互相替代）。
        latest_seq=int(window.latest_seq),
    )


def history_page_from_window(
        window: Any, session_ref: Any, *,
        cursor: int | None = None, direction: str = "before",
        limit: int | None = None,
        default_page_size: int = 100,
        command_visibility: Any = None) -> HistoryPage:
    """从展示窗口读取一页 HistoryPage（与 Snapshot/session.show 同一投影）。

    `limit` 只覆盖内部事件扫描页大小（1..MAX_PAGE_LIMIT），不是返回 unit
    数；响应按 `DISPLAY_PAGE_MAX_BYTES` 完整 unit 预算选择。tail/before 页
    `before_cursor` 是本页最旧选中完整 unit 的 start_seq，下一次
    `before(before_cursor)` 会进入候选 unit（候选更旧）；after 页
    `after_cursor` 是本页最新选中完整 unit 的 end_seq，下一次
    `after(after_cursor)` 会进入候选 unit（候选更新），after 页 `has_more`
    仍表示仍有更旧历史，不是有更新候选。
    """
    if direction not in ("before", "after"):
        raise ValueError(f"非法 history direction={direction!r}")
    if limit is None:
        size = validate_history_limit(int(default_page_size))
    else:
        size = validate_history_limit(limit)
    cursor_seq = validate_history_cursor(cursor)
    page = None
    if cursor_seq is None:
        page = window.tail(size)
    elif direction == "before":
        page = window.before(cursor_seq, size)
    else:
        page = window.after(cursor_seq, size)
    if page is None:
        return HistoryPage(
            session_ref=session_ref,
            cursor=int(cursor_seq or 0),
            before_cursor=None,
            after_cursor=None,
            has_more=False,
            records=[],
            tool_timings=[],
            view_epoch=window.base.view_epoch,
        )
    from deeparche.product.orch.transcript_view import (
        display_record,
        filter_display_records,
    )

    return HistoryPage(
        session_ref=session_ref,
        cursor=int(page.end_seq),
        before_cursor=page.before_cursor,
        after_cursor=page.after_cursor,
        has_more=bool(page.has_more),
        records=[display_record(r) for r in filter_display_records(
            page.records, command_visibility)],
        tool_timings=[dict(t) for t in page.tool_timings],
        view_epoch=int(page.view_epoch),
        compaction_operations=_page_operation_views(page),
    )


def events_since_from_journal(
        journal: Any, session_ref: Any, after_seq: int,
        limit: int = EVENTS_SINCE_DEFAULT_LIMIT) -> EventBatch:
    """从事件端口读取 `(after_seq, after_seq+limit]`（原始完整 payload）。"""
    from deeparche.core.event_window import MAX_PAGE_LIMIT
    if isinstance(after_seq, bool) or not isinstance(after_seq, int) \
            or after_seq < 0:
        raise ValueError("after_seq 必须是非负整数")
    wanted = validate_events_since_limit(limit)
    cursor = int(after_seq)
    selected: list[dict] = []
    has_more = False
    while len(selected) < wanted:
        page = journal.page_after(
            cursor, min(wanted - len(selected), MAX_PAGE_LIMIT))
        chunk = list(page.events)
        if not chunk:
            has_more = False
            break
        selected.extend(chunk)
        cursor = int(chunk[-1]["seq"])
        has_more = bool(page.has_after)
        if not has_more:
            break
    earliest = journal.earliest_seq()
    truncated = bool(earliest is not None and after_seq < earliest - 1)
    envelopes = [EventEnvelope(
        session_ref=session_ref,
        seq=int(e["seq"]),
        event_id=str(e["event_id"]),
        kind=str(e["kind"]),
        payload=dict(e.get("payload") or {}),
        ts=str(e.get("ts") or ""),
    ) for e in selected]
    next_cursor = envelopes[-1].seq if envelopes else after_seq
    return EventBatch(
        events=envelopes, next_cursor=next_cursor,
        truncated=truncated,
        snapshot_required=truncated,
        has_more=has_more)


def event_detail_from_journal(
        journal: Any, session_ref: Any, event_id: str) -> EventEnvelope:
    """按 event_id 经端口单源读取完整原始事件（不裁剪/不重放历史）。"""
    from deeparche.core.event_window import EventNotFoundError
    if not isinstance(event_id, str) or not event_id.strip():
        raise EventNotFoundError(
            "event_id 必须是非空字符串（event_not_found）")
    raw = journal.get_event(event_id)
    return EventEnvelope(
        session_ref=session_ref,
        seq=int(raw["seq"]),
        event_id=str(raw["event_id"]),
        kind=str(raw["kind"]),
        payload=dict(raw.get("payload") or {}),
        ts=str(raw.get("ts") or ""),
    )


__all__ = [
    "ApprovalInfo", "Attachment", "AttachmentError", "AttachConflict",
    "CompactionOperationView", "compaction_operation_view",
    "compaction_operations_from_events",
    "CostComponentInfo", "CostReportInfo", "CostStepsPage",
    "CostTurnsPage", "EventBatch", "EventEnvelope", "HistoryPage",
    "MoneyInfo", "PermissionDenied", "PricingInfo", "SessionNotOpen",
    "SessionRef", "Snapshot", "StaleGeneration", "ToolTimingView",
    "TurnCostInfo", "TurnTimingView", "record_turn_timing",
    "turn_timing_view", "UsageInfo", "ApprovalView",
]
