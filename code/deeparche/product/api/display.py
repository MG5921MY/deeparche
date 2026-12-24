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
class Snapshot:
    """展示快照（EventLog 派生，不是第二内容真源）。

    `state["transcript"]` 是**尾页**交互页：items 为完整
    `InteractionUnit`，meta 为 `InteractionPageMeta`（默认最多 20 个
    unit；单 unit 无论多大都完整返回，不按字节裁切；没有 max_bytes/
    PageBudget/8 MiB 页预算）。语义字段不裁切；大 `media_base64` 以
    `media_ref` 表示（`retrieval="event.detail"`），原始完整 payload 用
    `event.detail(handle, event_id=...)` 读取。
    `state["compaction_operations"]` 是会话级自动压缩生命周期只读投影
    （sys_internal 派生；与交互页 meta 同源）。
    旧页通过 `history_page(cursor=before_cursor)` 读取。`cursor` 是尾页
    **最新选中完整 unit 的 end_seq**（unit 边界；PLAN-000458 T0 契约），
    `before_cursor` 是当前页最旧选中完整 unit 的 start_seq（仍有更旧
    unit 时；否则 None）；下一次 `before(before_cursor)` 会进入候选 unit
    （候选更旧，不裁切/不跳过）。`has_more` 表示仍有更旧的历史页。
    `view_epoch` 与交互页 `view_epoch` 同源；`latest_seq` 是当前事件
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


EVENTS_SINCE_DEFAULT_LIMIT = 500
EVENTS_SINCE_MAX_LIMIT = 2000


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


def _filter_window_page(page: Any, policy: Any) -> Any:
    """按命令可见性过滤交互页 unit（空 unit 不返回；不改边界 seq）。"""
    if policy is None or not getattr(page, "units", ()):
        return page
    from dataclasses import replace

    from deeparche.product.orch.transcript_view import (
        WindowInteractionUnit, filter_display_records)

    units = []
    for unit in page.units:
        records = tuple(filter_display_records(unit.records, policy))
        if not records:
            continue
        units.append(WindowInteractionUnit(
            records=records, start_seq=unit.start_seq,
            end_seq=unit.end_seq))
    return replace(page, units=tuple(units))


def snapshot_from_window(
        window: Any, session_ref: Any, command_visibility: Any = None,
        *, unit_limit: int | None = None) -> Snapshot:
    """从展示窗口尾页构造 Snapshot（unit 数预算；transcript 是交互页）。

    `state["transcript"]` 保留为交互页读取结果（由 Harness 公共面转换为
    `PageResult[InteractionUnit, InteractionPageMeta]`）；尾页最多
    `unit_limit` 个完整 unit（默认 20，范围 1..100），单 unit 多大都完整
    返回。没有 max_bytes/8 MiB 页预算。
    """
    page = window.tail(unit_limit)
    page = _filter_window_page(page, command_visibility)
    state = {
        "transcript": page,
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


def interaction_window_page_from_window(
        window: Any, *,
        cursor: int | None = None, direction: str = "backward",
        unit_limit: int | None = None,
        command_visibility: Any = None) -> Any:
    """从展示窗口读取一页交互结果（完整 unit；`limit` = unit 数）。

    `direction="backward"`：cursor=None 读尾页，否则读更旧一页；
    `direction="forward"`：必须给 cursor，读更新一页。cursor 只落完整
    unit 边界；`limit` 默认 20、范围 1..100；没有字节页预算。返回
    `InteractionWindowPage`；Harness 公共面转换为
    `PageResult[InteractionUnit, InteractionPageMeta]`。
    backward 页 `before_cursor` = 本页最旧选中 unit 的 start_seq；下一次
    `before(before_cursor)` 会进入候选 unit（候选更旧）；`has_more`
    表示仍有更旧完整 unit。forward 页 `after_cursor` = 本页最新选中
    unit 的 end_seq；下一次 `after(after_cursor)` 会进入候选 unit
    （候选更新）；`has_more` 表示仍有更新完整 unit。
    """
    from deeparche.product.orch.transcript_view import (
        InteractionWindowPage, validate_interaction_unit_limit)

    if direction not in ("backward", "forward"):
        raise ValueError(
            f"非法 interaction direction={direction!r}（只允许 "
            "backward/forward）")
    size = (None if unit_limit is None
            else validate_interaction_unit_limit(unit_limit))
    cursor_seq = validate_history_cursor(cursor)
    if direction == "forward" and cursor_seq is None:
        raise ValueError("direction='forward' 需要 cursor")
    page = None
    if direction == "backward":
        page = (window.tail(size) if cursor_seq is None
                else window.before(cursor_seq, size))
    else:
        page = window.after(cursor_seq, size)
    if page is None:
        page = InteractionWindowPage(
            units=(), start_seq=int(cursor_seq or 0),
            end_seq=int(cursor_seq or 0), has_more=False,
            before_cursor=None, after_cursor=None,
            view_epoch=int(window.base.view_epoch))
    return _filter_window_page(page, command_visibility)


def events_since_from_journal(
        journal: Any, session_ref: Any, after_seq: int,
        limit: int = EVENTS_SINCE_DEFAULT_LIMIT) -> Any:
    """从事件端口读取 `(after_seq, after_seq+limit]`（原始完整 payload）。

    返回分页 v2 `PageResult[EventEnvelope, EventPageMeta]`（type 注解经
    函数内导入，避免 `product.api` ↔ `product.harness` 的模块导入环）：
    `items` 是完整原始事件；`limit` 是原始事件数；`next_cursor` 只在
    `has_more=True` 时给出最后一条事件 seq。`truncated` 是游标越界信号
    （旧游标早于日志最早 seq），与展示字段裁切/字节预算无关。
    """
    from deeparche.core.event_window import MAX_PAGE_LIMIT
    from deeparche.product.harness.page import (
        EventPageMeta, PageCursor, PageResult)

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
    envelopes = tuple(EventEnvelope(
        session_ref=session_ref,
        seq=int(e["seq"]),
        event_id=str(e["event_id"]),
        kind=str(e["kind"]),
        payload=dict(e.get("payload") or {}),
        ts=str(e.get("ts") or ""),
    ) for e in selected)
    next_cursor = (
        PageCursor(kind="seq", value=int(envelopes[-1].seq),
                   direction="forward")
        if has_more and envelopes else None)
    return PageResult(
        items=envelopes,
        page=EventPageMeta(
            kind="event", has_more=has_more, next_cursor=next_cursor,
            truncated=truncated, snapshot_required=truncated))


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
    "CostComponentInfo", "CostReportInfo", "EventEnvelope",
    "interaction_window_page_from_window",
    "MoneyInfo", "PermissionDenied", "PricingInfo", "SessionNotOpen",
    "SessionRef", "Snapshot", "StaleGeneration", "ToolTimingView",
    "TurnCostInfo", "TurnTimingView", "record_turn_timing",
    "turn_timing_view", "UsageInfo", "ApprovalView",
]
