"""中性 transcript → 展示消息（Phase B 2026-10-23）。

职责边界：
- `orch/transcript.py` 只产中性记录（role ∈ user/assistant/tool/control）；
- 本模块把 `control` 映射成产品展示 role（command/internal/notice），
  并生成既有 CLI/服务面消费的 legacy message dict；
- **只读**：不写 EventLog、不写 messages_log 的权威内容；`refresh_messages_log`
  只是把派生缓存同步到调用方列表（单一写者 = 事件）。

模型消息不经过本模块（`build_messages` 字节不变）。
"""

from __future__ import annotations

import json
from collections import OrderedDict
from typing import Any, Iterable, Iterator, Mapping

from deeparche.core.event_window import DEFAULT_PAGE_LIMIT, validate_page_limit
from deeparche.core.tool_timing import project_tool_timings
from deeparche.core.types import Turn
from deeparche.orch.transcript import (
    ROLE_ASSISTANT, ROLE_CONTROL, ROLE_TOOL, ROLE_USER, DisplayPage,
    DisplayPageBase, DisplayProjector, TranscriptCache, TranscriptRecord,
    is_page_boundary, visible_count)
from deeparche.product.orch.command_visibility import (
    CommandVisibilityPolicy,
    filter_messages as _filter_command_messages,
    filter_records as _filter_command_records,
)

#: 展示 role（沿用历史 UI 词表；不进入模型）
COMMAND_ROLE = "command"
INTERNAL_ROLE = "internal"


def _plain(value: Any) -> Any:
    """冻结 payload → 展示 API 的普通 dict/list（保持 JSON 可序列化）。"""
    if isinstance(value, Mapping):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_plain(v) for v in value]
    if isinstance(value, tuple):
        return [_plain(v) for v in value]
    return value


def _meta(rec: TranscriptRecord) -> dict:
    meta = rec.payload.get("meta")
    return dict(meta) if isinstance(meta, dict) else {}


def _turn(rec: TranscriptRecord) -> Turn | None:
    raw = rec.payload.get("turn")
    if not isinstance(raw, Mapping):
        return None
    try:
        return Turn.from_dict(raw)
    except Exception:
        return None


def _assistant_message(turn: Turn, rec: TranscriptRecord) -> dict:
    meta = _meta(rec)
    content = turn.text or ""
    tool_calls = []
    for part in turn.parts:
        if part.type != "tool_call" or not part.tool_call_id:
            continue
        tool_calls.append({
            "id": part.tool_call_id,
            "type": "function",
            "function": {"name": part.tool_name or "",
                         "arguments": _plain(part.tool_arguments or {})},
        })
    msg: dict[str, Any] = {
        "role": "assistant", "content": content,
        "event_id": rec.event_id, "id": rec.event_id,
        "ts": meta.get("completed_at") or rec.ts}
    thinking = turn.reasoning_text or ""
    if thinking or tool_calls:
        msg["reasoning_content"] = thinking
    if tool_calls:
        msg["tool_calls"] = tool_calls
    if meta.get("duration_ms") is not None:
        msg["duration_ms"] = int(meta["duration_ms"])
    if meta.get("stopped"):
        msg["stopped"] = True
    return msg


def _user_message(turn: Turn, rec: TranscriptRecord) -> dict:
    meta = _meta(rec)
    msg: dict[str, Any] = {"role": "user", "content": turn.text or "",
                           "event_id": rec.event_id, "id": rec.event_id,
                           "ts": meta.get("ui_ts") or rec.ts}
    extra = meta.get("user_extra")
    if isinstance(extra, Mapping):
        msg.update(_plain(extra))
    return msg


def _tool_messages(turn: Turn, rec: TranscriptRecord,
                   tool_timings: Mapping[str, int] | None = None) -> list[dict]:
    out: list[dict] = []
    for part in turn.parts:
        if part.type != "tool_result":
            continue
        msg = {"role": "tool",
               "tool_call_id": part.tool_call_id or "",
               "name": part.tool_name or "",
               "content": part.tool_result or "",
               "event_id": rec.event_id, "id": rec.event_id, "ts": rec.ts}
        if part.error_code:
            msg["error_code"] = part.error_code
        if tool_timings is not None:
            duration = tool_timings.get(part.tool_call_id or "")
            if isinstance(duration, int):
                msg["duration_ms"] = duration
        out.append(msg)
    return out


