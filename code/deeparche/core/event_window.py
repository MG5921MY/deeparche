"""有界事件窗口的纯契约（Phase 0）。

本模块只定义数据形状与只读协议：无 IO、无路径解析、无 orch/product 依赖。
EventArchive 的实现由 orch/event_journal.py 提供；core 不感知磁盘布局。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol

DEFAULT_PAGE_LIMIT = 100
MAX_PAGE_LIMIT = 1000
EVENT_TARGETS_DEFAULT_LIMIT = 100
EVENT_TARGETS_MAX_LIMIT = 500
PAGE_DIRECTIONS = ("before", "after")


class EventWindowError(ValueError):
    """事件窗口契约错误（非法 cursor/limit）。"""


class EventNotFoundError(EventWindowError):
    """event_id 不存在（显式，不返回空事件）。"""


class EventIndexCorrupt(EventWindowError):
    """稀疏索引损坏（fail-visible；可显式 rebuild）。"""


class ContextWindowError(EventWindowError):
    """模型上下文窗口契约错误（缺 schema/引用缺失/边界非法）。"""


@dataclass(frozen=True)
class EventCursor:
    """分页锚点：seq + 方向（只用于读取，不是内容真源）。"""

    seq: int
    direction: Literal["before", "after"] = "before"

    def __post_init__(self) -> None:
        if not isinstance(self.seq, int) or self.seq < 0:
            raise EventWindowError(f"非法 EventCursor.seq={self.seq!r}")
        if self.direction not in PAGE_DIRECTIONS:
            raise EventWindowError(
                f"非法 EventCursor.direction={self.direction!r}")


@dataclass(frozen=True)
class EventPage:
    """一段连续事件页（events 按 seq 升序；不承诺全量历史）。"""

    events: tuple[dict[str, Any], ...]
    start_seq: int
    end_seq: int
    has_before: bool
    has_after: bool

    def __post_init__(self) -> None:
        if self.start_seq < 0 or self.end_seq < 0:
            raise EventWindowError("EventPage seq 不能为负")
        if self.events and (self.start_seq != int(self.events[0]["seq"])
                            or self.end_seq != int(self.events[-1]["seq"])):
            raise EventWindowError(
                "EventPage start/end 必须与首尾事件 seq 一致")


@dataclass(frozen=True)
class WindowCheckpoint:
    """持久窗口检查点（仅元数据；事件内容仍以 EventJournal 为准）。"""

    window_id: str
    from_seq: int
    through_seq: int
    summary_event_id: str | None = None
    retained_tail_start_id: str | None = None
    reason: str = ""

    def __post_init__(self) -> None:
        if not self.window_id:
            raise EventWindowError("WindowCheckpoint.window_id 不能为空")
        if self.from_seq < 0 or self.through_seq < 0:
            raise EventWindowError("WindowCheckpoint seq 不能为负")
        if self.from_seq > self.through_seq:
            raise EventWindowError(
                "WindowCheckpoint.from_seq 不能大于 through_seq")


#: `ContextWindowCheckpoint` / `ContextWindow` 的必填字段（缺一即 fail-visible）。
CONTEXT_WINDOW_CHECKPOINT_FIELDS: tuple[str, ...] = (
    "window_id",
    "from_seq",
    "through_seq",
    "summary_event_id",
    "retained_tail_start_id",
    "pinned_event_ids",
    "prefix_event_ids",
    "window_event_ids",
    "reason",
)

#: `sys_branch` 的必填字段（B3 单事件——缺一即 fail-visible）。
#: `target_user_event_id` / `target_user_seq` 是可选的新增审计字段：
#: 旧分支事件缺少它们仍可按 `target_event_id` 投影（不迁移、不伪造 selected）。
BRANCH_MARKER_FIELDS: tuple[str, ...] = (
    "branch_id",
    "target_event_id",
    "target_seq",
    "source_window_id",
    "branch_head_event_id",
    "reason",
)

#: 旧双事件 payload 字段：出现即拒绝（不迁移/不双读；调用方重建分支）。
_LEGACY_BRANCH_FIELDS: tuple[str, ...] = ("revert_event_id",)

#: durable 分支产生原因（值域固定——不做开放扩展）。
BRANCH_REASONS: tuple[str, ...] = ("revert", "undo")


def _require_str(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ContextWindowError(f"{field} 必须是非空字符串：{value!r}")
    return value


def _require_seq(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ContextWindowError(f"{field} 必须是非负整数：{value!r}")
    return value


def _require_id_tuple(value: Any, field: str) -> tuple[str, ...]:
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise ContextWindowError(f"{field} 必须是字符串序列：{value!r}")
    out = tuple(_require_str(item, field) for item in value)
    if len(out) != len(set(out)):
        raise ContextWindowError(f"{field} 含重复 event_id: {out!r}")
    return out


@dataclass(frozen=True)
class ContextWindowCheckpoint:
    """durable 模型窗口边界（B5：`sys_compaction` 单事件 payload 的纯数据契约）。

    只描述窗口元数据；事件内容仍以 EventJournal 为唯一真源。
    所有引用（summary/pinned/prefix/tail/window_event_ids）都必须能在
    事件日志中按 event_id 解析——缺失即 fail-visible，不做静默裁剪。
    旧 `sys_context_window` 双事件已 fail-visible，不提供兼容读取。
    """

    window_id: str
    from_seq: int
    through_seq: int
    summary_event_id: str
    retained_tail_start_id: str | None
    pinned_event_ids: tuple[str, ...]
    prefix_event_ids: tuple[str, ...]
    window_event_ids: tuple[str, ...]
    reason: str = "compaction"

    def __post_init__(self) -> None:
        _require_str(self.window_id, "window_id")
        _require_seq(self.from_seq, "from_seq")
        _require_seq(self.through_seq, "through_seq")
        if self.from_seq > self.through_seq:
            raise ContextWindowError(
                "ContextWindowCheckpoint.from_seq 不能大于 through_seq")
        _require_str(self.summary_event_id, "summary_event_id")
        if self.retained_tail_start_id is not None:
            _require_str(self.retained_tail_start_id,
                         "retained_tail_start_id")
        pinned = _require_id_tuple(self.pinned_event_ids,
                                   "pinned_event_ids")
        prefix = _require_id_tuple(self.prefix_event_ids,
                                   "prefix_event_ids")
        window_ids = _require_id_tuple(self.window_event_ids,
                                       "window_event_ids")
        if self.summary_event_id not in window_ids:
            raise ContextWindowError(
                "ContextWindowCheckpoint.window_event_ids 必须包含 "
                "summary_event_id")
        if (self.retained_tail_start_id is not None
                and self.retained_tail_start_id not in window_ids):
            raise ContextWindowError(
                "ContextWindowCheckpoint.window_event_ids 必须包含 "
                "retained_tail_start_id")
        missing = (set(pinned) | set(prefix)) - set(window_ids)
        if missing:
            raise ContextWindowError(
                f"ContextWindowCheckpoint 引用不在窗口内: {sorted(missing)}")
        _require_str(self.reason, "reason")
        object.__setattr__(self, "pinned_event_ids", pinned)
        object.__setattr__(self, "prefix_event_ids", prefix)
        object.__setattr__(self, "window_event_ids", window_ids)

    def to_dict(self) -> dict[str, Any]:
        return {
            "window_id": self.window_id,
            "from_seq": self.from_seq,
            "through_seq": self.through_seq,
            "summary_event_id": self.summary_event_id,
            "retained_tail_start_id": self.retained_tail_start_id,
            "pinned_event_ids": list(self.pinned_event_ids),
            "prefix_event_ids": list(self.prefix_event_ids),
            "window_event_ids": list(self.window_event_ids),
            "reason": self.reason,
        }

    @classmethod
    def from_dict(cls, data: Any) -> "ContextWindowCheckpoint":
        if not isinstance(data, Mapping):
            raise ContextWindowError(
                f"上下文窗口 schema 必须是对象：{type(data).__name__}")
        missing = [k for k in CONTEXT_WINDOW_CHECKPOINT_FIELDS
                   if k not in data]
        if missing:
            raise ContextWindowError(
                f"上下文窗口 schema 缺少字段: {missing}")
        return cls(
            window_id=data.get("window_id"),
            from_seq=data.get("from_seq"),
            through_seq=data.get("through_seq"),
            summary_event_id=data.get("summary_event_id"),
            retained_tail_start_id=data.get("retained_tail_start_id"),
            pinned_event_ids=data.get("pinned_event_ids"),
            prefix_event_ids=data.get("prefix_event_ids"),
            window_event_ids=data.get("window_event_ids"),
            reason=data.get("reason"),
        )


@dataclass(frozen=True)
class BranchMarker:
    """durable 分支坐标（`sys_branch` 的纯数据契约）。

    只描述“目标在被隐藏的哪里”，不携带内容：
    - 该 `sys_branch` **同时**是 revert 与分支坐标（B3 单事件）；
    - `target_event_id` / `target_seq`：分支视图的最后一个保留事件
      （None/0 = 空视图）；非空时 target_seq 必须由 target_event_id
      推导，loader 交叉校验，不自动修正；
    - `source_window_id`：回滚发生时活动窗口（None = 当时无窗口）；
    - `branch_head_event_id`：回滚前的视图头（undo 恢复目标）；
    - `target_user_event_id` / `target_user_seq`：用户选择的 user turn
      start（仅 user target 回退写入；checkpoint/undo 为 None/0）；
    - `reason`：`revert` / `undo`。
    """

    branch_id: str
    target_event_id: str | None
    target_seq: int
    source_window_id: str | None
    branch_head_event_id: str | None
    reason: str
    target_user_event_id: str | None = None
    target_user_seq: int = 0

    def __post_init__(self) -> None:
        _require_str(self.branch_id, "branch_id")
        _require_seq(self.target_seq, "target_seq")
        if self.target_event_id is None:
            if self.target_seq != 0:
                raise ContextWindowError(
                    "BranchMarker 空视图的 target_seq 必须为 0")
        else:
            _require_str(self.target_event_id, "target_event_id")
            if self.target_seq <= 0:
                raise ContextWindowError(
                    "BranchMarker 非空视图的 target_seq 必须 > 0")
        if self.source_window_id is not None:
            _require_str(self.source_window_id, "source_window_id")
        if self.branch_head_event_id is not None:
            _require_str(self.branch_head_event_id, "branch_head_event_id")
        if self.target_user_event_id is None:
            if self.target_user_seq != 0:
                raise ContextWindowError(
                    "BranchMarker 无 selected user 时 target_user_seq 必须为 0")
        else:
            _require_str(self.target_user_event_id, "target_user_event_id")
            if self.target_user_seq <= 0:
                raise ContextWindowError(
                    "BranchMarker target_user_seq 必须 > 0")
            if self.target_user_seq <= self.target_seq:
                raise ContextWindowError(
                    "BranchMarker selected user 必须位于 cut boundary 之后")
        if self.reason not in BRANCH_REASONS:
            raise ContextWindowError(
                f"BranchMarker.reason 非法：{self.reason!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "branch_id": self.branch_id,
            "target_event_id": self.target_event_id,
            "target_seq": self.target_seq,
            "source_window_id": self.source_window_id,
            "branch_head_event_id": self.branch_head_event_id,
            "reason": self.reason,
            "target_user_event_id": self.target_user_event_id,
            "target_user_seq": self.target_user_seq,
        }

    @classmethod
    def from_dict(cls, data: Any) -> "BranchMarker":
        if not isinstance(data, Mapping):
            raise ContextWindowError(
                f"分支 schema 必须是对象：{type(data).__name__}")
        legacy = [k for k in _LEGACY_BRANCH_FIELDS if k in data]
        if legacy:
            raise ContextWindowError(
                "旧双事件分支 schema 不受支持（B3 单事件）："
                f"{legacy}；请删除或重建该会话，不迁移/不双读")
        missing = [k for k in BRANCH_MARKER_FIELDS if k not in data]
        if missing:
            raise ContextWindowError(
                f"分支 schema 缺少字段: {missing}")
        return cls(
            branch_id=data.get("branch_id"),
            target_event_id=data.get("target_event_id"),
            target_seq=data.get("target_seq"),
            source_window_id=data.get("source_window_id"),
            branch_head_event_id=data.get("branch_head_event_id"),
            reason=data.get("reason"),
            target_user_event_id=data.get("target_user_event_id"),
            target_user_seq=data.get("target_user_seq") or 0,
        )


@dataclass(frozen=True)
class ContextWindow:
    """当前模型窗口的纯数据视图（由 checkpoint + 事件投影重建）。

    `event_ids` 是当前模型可见事件的稳定 event_id 序列（窗口边界 + 之后
    追加的事件）；它只用于缓存有界性/重建校验，不是内容真源。
    """

    window_id: str
    from_seq: int
    through_seq: int
    summary_event_id: str
    retained_tail_start_id: str | None
    pinned_event_ids: tuple[str, ...]
    prefix_event_ids: tuple[str, ...]
    reason: str
    event_ids: tuple[str, ...]

    def __post_init__(self) -> None:
        _require_str(self.window_id, "window_id")
        _require_seq(self.from_seq, "from_seq")
        _require_seq(self.through_seq, "through_seq")
        if self.from_seq > self.through_seq:
            raise ContextWindowError(
                "ContextWindow.from_seq 不能大于 through_seq")
        _require_str(self.summary_event_id, "summary_event_id")
        if self.retained_tail_start_id is not None:
            _require_str(self.retained_tail_start_id,
                         "retained_tail_start_id")
        pinned = _require_id_tuple(self.pinned_event_ids,
                                   "pinned_event_ids")
        prefix = _require_id_tuple(self.prefix_event_ids,
                                   "prefix_event_ids")
        event_ids = _require_id_tuple(self.event_ids, "event_ids")
        if self.summary_event_id not in event_ids:
            raise ContextWindowError(
                "ContextWindow.event_ids 必须包含 summary_event_id")
        if (self.retained_tail_start_id is not None
                and self.retained_tail_start_id not in event_ids):
            raise ContextWindowError(
                "ContextWindow.event_ids 必须包含 retained_tail_start_id")
        missing = (set(pinned) | set(prefix)) - set(event_ids)
        if missing:
            raise ContextWindowError(
                f"ContextWindow 引用不在窗口内: {sorted(missing)}")
        _require_str(self.reason, "reason")
        object.__setattr__(self, "pinned_event_ids", pinned)
        object.__setattr__(self, "prefix_event_ids", prefix)
        object.__setattr__(self, "event_ids", event_ids)

    @classmethod
    def from_checkpoint(
        cls, checkpoint: ContextWindowCheckpoint,
        event_ids: Sequence[str], *, through_seq: int | None = None,
    ) -> "ContextWindow":
        return cls(
            window_id=checkpoint.window_id,
            from_seq=checkpoint.from_seq,
            through_seq=(checkpoint.through_seq if through_seq is None
                         else through_seq),
            summary_event_id=checkpoint.summary_event_id,
            retained_tail_start_id=checkpoint.retained_tail_start_id,
            pinned_event_ids=checkpoint.pinned_event_ids,
            prefix_event_ids=checkpoint.prefix_event_ids,
            reason=checkpoint.reason,
            event_ids=tuple(event_ids),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "window_id": self.window_id,
            "from_seq": self.from_seq,
            "through_seq": self.through_seq,
            "summary_event_id": self.summary_event_id,
            "retained_tail_start_id": self.retained_tail_start_id,
            "pinned_event_ids": list(self.pinned_event_ids),
            "prefix_event_ids": list(self.prefix_event_ids),
            "reason": self.reason,
            "event_ids": list(self.event_ids),
        }


class EventArchive(Protocol):
    """只读事件归档（分页 + 单事件查找；实现不得返回全量列表）。"""

    def page_before(self, seq: int, limit: int = DEFAULT_PAGE_LIMIT) -> EventPage:
        ...

    def page_after(self, seq: int, limit: int = DEFAULT_PAGE_LIMIT) -> EventPage:
        ...

    def get_event(self, event_id: str) -> dict[str, Any]:
        ...


def validate_page_limit(limit: int) -> int:
    if not isinstance(limit, int) or limit < 1:
        raise EventWindowError(f"非法 page limit={limit!r}")
    if limit > MAX_PAGE_LIMIT:
        raise EventWindowError(
            f"page limit 超过上限 {MAX_PAGE_LIMIT}: {limit}")
    return limit


def resolve_window_events(
    events: Sequence[Mapping[str, Any]],
    checkpoint: ContextWindowCheckpoint,
    archive: EventArchive | None = None,
) -> list[dict[str, Any]]:
    """补齐窗口引用并按 seq 排序（不注入窗口之外的全量历史）。

    `checkpoint.window_event_ids` 是模型窗口的唯一引用集；缺失引用必须
    能从 `archive.get_event(event_id)` 解析，否则 `ContextWindowError`
    （fail-visible——不做兼容双读/静默裁剪）。返回的 list 只含传入事件 +
    解析出的引用事件，不复制 payload 以外内容。
    """
    items: list[dict[str, Any]] = [dict(ev) for ev in events]
    by_id = {str(ev.get("event_id") or ""): ev for ev in items}
    for eid in checkpoint.window_event_ids:
        if eid in by_id:
            continue
        if archive is None:
            raise ContextWindowError(
                f"上下文窗口引用缺失且无归档：{eid}")
        try:
            raw = archive.get_event(eid)
        except EventWindowError as exc:
            raise ContextWindowError(
                f"上下文窗口引用无法从事件归档解析：{eid}") from exc
        rec = dict(raw)
        if str(rec.get("event_id") or "") != eid:
            raise ContextWindowError(
                f"事件归档返回了错误事件：期望 {eid}，"
                f"实际 {rec.get('event_id')!r}")
        items.append(rec)
        by_id[eid] = rec
    items.sort(key=lambda ev: int(ev.get("seq") or 0))
    return items


__all__ = [
    "DEFAULT_PAGE_LIMIT", "MAX_PAGE_LIMIT",
    "EVENT_TARGETS_DEFAULT_LIMIT", "EVENT_TARGETS_MAX_LIMIT",
    "PAGE_DIRECTIONS",
    "EventWindowError", "EventNotFoundError", "EventIndexCorrupt",
    "ContextWindowError", "CONTEXT_WINDOW_CHECKPOINT_FIELDS",
    "BRANCH_MARKER_FIELDS", "BRANCH_REASONS",
    "EventCursor", "EventPage", "WindowCheckpoint",
    "ContextWindowCheckpoint", "ContextWindow", "BranchMarker",
    "EventArchive", "validate_page_limit", "resolve_window_events",
]
