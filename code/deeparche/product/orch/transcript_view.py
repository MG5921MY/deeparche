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
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence, TypeVar

from deeparche.core.context import (
    KIND_BRANCH, KIND_RECOVERY, KIND_RESET, KIND_REVERT)
from deeparche.core.event_window import DEFAULT_PAGE_LIMIT, validate_page_limit
from deeparche.core.tool_timing import project_tool_timings
from deeparche.core.types import Turn
from deeparche.orch.transcript import (
    ROLE_ASSISTANT, ROLE_CONTROL, ROLE_TOOL, ROLE_USER, PAGE_BASE_KINDS,
    CompactionOperation, DisplayPage, DisplayPageBase, DisplayProjector,
    TranscriptCache, TranscriptRecord,
    project_compaction_operations, visible_count)
from deeparche.product.orch.command_visibility import (
    CommandVisibilityPolicy,
    filter_messages as _filter_command_messages,
    filter_records as _filter_command_records,
)

#: 展示 role（沿用历史 UI 词表；不进入模型）
COMMAND_ROLE = "command"
INTERNAL_ROLE = "internal"

#: 安全/告警阈值（UTF-8 字节；单源常量），**不是**裁切策略：
#: 正常 text/tool_result/tool_arguments/compaction.summary 一律完整返回；
#: 超过该阈值的字段仍完整返回当前 unit（DEC-000143 / CONTRACT §6）。
#: event.snapshot / event.history / session.show 共用 `display_record`；
#: 原始 EventLog/session.db 不变，完整内容经 event.detail 读取。
DISPLAY_FIELD_MAX_BYTES = 4 * 1024 * 1024

#: media_ref 的检索口径（DEC-000143 D3；单源常量）。
MEDIA_REF_RETRIEVAL = "event.detail"

#: 单页响应预算（DEC-000143 D4 / CONTRACT「展示问答对预算契约」§2）。
#: 预算单位 = unit 展示记录 JSON 紧凑序列化 UTF-8 字节
#: （`display_unit_size_bytes` 冻结口径）；至少返回 1 个完整 unit，
#: 单 unit 超预算允许整对返回。
DISPLAY_PAGE_MAX_BYTES = 8 * 1024 * 1024

_UnitT = TypeVar("_UnitT")


@dataclass(frozen=True)
class DisplayUnit:
    """一个完整展示单元（不可拆的问答对；T1 生产单源）。"""

    records: tuple[TranscriptRecord, ...]

    @property
    def start_event_id(self) -> str:
        return self.records[0].event_id if self.records else ""

    @property
    def end_event_id(self) -> str:
        return self.records[-1].event_id if self.records else ""

    def to_dicts(self) -> list[dict]:
        """展示 API dict 列表（完整字段；media 使用 media_ref）。"""
        return [display_record(record) for record in self.records]


def _is_user_turn_record(record: TranscriptRecord) -> bool:
    return (record.visible and record.kind == "turn"
            and record.role == ROLE_USER)


def _is_visibility_boundary_record(record: TranscriptRecord) -> bool:
    return (record.visible
            and record.kind in (KIND_RESET, KIND_REVERT, KIND_BRANCH))


def split_display_units(
        records: Iterable[TranscriptRecord]) -> list[DisplayUnit]:
    """可见展示记录 → 完整 unit（时间正序；T1 生产单源）。

    边界规则（CONTRACT「展示问答对预算契约」§1）：
    - user turn 开启新 unit；第一个 user 之前的 notice/control/turn_meta/
      compaction 归第一个 user unit；
    - reset/revert/branch 结束前一个 unit，并作为下一个 unit 的首记录；
    - assistant/tool/control/notice/compaction 全部并入当前 unit，不拆
      tool_call 与 tool_result；
    - 不可见记录不进入任何 unit；全无 user 时全部可见记录组成一个
      完整控制 unit（不丢弃）。
    """
    units: list[DisplayUnit] = []
    current: list[TranscriptRecord] = []
    current_has_user = False

    def _flush() -> None:
        nonlocal current, current_has_user
        if current:
            units.append(DisplayUnit(tuple(current)))
            current = []
            current_has_user = False

    for record in records:
        if not record.visible:
            continue
        if _is_visibility_boundary_record(record):
            _flush()
            current.append(record)
            continue
        if _is_user_turn_record(record):
            if current_has_user:
                _flush()
            current.append(record)
            current_has_user = True
            continue
        current.append(record)
    _flush()
    return units