def _control_messages(rec: TranscriptRecord) -> list[dict]:
    p = rec.payload
    if rec.kind == "sys_command":
        direction = str(p.get("direction") or "input")
        msg = {"role": COMMAND_ROLE, "kind": direction,
               "content": str(p.get("text") or ""),
               "event_id": rec.event_id, "id": rec.event_id, "ts": rec.ts}
        if p.get("command"):
            msg["command_name"] = str(p["command"])
        if p.get("arg"):
            msg["arg"] = str(p["arg"])
        if p.get("call_id"):
            msg["call_id"] = str(p["call_id"])
        if p.get("error"):
            msg["error"] = str(p["error"])
        return [msg]
    if rec.kind == "sys_internal":
        kind = str(p.get("kind") or "")
        msg = {"role": INTERNAL_ROLE, "kind": kind,
               "content": str(p.get("text") or ""),
               "event_id": rec.event_id, "id": rec.event_id, "ts": rec.ts}
        for key, value in p.items():
            if key not in ("kind", "text"):
                msg[key] = value
        return [msg]
    if rec.kind == "sys_approval":
        if str(p.get("status") or "") == "requested":
            return []
        return [{"role": INTERNAL_ROLE, "kind": "approval",
                 "content": (f"{p.get('tool_name') or '(未命名)'} → "
                             f"{p.get('status') or 'unknown'}"
                             f"（决策方: {p.get('decider') or 'unknown'}）"),
                 "event_id": rec.event_id, "id": rec.event_id, "ts": rec.ts}]
    if rec.kind == "notice":
        return [{"role": "user", "kind": str(p.get("notice_kind") or "system"),
                 "content": str(p.get("text") or ""),
                 "event_id": rec.event_id, "id": rec.event_id, "ts": rec.ts}]
    return []


def to_messages(records: Iterable[TranscriptRecord], *,
                tool_timings: Mapping[str, int] | None = None) -> list[dict]:
    """中性 records → legacy UI messages（仅 visible；不写盘）。"""
    out: list[dict] = []
    for rec in records:
        if not rec.visible:
            continue
        if rec.role == ROLE_CONTROL or rec.kind == "notice":
            out.extend(_control_messages(rec))
            continue
        turn = _turn(rec)
        if turn is None:
            continue
        if rec.role == ROLE_USER:
            msg = _user_message(turn, rec)
            if rec.kind == "compaction":
                comp = rec.payload.get("compaction")
                if isinstance(comp, dict):
                    msg["kind"] = "compaction"
                    msg["compaction"] = dict(comp)
            out.append(msg)
        elif rec.role == ROLE_ASSISTANT:
            out.append(_assistant_message(turn, rec))
        elif rec.role == ROLE_TOOL:
            out.extend(_tool_messages(turn, rec, tool_timings))
    return out


def filter_display_records(
        records: Iterable[TranscriptRecord],
        policy: CommandVisibilityPolicy | None) -> list[TranscriptRecord]:
    """产品展示投影：按命令可见性过滤中性 records（不修改原记录/visible）。"""
    return _filter_command_records(records, policy)


def filter_display_messages(
        messages: Iterable[dict],
        policy: CommandVisibilityPolicy | None) -> list[dict]:
    """产品展示投影：按命令可见性过滤 legacy messages（不修改原消息）。"""
    return _filter_command_messages(messages, policy)


def turns_only(records: Iterable[TranscriptRecord]) -> list[dict]:
    """仅协议 turn 的展示消息（供 `sync_index_from` / revert 定位）。"""
    msgs = to_messages(records)
    return [m for m in msgs
            if m.get("role") in ("user", "assistant", "tool")
            and m.get("kind") != "notice"]


def visible_turns_count(records: Iterable[TranscriptRecord]) -> int:
    """可见协议 turn 记录数（不含 control/notice）。"""
    return sum(1 for r in records
               if r.visible and r.role in (ROLE_USER, ROLE_ASSISTANT, ROLE_TOOL)
               and r.kind in ("turn", "compaction"))


def visible_message_count(records: Iterable[TranscriptRecord]) -> int:
    """可见 transcript 记录数（含 control/notice——C4 message_count）。"""
    return visible_count(records)


