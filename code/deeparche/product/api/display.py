"""API 展示面值对象与错误（不依赖具体 Display/Channel）。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TypedDict

from deeparche.product.orch.approval_api import ApprovalView


class ToolTimingView(TypedDict):
    """统一工具执行耗时（API 展示面；sys_tool_timing 派生）。"""

    call_id: str
    tool_name: str
    duration_ms: int
    read_only: bool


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

    `state["transcript"]` 是**尾页**记录（与 `HistoryPage.records` 同形）；
    旧页通过 `history_page(cursor=before_cursor)` 读取。`cursor` 是尾页
    最后事件的 seq（全局稳定坐标），`has_more` 表示还有更旧的历史页。
    只有一个当前契约；不携带版本标识，也不提供全量 transcript 回退。
    """

    session_ref: SessionRef
    cursor: int
    state: dict
    ts: str
    before_cursor: int | None = None
    has_more: bool = False


@dataclass(frozen=True)
class HistoryPage:
    """历史展示页（EventLog 派生；有界页，不是第二内容真源）。

    `before_cursor`/`after_cursor` 可直接回传 `history_page(cursor=...)`；
    `records` 形状 = `TranscriptRecord.to_dict()`（与 snapshot.transcript 同形）。
    """

    session_ref: SessionRef
    cursor: int
    before_cursor: int | None
    after_cursor: int | None
    has_more: bool
    records: list[dict] = field(default_factory=list)
    tool_timings: list[ToolTimingView] = field(default_factory=list)
    view_epoch: int = 0


__all__ = [
    "ApprovalInfo", "Attachment", "AttachmentError", "AttachConflict",
    "EventBatch", "EventEnvelope", "HistoryPage", "PermissionDenied",
    "SessionNotOpen", "SessionRef", "Snapshot", "StaleGeneration",
    "ToolTimingView", "ApprovalView",
]