def _media_ref(event_id: str, part_index: int, part: Mapping) -> dict:
    """media 引用（DEC-000143 D3；不带任何 base64/二进制）。"""
    mime_type = str(part.get("mime_type") or "")
    media_type = mime_type.split("/", 1)[0] if "/" in mime_type else ""
    return {
        "event_id": event_id,
        "part_index": int(part_index),
        "kind": "media",
        "media_type": media_type,
        "mime_type": mime_type,
        "retrieval": MEDIA_REF_RETRIEVAL,
    }


def _replace_media_with_refs(payload: dict, event_id: str) -> None:
    """把内联媒体替换成 media_ref（大 base64/data URL 不进入展示页）。"""
    turn = payload.get("turn")
    if not isinstance(turn, dict):
        return
    parts = turn.get("parts")
    if not isinstance(parts, list):
        return
    for index, part in enumerate(parts):
        if not isinstance(part, dict):
            continue
        encoded = part.get("media_base64")
        url = part.get("media_url")
        has_base64 = isinstance(encoded, str) and bool(encoded)
        has_data_url = isinstance(url, str) and url.startswith("data:")
        if not has_base64 and not has_data_url:
            continue
        if has_base64:
            part.pop("media_base64", None)
        if has_data_url:
            part.pop("media_url", None)
        part["media_ref"] = _media_ref(event_id, index, part)


def display_record(record: TranscriptRecord) -> dict:
    """TranscriptRecord → 展示 API dict（完整字段；media 使用 media_ref）。

    - 正常 text/tool_result/tool_arguments/compaction.summary 一律完整，
      不做语义字段裁切；
    - `media_base64` 与 data URL 不内联，part 上返回 `media_ref`
      （`retrieval="event.detail"`）；http(s) media_url 原样保留；
    - 原始 EventLog/session.db 不变；event.detail 返回完整原始事件。
    """
    data = record.to_dict()
    payload = data.get("payload")
    if isinstance(payload, dict):
        _replace_media_with_refs(payload, record.event_id)
    return data