#: `page_before` 的“最后一个事件”哨兵（seq 只用于比较，不写盘）。
_MAX_SEQ = 2 ** 62

#: 展示页内存缓存页数（默认/上限——产品配置透传的契约单源）。
DEFAULT_EVENT_PAGE_CACHE_PAGES = 3
MAX_EVENT_PAGE_CACHE_PAGES = 16


class TranscriptWindow:
    """展示尾页 / 历史页读取器（EventJournal 为唯一真源）。

    - 只调用 `page_before/page_after/iter_events`（不调用 `load_events`）；
    - 页基线（reset/revert/overlay 元数据）按需增量扩展，记录从不常驻；
      目标解析用增量维护的 event_id → seq 坐标映射，不逐目标 `get_event`；
    - 页缓存有界（默认 3 页，上限 16；构造参数非法即 fail-visible）；
      缓存只是派生投影，不写盘、不是第二内容源。
    """

    def __init__(self, journal: Any, *,
                 page_events: int = DEFAULT_PAGE_LIMIT,
                 max_cached_pages: int = DEFAULT_EVENT_PAGE_CACHE_PAGES) -> None:
        self._journal = journal
        self._page_events = validate_page_limit(page_events)
        if (isinstance(max_cached_pages, bool)
                or not isinstance(max_cached_pages, int)
                or not 1 <= max_cached_pages <= MAX_EVENT_PAGE_CACHE_PAGES):
            raise ValueError(
                "max_cached_pages 必须在 "
                f"1..{MAX_EVENT_PAGE_CACHE_PAGES}，实际 {max_cached_pages!r}")
        self._max_cached_pages = max_cached_pages
        self._base: DisplayPageBase | None = None
        #: event_id → seq 坐标（只存元数据；页基线目标解析用，不重扫日志）。
        self._seq_by_id: dict[str, int] = {}
        self._cache: OrderedDict[tuple, DisplayPage] = OrderedDict()

    # -- 基线 -----------------------------------------------------------

    def _remember_seqs(self, events: Iterable) -> Iterator:
        """记录本段事件坐标后原样产出（单遍；不保留事件内容）。"""
        for raw in events:
            eid = str((raw.get("event_id") if isinstance(raw, Mapping)
                       else getattr(raw, "event_id", "")) or "")
            seq = raw.get("seq") if isinstance(raw, Mapping) else getattr(
                raw, "seq", None)
            if eid and isinstance(seq, int):
                self._seq_by_id[eid] = int(seq)
            yield raw

    def _latest_seq(self) -> int:
        page = self._journal.page_before(_MAX_SEQ, 1)
        return int(page.end_seq) if page.events else 0

    def _iter_chunks(self, cursor: int, latest: int) -> Iterator[list]:
        while cursor < latest:
            page = self._journal.page_after(cursor, self._page_events)
            events = list(page.events)
            if not events:
                return
            yield events
            new_cursor = int(page.end_seq)
            if new_cursor <= cursor:
                return
            cursor = new_cursor
            if not page.has_after:
                return

    def _has_records_before(self, cursor: int) -> bool:
        """cursor 之前是否还有展示记录（跳过 epoch/纯 overlay 前缀）。

        用于避免 `before_cursor` 指向一个只含纯状态事件、投影为空的页；
        不缓存记录，只按页扫描事件 kind。
        """
        base = self._base
        last_reset = (base.last_reset_seq
                      if base is not None and base.last_reset_seq is not None
                      else None)
        pos = int(cursor)
        while pos > 0:
            page = self._journal.page_before(pos, self._page_events)
            events = list(page.events)
            if not events:
                return False
            for ev in events:
                rec = DisplayProjector.record_for_event(ev)
                if rec is None:
                    continue
                seq = ev.get("seq") if isinstance(ev, Mapping) else None
                if (last_reset is not None and isinstance(seq, int)
                        and seq <= int(last_reset)
                        and rec.role != ROLE_CONTROL):
                    continue
                return True
            if not page.has_before:
                return False
            pos = int(events[0]["seq"])
        return False

    def _refresh_base(self) -> DisplayPageBase:
        latest = self._latest_seq()
        if self._base is None:
            base = DisplayProjector.empty_page_base()
            self._seq_by_id = {}
            if latest:
                if hasattr(self._journal, "iter_events"):
                    base = DisplayProjector.extend_page_base(
                        base, self._remember_seqs(self._journal.iter_events()),
                        seq_by_id=self._seq_by_id)
                else:
                    for chunk in self._iter_chunks(0, latest):
                        base = DisplayProjector.extend_page_base(
                            base, self._remember_seqs(chunk),
                            seq_by_id=self._seq_by_id)
            self._base = base
            return base
        if latest < self._base.last_seq:
            raise ValueError(
                "事件日志 seq 回退（会话被截断/替换）——拒绝展示缓存")
        if latest > self._base.last_seq:
            base = self._base
            for chunk in self._iter_chunks(base.last_seq, latest):
                base = DisplayProjector.extend_page_base(
                    base, self._remember_seqs(chunk),
                    seq_by_id=self._seq_by_id)
            self._base = base
        return self._base

    # -- 页读取 ---------------------------------------------------------

    def _remember(self, key: tuple, page: DisplayPage) -> DisplayPage:
        self._cache[key] = page
        self._cache.move_to_end(key)
        while len(self._cache) > self._max_cached_pages:
            self._cache.popitem(last=False)
        return page

    def _page(self, events: list, *, has_more: bool) -> DisplayPage | None:
        if not events:
            return None
        base = self._base
        assert base is not None
        first = int(events[0]["seq"])
        last = int(events[-1]["seq"])
        records = DisplayProjector.project_page(events, base, start_seq=first)
        return DisplayPage(
            records=records,
            start_seq=first,
            end_seq=last,
            has_more=bool(has_more),
            before_cursor=first if has_more else None,
            after_cursor=last if last < base.last_seq else None,
            view_epoch=base.view_epoch,
            tool_timings=[t.to_dict() for t in project_tool_timings(events)],
        )

    def _read_before(self, cursor: int, limit: int) -> tuple[list, bool]:
        """读 cursor 之前的一页，并把页起点前移到完整回合边界。"""
        page = self._journal.page_before(cursor, limit)
        events = list(page.events)
        has_before = bool(page.has_before)
        while events:
            start = next((i for i, ev in enumerate(events)
                          if is_page_boundary(ev)), None)
            if start is not None:
                return events[start:], bool(has_before or start > 0)
            if not has_before:
                return events, False
            prev = self._journal.page_before(int(events[0]["seq"]), limit)
            if not prev.events:
                return events, False
            events = list(prev.events) + events
            has_before = bool(prev.has_before)
        return [], False

    def _read_after(self, cursor: int, limit: int) -> tuple[list, bool]:
        """读 cursor 之后的一页，并在下一个回合边界前收尾（不拆 tool 批次）。"""
        page = self._journal.page_after(cursor, limit)
        events = list(page.events)
        has_after = bool(page.has_after)
        while events:
            boundary = next((i for i in range(1, len(events))
                             if is_page_boundary(events[i])), None)
            if boundary is not None:
                return events[:boundary], True
            if not has_after:
                return events, False
            more = self._journal.page_after(int(events[-1]["seq"]), limit)
            extra = list(more.events)
            if not extra:
                return events, False
            events.extend(extra)
            has_after = bool(more.has_after)
        return [], False

    @property
    def base(self) -> DisplayPageBase:
        """当前页基线（只含元数据；随 journal 增长增量扩展）。"""
        return self._refresh_base()

    def tail(self, limit: int | None = None) -> DisplayPage:
        """初始尾页（同步读取；不加载全量事件）。"""
        base = self._refresh_base()
        size = self._page_events if limit is None else validate_page_limit(limit)
        key = ("tail", size, base.last_seq)
        cached = self._cache.get(key)
        if cached is not None:
            self._cache.move_to_end(key)
            return cached
        events, has_more = self._read_before(_MAX_SEQ, size)
        page = self._page(events, has_more=has_more)
        if page is None:
            page = DisplayPage([], 0, 0, False, None, None, base.view_epoch)
        elif (page.before_cursor is not None
              and not self._has_records_before(page.before_cursor)):
            page.before_cursor = None
            page.has_more = False
        return self._remember(key, page)

    def before(self, cursor: int, limit: int | None = None) -> DisplayPage | None:
        """读 cursor（不含）之前的一页；无更旧事件 → None。"""
        if not isinstance(cursor, int) or cursor < 0:
            raise ValueError(f"非法 history cursor={cursor!r}")
        base = self._refresh_base()
        size = self._page_events if limit is None else validate_page_limit(limit)
        key = ("before", cursor, size, base.last_seq)
        cached = self._cache.get(key)
        if cached is not None:
            self._cache.move_to_end(key)
            return cached
        events, has_more = self._read_before(cursor, size)
        page = self._page(events, has_more=has_more)
        while page is not None and not page.records:
            if page.before_cursor is None:
                return None
            events, has_more = self._read_before(page.before_cursor, size)
            page = self._page(events, has_more=has_more)
        if page is None:
            return None
        if (page.before_cursor is not None
                and not self._has_records_before(page.before_cursor)):
            page.before_cursor = None
            page.has_more = False
        return self._remember(key, page)

    def after(self, cursor: int, limit: int | None = None) -> DisplayPage | None:
        """读 cursor（不含）之后的一页；无更新事件 → None。"""
        if not isinstance(cursor, int) or cursor < 0:
            raise ValueError(f"非法 history cursor={cursor!r}")
        base = self._refresh_base()
        size = self._page_events if limit is None else validate_page_limit(limit)
        key = ("after", cursor, size, base.last_seq)
        cached = self._cache.get(key)
        if cached is not None:
            self._cache.move_to_end(key)
            return cached
        events, _has_newer = self._read_after(cursor, size)
        page = self._page(events, has_more=cursor > 0)
        if page is None:
            return None
        page.before_cursor = int(events[0]["seq"]) if cursor > 0 else None
        return self._remember(key, page)

    def iter_pages(self, limit: int | None = None) -> Iterator[DisplayPage]:
        """从最旧到最新逐页读取（流式；调用方逐页渲染/丢弃）。"""
        size = self._page_events if limit is None else validate_page_limit(limit)
        cursor = 0
        while True:
            page = self.after(cursor, size)
            if page is None:
                return
            yield page
            if page.after_cursor is None:
                return
            if page.after_cursor <= cursor:
                return
            cursor = page.after_cursor

    @property
    def cached_pages(self) -> int:
        """当前页缓存条数（有界；诊断/测试用）。"""
        return len(self._cache)