def display_unit_size_bytes(unit: DisplayUnit) -> int:
    """页预算冻结口径：unit 展示记录 JSON 紧凑序列化 UTF-8 字节数。

    `DISPLAY_PAGE_MAX_BYTES` 的唯一计量函数（CONTRACT §2）：
    `json.dumps([display_record(r) ...], ensure_ascii=False,
    separators=(",", ":"), sort_keys=True).encode("utf-8")`。
    含 event_id/ts/kind/role/payload/visible 封套与 media_ref；
    不按字符数、不按事件数。
    """
    raw = json.dumps(
        [display_record(record) for record in unit.records],
        ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return len(raw.encode("utf-8"))


def select_units_by_budget(
        units: Sequence[_UnitT], *, size_of: Callable[[_UnitT], int],
        budget: int) -> tuple[list[_UnitT], _UnitT | None]:
    """完整 unit 预算选择单源（T2；tail/before/after 共用）。

    按传入顺序选择（tail/before 传新→旧，after 传旧→新）：
    - 至少选 1 个完整 unit（即使单个 unit 超预算，整对返回）；
    - 预算内尽可能多选；恰好等于预算允许；
    - 已选 >=1 后候选超预算 => 候选整对退出，返回 `rejected`，
      不裁切、不跳过；调用方据此设置 has_more 与 cursor：
      before 页 `before_cursor` = 本页最旧选中 unit 的 start_seq，
      after 页 `after_cursor` = 本页最新选中 unit 的 end_seq；
      下一次 `before(before_cursor)` 会进入候选 unit（候选更旧），
      下一次 `after(after_cursor)` 会进入候选 unit（候选更新）；
      after 页 `has_more` 仍表示仍有更旧历史，不是有更新候选。
    """
    if isinstance(budget, bool) or not isinstance(budget, int) or budget < 1:
        raise ValueError(f"page budget 必须是正整数：{budget!r}")
    selected: list[_UnitT] = []
    total = 0
    for unit in units:
        size = int(size_of(unit))
        if selected and total + size > budget:
            return selected, unit
        selected.append(unit)
        total += size
    return selected, None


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


def _compaction_recovery_text(operation: CompactionOperation) -> str:
    """自动压缩重放恢复文案（T6；孤立 start => 中断，不伪造成功）。"""
    index = getattr(operation, "index", None)
    label = (f"#{int(index)}"
             if isinstance(index, int) and not isinstance(index, bool) else "")
    if str(getattr(operation, "status", "") or "") == "interrupted":
        return (f"自动压缩已中断（{label}；结果未知，按未完成处理）"
                if label else "自动压缩已中断（结果未知，按未完成处理）")
    return (f"自动压缩状态未知（{label}；结果未知，按未完成处理）"
            if label else "自动压缩状态未知（结果未知，按未完成处理）")


def compaction_operation_text(operation: CompactionOperation) -> str:
    """一条 operation 的用户展示文案（展示/恢复单源；不改 durable 文案）。

    - 孤立 start / 缺生命周期字段 => 恢复文案（interrupted/unknown）；
    - 有真实 end（含失败/取消/中断）= durable end 文案透传；
    - durable 文案为空且状态未知 => 显式 unknown，不显示空白/成功。
    """
    status = str(getattr(operation, "status", "") or "")
    text = str(getattr(operation, "text", "") or "")
    if (status in ("interrupted", "unknown")
            and not getattr(operation, "end_event_id", "")):
        return _compaction_recovery_text(operation)
    if not text and status == "unknown":
        return _compaction_recovery_text(operation)
    return text


def _operation_index(
        operations: Iterable[CompactionOperation] | None,
) -> tuple[dict[str, CompactionOperation], set[str]]:
    """event_id → operation（去重索引）；重复生命周期事件单独收集。"""
    by_event: dict[str, CompactionOperation] = {}
    duplicated: set[str] = set()
    for operation in operations or ():
        for event_id in operation.event_ids:
            by_event[event_id] = operation
        duplicated.update(operation.duplicate_event_ids)
    return by_event, duplicated


def _control_messages(
        rec: TranscriptRecord, *,
        operation: CompactionOperation | None = None,
        duplicated: bool = False) -> list[dict]:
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
        if kind == "compaction" and duplicated:
            # 重复 start/end：durable 不重写；展示层去重（CONTRACT §4）。
            return []
        content = str(p.get("text") or "")
        if kind == "compaction" and operation is not None:
            phase = str(p.get("phase") or "")
            # 只有**孤立 start**（无 end）替换为恢复文案；成对 start 保留
            # 原始“开始”文案，结果由 end 记录承担。空文案 + unknown 显式化。
            if (phase == "start" and operation.orphan
                    and operation.status in ("interrupted", "unknown")):
                content = _compaction_recovery_text(operation)
            elif not content and operation.status == "unknown":
                content = _compaction_recovery_text(operation)
        msg = {"role": INTERNAL_ROLE, "kind": kind,
               "content": content,
               "event_id": rec.event_id, "id": rec.event_id, "ts": rec.ts}
        for key, value in p.items():
            if key not in ("kind", "text"):
                msg[key] = value
        if kind == "compaction" and operation is not None:
            # 生命周期重放状态（孤立 start => interrupted；缺字段 => unknown）。
            msg["status"] = operation.status
            if (str(p.get("phase") or "") == "end"
                    and operation.context_changed is not None):
                msg["context_changed"] = operation.context_changed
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
                tool_timings: Mapping[str, int] | None = None,
                operations: Iterable[CompactionOperation] | None = None,
                ) -> list[dict]:
    """中性 records → legacy UI messages（仅 visible；不写盘）。

    `operations`（可选）= `orch.transcript.project_compaction_operations`
    的只读投影：按 operation_id 重放 start/end、去重重复事件，并把孤立
    start 显示为 interrupted/unknown（不伪造成功）。CLI resume/replay 与
    非 CLI 展示共用本映射（T6 单源）。
    """
    out: list[dict] = []
    by_event: dict[str, CompactionOperation] = {}
    duplicated: set[str] = set()
    if operations is not None:
        by_event, duplicated = _operation_index(operations)
    for rec in records:
        if not rec.visible:
            continue
        if rec.role == ROLE_CONTROL or rec.kind == "notice":
            out.extend(_control_messages(
                rec, operation=by_event.get(rec.event_id),
                duplicated=rec.event_id in duplicated))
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

    - 只调用 `page_before/page_after/iter_events_by_kinds/seqs_by_ids`
      （不调用 `iter_events`/`load_events` 全量扫描）；
    - 页基线（reset/revert/overlay 元数据）只按控制事件增量扩展，记录从不
      常驻；目标解析批量查询 event_id → seq，不逐目标 `get_event`；
    - 页缓存有界（默认 3 页，上限 16；构造参数非法即 fail-visible）；
      缓存只是派生投影，不写盘、不是第二内容源。
    """

    def __init__(self, journal: Any, *,
                 page_events: int = DEFAULT_PAGE_LIMIT,
                 max_cached_pages: int = DEFAULT_EVENT_PAGE_CACHE_PAGES,
                 page_max_bytes: int = DISPLAY_PAGE_MAX_BYTES) -> None:
        self._journal = journal
        self._page_events = validate_page_limit(page_events)
        if (isinstance(max_cached_pages, bool)
                or not isinstance(max_cached_pages, int)
                or not 1 <= max_cached_pages <= MAX_EVENT_PAGE_CACHE_PAGES):
            raise ValueError(
                "max_cached_pages 必须在 "
                f"1..{MAX_EVENT_PAGE_CACHE_PAGES}，实际 {max_cached_pages!r}")
        if (isinstance(page_max_bytes, bool)
                or not isinstance(page_max_bytes, int)
                or page_max_bytes < 1):
            raise ValueError(
                f"page_max_bytes 必须是正整数，实际 {page_max_bytes!r}")
        self._max_cached_pages = max_cached_pages
        self._page_max_bytes = page_max_bytes
        self._base: DisplayPageBase | None = None
        #: event_id → seq 坐标（只存元数据；页基线目标解析用，不重扫日志）。
        self._seq_by_id: dict[str, int] = {}
        self._cache: OrderedDict[tuple, DisplayPage] = OrderedDict()
        #: 会话级压缩生命周期只读投影缓存（按 journal 最新 seq 失效）。
        self._operations: list[CompactionOperation] | None = None
        self._operations_seq: int | None = None

    # -- 基线 -----------------------------------------------------------

    def _latest_seq(self) -> int:
        latest = self._journal.latest_seq()
        return int(latest) if latest is not None else 0

    def compaction_operations(self) -> list[CompactionOperation]:
        """会话级自动压缩生命周期只读投影（T6；sys_internal 单源）。

        只读 journal 的 `sys_internal`（kind=compaction）：跨页配对
        start/end、去重重复事件、孤立 start => interrupted、缺字段 =>
        unknown；不写盘、不迁移、不推断成功。缓存按最新 seq 失效。
        """
        latest = self._latest_seq()
        if self._operations is not None and self._operations_seq == latest:
            return list(self._operations)
        iterator = getattr(self._journal, "iter_events_by_kinds", None)
        operations = (project_compaction_operations(
            iterator(("sys_internal",), upto_seq=latest))
            if callable(iterator) else [])
        self._operations = operations
        self._operations_seq = latest
        return list(operations)

    def _resolve_target_seqs(
            self, event_ids: Iterable[str]) -> dict[str, int]:
        """批量解析目标 event_id → seq（只读索引查询；缺失不猜）。"""
        wanted = [str(eid) for eid in event_ids if str(eid or "")]
        if not wanted:
            return {}
        resolved = self._journal.seqs_by_ids(wanted)
        if not isinstance(resolved, Mapping):
            raise TypeError("journal.seqs_by_ids 必须返回 Mapping")
        out: dict[str, int] = {}
        for eid, seq in resolved.items():
            if isinstance(seq, int) and not isinstance(seq, bool):
                out[str(eid)] = int(seq)
        self._seq_by_id.update(out)
        return out

    def _extend_base(self, base: DisplayPageBase, *, after_seq: int,
                     latest: int) -> DisplayPageBase:
        """把 (after_seq, latest] 的控制事件并入页基线（尾部非控制事件只推 last_seq）。"""
        controls = list(self._journal.iter_events_by_kinds(
            PAGE_BASE_KINDS, after_seq=after_seq, upto_seq=latest))
        return DisplayProjector.extend_page_base(
            base, controls,
            resolve_seqs=self._resolve_target_seqs,
            seq_by_id=self._seq_by_id,
            through_seq=latest)

    def _has_records_before(self, cursor: int) -> bool:
        """cursor 之前是否还有可见展示记录（跳过纯状态/不可见页）。

        用最终页基线投影每页（与 `_select_before` 同一可见性语义），
        避免 `before_cursor` 指向一个投影为空的页；不缓存记录。
        """
        base = self._base
        assert base is not None
        pos = int(cursor)
        while pos > 0:
            page = self._journal.page_before(pos, self._page_events)
            events = list(page.events)
            if not events:
                return False
            records = DisplayProjector.project_page(
                events, base, start_seq=int(events[0]["seq"]))
            if any(record.visible for record in records):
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
                base = self._extend_base(base, after_seq=0, latest=latest)
            self._base = base
            return base
        if latest < self._base.last_seq:
            raise ValueError(
                "事件日志 seq 回退（会话被截断/替换）——拒绝展示缓存")
        if latest > self._base.last_seq:
            self._base = self._extend_base(
                self._base, after_seq=self._base.last_seq, latest=latest)
        return self._base

    # -- 页读取 ---------------------------------------------------------

    def _remember(self, key: tuple, page: DisplayPage) -> DisplayPage:
        self._cache[key] = page
        self._cache.move_to_end(key)
        while len(self._cache) > self._max_cached_pages:
            self._cache.popitem(last=False)
        return page

    @staticmethod
    def _index_event_seqs(events: Iterable[Mapping],
                          into: dict[str, int]) -> None:
        """把事件批次的 event_id → seq 并入本次读取的局部坐标表。"""
        for ev in events:
            if not isinstance(ev, Mapping):
                continue
            event_id = str(ev.get("event_id") or "")
            seq = ev.get("seq")
            if (event_id and isinstance(seq, int)
                    and not isinstance(seq, bool)):
                into[event_id] = int(seq)

    @staticmethod
    def _unit_seq(event_id: str, seq_by_id: Mapping[str, int]) -> int:
        seq = seq_by_id.get(str(event_id))
        if seq is None:
            raise ValueError(
                f"展示 unit 边界事件缺少 seq（跨页坐标不一致）：{event_id!r}")
        return int(seq)

    @staticmethod
    def _unit_size(unit: DisplayUnit,
                   cache: dict[tuple[str, str], int]) -> int:
        key = (unit.start_event_id, unit.end_event_id)
        size = cache.get(key)
        if size is None:
            size = display_unit_size_bytes(unit)
            cache[key] = size
        return size

    def _page_from_units(
            self, units: Sequence[DisplayUnit], events: Sequence[Mapping], *,
            start_seq: int, end_seq: int, has_more: bool,
            before_cursor: int | None,
            after_cursor: int | None) -> DisplayPage:
        """完整 unit 选择结果 → DisplayPage（cursor 只落 unit 边界）。"""
        base = self._base
        assert base is not None
        return DisplayPage(
            records=[record for unit in units for record in unit.records],
            start_seq=int(start_seq),
            end_seq=int(end_seq),
            has_more=bool(has_more),
            before_cursor=before_cursor,
            after_cursor=after_cursor,
            view_epoch=base.view_epoch,
            tool_timings=[t.to_dict()
                          for t in project_tool_timings(list(events))],
            compaction_operations=self.compaction_operations(),
        )

    def _select_before(
            self, cursor: int, limit: int
    ) -> tuple[list[DisplayUnit], list[dict], int, int, bool] | None:
        """从 cursor 向旧按完整 unit + 页预算选择一页。

        只经 `page_before` 逐事件页读取（不重扫全量）；unit 可跨多个事件页。
        已选 >=1 后候选超预算即停止（候选整对退出，不裁切/不跳过）。
        返回：(units 时间正序, tool timing 事件段, start_seq, end_seq,
        has_older)；start_seq = 本页最旧选中 unit 的 start_seq
        （before_cursor），下一次 `before(before_cursor)` 会进入候选 unit
        （候选更旧）。
        """
        base = self._base
        assert base is not None
        candidates: list[DisplayUnit] = []          # 新 → 旧
        sizes: dict[tuple[str, str], int] = {}
        prefix: list[TranscriptRecord] = []         # 尚未确认起点的最旧记录
        batches: list[list[dict]] = []              # 新批次在前
        seq_by_id: dict[str, int] = {}
        total = 0
        has_before = True
        scan_cursor = int(cursor)
        while True:
            # 先弹出起点已确认的完整 unit（新 → 旧）。确认条件：
            # - 前缀里还有更旧 unit（split 已把紧邻的 control/notice 归给
            #   前一个 unit）；或
            # - 已到日志开头（leading control 归第一个 unit）；或
            # - 该 unit 以 reset/revert/branch 可见性边界开头。
            # 只有“最旧且以 user 开头”的 unit 需要继续向旧读，避免把
            # leading control 误拆成独立 unit。
            units = split_display_units(prefix)
            while units:
                newest = units[-1]
                if not (len(units) >= 2 or not has_before
                        or _is_visibility_boundary_record(
                            newest.records[0])):
                    break
                units.pop()
                candidates.append(newest)
                total += self._unit_size(newest, sizes)
                if total > self._page_max_bytes:
                    break
            prefix = [record for unit in units for record in unit.records]
            if total > self._page_max_bytes or not has_before:
                break
            page = self._journal.page_before(scan_cursor, limit)
            evs = list(page.events)
            if not evs:
                # 已到日志开头：回到顶部用 has_before=False 再确认/弹出
                # 唯一剩余 unit（不能直接丢掉 leading unit）。
                has_before = False
                continue
            older_exists = bool(page.has_before)
            self._index_event_seqs(evs, seq_by_id)
            records = [record for record in DisplayProjector.project_page(
                evs, base, start_seq=int(evs[0]["seq"]))
                if record.visible]
            prefix = records + prefix
            batches.append(evs)
            has_before = older_exists
            scan_cursor = int(evs[0]["seq"])
        if not candidates:
            return None
        selected, rejected = select_units_by_budget(
            candidates,
            size_of=lambda unit: self._unit_size(unit, sizes),
            budget=self._page_max_bytes)
        if not selected:
            return None
        units_asc = list(reversed(selected))
        start_seq = self._unit_seq(units_asc[0].start_event_id, seq_by_id)
        end_seq = self._unit_seq(units_asc[-1].end_event_id, seq_by_id)
        events = [ev for batch in reversed(batches) for ev in batch]
        events = [ev for ev in events if int(ev["seq"]) >= start_seq]
        has_older = (rejected is not None or bool(prefix) or has_before)
        return units_asc, events, start_seq, end_seq, has_older

    def _select_after(
            self, cursor: int, limit: int
    ) -> tuple[list[DisplayUnit], list[dict], int, int, bool] | None:
        """从 cursor 向新按完整 unit + 页预算选择一页。

        cursor 是完整 unit 边界；只经 `page_after` 逐事件页读取（不重扫
        全量）；已选 >=1 后候选超预算即停止，候选留给下一次 after。
        返回：(units 时间正序, tool timing 事件段, start_seq, end_seq,
        has_newer)；end_seq = 本页最新选中 unit 的 end_seq（after_cursor），
        下一次 `after(after_cursor)` 会进入候选 unit（候选更新）。
        """
        base = self._base
        assert base is not None
        candidates: list[DisplayUnit] = []          # 旧 → 新
        sizes: dict[tuple[str, str], int] = {}
        suffix: list[TranscriptRecord] = []         # 最新 unit 的未完成后缀
        batches: list[list[dict]] = []              # 旧批次在前
        seq_by_id: dict[str, int] = {}
        total = 0
        has_after = True
        trailing: DisplayUnit | None = None
        scan_cursor = int(cursor)
        while True:
            page = self._journal.page_after(scan_cursor, limit)
            evs = list(page.events)
            if not evs:
                # 日志末尾：把上一批保留的唯一后缀 unit 视为已完整，
                # 不能因“可能还有后续事件”而丢失它。
                if trailing is not None:
                    candidates.append(trailing)
                    total += self._unit_size(trailing, sizes)
                    trailing = None
                    suffix = []
                has_after = False
                break
            newer_exists = bool(page.has_after)
            self._index_event_seqs(evs, seq_by_id)
            records = [record for record in DisplayProjector.project_page(
                evs, base, start_seq=int(evs[0]["seq"]))
                if record.visible]
            records = suffix + records
            units = split_display_units(records)
            complete = len(units)
            if newer_exists and units:
                complete -= 1
            for index in range(complete):
                unit = units[index]
                candidates.append(unit)
                total += self._unit_size(unit, sizes)
            if complete < len(units):
                trailing = units[-1]
                suffix = list(trailing.records)
            else:
                trailing = None
                suffix = []
            batches.append(evs)
            has_after = newer_exists
            scan_cursor = int(evs[-1]["seq"])
            if total > self._page_max_bytes or not has_after:
                break
        if not candidates:
            return None
        selected, rejected = select_units_by_budget(
            candidates,
            size_of=lambda unit: self._unit_size(unit, sizes),
            budget=self._page_max_bytes)
        if not selected:
            return None
        units_asc = list(selected)
        start_seq = self._unit_seq(units_asc[0].start_event_id, seq_by_id)
        end_seq = self._unit_seq(units_asc[-1].end_event_id, seq_by_id)
        events = [ev for batch in batches for ev in batch]
        events = [ev for ev in events if int(ev["seq"]) >= start_seq]
        boundary = None
        if rejected is not None:
            boundary = self._unit_seq(rejected.start_event_id, seq_by_id)
        elif trailing is not None:
            boundary = self._unit_seq(trailing.start_event_id, seq_by_id)
        if boundary is not None:
            events = [ev for ev in events if int(ev["seq"]) < boundary]
        has_newer = rejected is not None or has_after
        return units_asc, events, start_seq, end_seq, has_newer

    @property
    def base(self) -> DisplayPageBase:
        """当前页基线（只含元数据；随 journal 增长增量扩展）。"""
        return self._refresh_base()

    @property
    def latest_seq(self) -> int:
        """journal 最新事件 seq（与 `Snapshot.latest_seq` 同坐标）。"""
        return int(self._refresh_base().last_seq)

    def tail(self, limit: int | None = None) -> DisplayPage:
        """初始尾页（完整 unit + 页预算；不加载全量事件）。

        `before_cursor` = 本页最旧选中 unit 的 start_seq；下一次
        `before(before_cursor)` 会进入候选 unit（候选更旧）。
        `has_more` 表示仍有更旧完整 unit。
        """
        base = self._refresh_base()
        size = self._page_events if limit is None else validate_page_limit(limit)
        key = ("tail", size, base.last_seq)
        cached = self._cache.get(key)
        if cached is not None:
            self._cache.move_to_end(key)
            return cached
        selection = self._select_before(_MAX_SEQ, size)
        if selection is None:
            page = DisplayPage([], 0, 0, False, None, None, base.view_epoch)
        else:
            units, events, start_seq, end_seq, has_older = selection
            before_cursor = start_seq if has_older else None
            if (before_cursor is not None
                    and not self._has_records_before(before_cursor)):
                has_older = False
                before_cursor = None
            page = self._page_from_units(
                units, events, start_seq=start_seq, end_seq=end_seq,
                has_more=has_older, before_cursor=before_cursor,
                after_cursor=None)
        return self._remember(key, page)

    def before(self, cursor: int, limit: int | None = None) -> DisplayPage | None:
        """读 cursor（不含）之前的一页；无更旧完整 unit → None。

        返回页 `before_cursor` = 本页最旧选中 unit 的 start_seq；下一次
        `before(before_cursor)` 会进入候选 unit（候选更旧）。
        `has_more` 仍表示仍有更旧完整 unit。
        """
        if not isinstance(cursor, int) or cursor < 0:
            raise ValueError(f"非法 history cursor={cursor!r}")
        base = self._refresh_base()
        size = self._page_events if limit is None else validate_page_limit(limit)
        key = ("before", cursor, size, base.last_seq)
        cached = self._cache.get(key)
        if cached is not None:
            self._cache.move_to_end(key)
            return cached
        selection = self._select_before(cursor, size)
        if selection is None:
            return None
        units, events, start_seq, end_seq, has_older = selection
        before_cursor = start_seq if has_older else None
        if (before_cursor is not None
                and not self._has_records_before(before_cursor)):
            has_older = False
            before_cursor = None
        page = self._page_from_units(
            units, events, start_seq=start_seq, end_seq=end_seq,
            has_more=has_older, before_cursor=before_cursor,
            after_cursor=end_seq)
        return self._remember(key, page)

    def after(self, cursor: int, limit: int | None = None) -> DisplayPage | None:
        """读 cursor（不含）之后的一页；无更新完整 unit → None。

        返回页 `after_cursor` = 本页最新选中 unit 的 end_seq；下一次
        `after(after_cursor)` 会进入候选 unit（候选更新）。after 页
        `has_more` 仍表示仍有更旧历史，不是有更新候选。
        """
        if not isinstance(cursor, int) or cursor < 0:
            raise ValueError(f"非法 history cursor={cursor!r}")
        base = self._refresh_base()
        size = self._page_events if limit is None else validate_page_limit(limit)
        key = ("after", cursor, size, base.last_seq)
        cached = self._cache.get(key)
        if cached is not None:
            self._cache.move_to_end(key)
            return cached
        selection = self._select_after(cursor, size)
        if selection is None:
            return None
        units, events, start_seq, end_seq, has_newer = selection
        page = self._page_from_units(
            units, events, start_seq=start_seq, end_seq=end_seq,
            has_more=cursor > 0,
            before_cursor=start_seq if cursor > 0 else None,
            after_cursor=end_seq if has_newer else None)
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
    """一页展示记录 → legacy UI messages（只读派生）。

    传入页附带的压缩生命周期投影（`page.compaction_operations`）：
    孤立 start/重复 start/end 与全量 `to_messages(..., operations=...)`
    完全同语义（T6 CLI/非 CLI 单源）。
    """
    timings = {
        str(row.get("call_id") or ""): int(row.get("duration_ms"))
        for row in page.tool_timings
        if isinstance(row, Mapping)
        and str(row.get("call_id") or "")
        and isinstance(row.get("duration_ms"), int)
    }
    return to_messages(page.records, tool_timings=timings,
                       operations=page.compaction_operations)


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
        tool_timings: Mapping[str, int] | None = None,
        operations: Iterable[CompactionOperation] | None = None,
) -> list[dict]:
    return to_messages(records, tool_timings=tool_timings,
                       operations=operations)


__all__ = [
    "to_messages", "turns_only", "visible_turns_count",
    "visible_message_count", "refresh_messages_log",
    "messages_from_transcript", "messages_from_page", "TranscriptWindow",
    "filter_display_records", "filter_display_messages",
    "display_record", "DisplayUnit", "split_display_units",
    "display_unit_size_bytes", "select_units_by_budget",
    "DISPLAY_FIELD_MAX_BYTES", "DISPLAY_PAGE_MAX_BYTES",
    "MEDIA_REF_RETRIEVAL", "compaction_operation_text",
    "DEFAULT_EVENT_PAGE_CACHE_PAGES", "MAX_EVENT_PAGE_CACHE_PAGES",
]