def messages_from_page(page: DisplayPage) -> list[dict]:
    """一页展示记录 → legacy UI messages（只读派生）。"""
    timings = {
        str(row.get("call_id") or ""): int(row.get("duration_ms"))
        for row in page.tool_timings
        if isinstance(row, Mapping)
        and str(row.get("call_id") or "")
        and isinstance(row.get("duration_ms"), int)
    }
    return to_messages(page.records, tool_timings=timings)


def refresh_messages_log(context: Any, messages_log: list[dict]) -> list[dict]:
    """把事件派生 transcript 同步到调用方缓存列表（不产生第二内容源）。"""
    cache = getattr(context, "_transcript_cache", None)
    if not isinstance(cache, TranscriptCache):
        cache = TranscriptCache()
        setattr(context, "_transcript_cache", cache)
    records = cache.refresh(context)
    if cache._messages is None or cache._messages_full:
        msgs = to_messages(records)
        cache.set_messages(msgs, full=False)
    else:
        start = int(getattr(cache, "_new_record_start", 0))
        count = int(getattr(cache, "_new_record_count", 0))
        new_records = records[start:start + count]
        if new_records:
            cache._messages.extend(to_messages(new_records))
            cache._new_record_start = len(records)
            cache._new_record_count = 0
        msgs = cache._messages
    messages_log[:] = msgs
    return msgs


def messages_from_transcript(
        records: Iterable[TranscriptRecord], *,
        tool_timings: Mapping[str, int] | None = None) -> list[dict]:
    return to_messages(records, tool_timings=tool_timings)


__all__ = [
    "to_messages", "turns_only", "visible_turns_count",
    "visible_message_count", "refresh_messages_log",
    "messages_from_transcript", "messages_from_page", "TranscriptWindow",
    "filter_display_records", "filter_display_messages",
    "DEFAULT_EVENT_PAGE_CACHE_PAGES", "MAX_EVENT_PAGE_CACHE_PAGES",
]
