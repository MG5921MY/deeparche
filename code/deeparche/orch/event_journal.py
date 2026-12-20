"""EventJournal——会话事件日志的唯一磁盘写者（阶段 A，2026-10-22）。

- 目录形态：`sessions/<sid>/events.jsonl`（未来 sidecar 同目录）；
- 单写者线程 + 有界队列（满则背压，不丢事件）；
- 关键事件（epoch / turn=user|assistant|tool / revert / reset / recovery /
  command / turn_meta）写入 + fsync 后 ack；
- notice/prune/compaction/reclaim 等非关键事件写 OS 缓冲，回合末 flush；
- 写失败置 error，等待者全部抛错（禁止静默）；
- 恢复：**仅当前段最后一行**可作 torn tail 丢弃；中间行/归档段坏行
  ⇒ `EventLogCorrupt` fail-visible（不投影、不静默跳过）。
"""

from __future__ import annotations

import bisect
from collections import deque
import json
import os
import queue
import threading
import time
import warnings
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, Protocol, runtime_checkable

from deeparche.core.atomic import replace_with_retry
from deeparche.core.event_window import (
    DEFAULT_PAGE_LIMIT,
    EventIndexCorrupt,
    EventNotFoundError,
    EventPage,
    validate_page_limit,
)

#: 关键事件：写入 + fsync 后 append 才返回。
#: 实际 turn 事件 kind 只有 ``"turn"``（user/assistant/tool 由 payload.role 区分）；
#: ``user``/``assistant``/``tool_result`` 从未作为 kind 写入，已删除历史别名。
CRITICAL_KINDS = frozenset({
    "epoch", "turn", "sys_revert", "sys_branch", "sys_reset",
    "sys_recovery", "sys_command", "sys_turn_meta", "sys_context_window",
})


class EventJournalError(RuntimeError):
    """事件日志写失败（磁盘满/权限/编码）——必须可见、禁止静默。"""


class EventLogCorrupt(ValueError):
    """事件日志中间/归档段损坏（非 torn tail）——禁止投影/自动修复。"""

    def __init__(self, path: Path, line_no: int, detail: str,
                 events: list[dict] | None = None) -> None:
        self.path = path
        self.line_no = int(line_no)
        self.detail = detail
        self.events = list(events or [])
        super().__init__(
            f"事件日志损坏：{path.name}:{line_no}（{detail}）")


def _safe_sid(session_id: str) -> str:
    return (session_id.replace("/", "_").replace("\\", "_")
            .replace("..", "_"))


def events_path(sessions_dir: Path | str, session_id: str) -> Path:
    return Path(sessions_dir) / _safe_sid(session_id) / "events.jsonl"


INTERRUPTED_TOOL_NOTE = "工具调用在进程中断时未返回（interrupted）"

#: 尾部规范化/坏行判定的向后扫描块（只看当前段末尾，不读全量）。
TAIL_SCAN_CHUNK = 64 * 1024


def _event_shape_ok(rec: Any) -> bool:
    """事件最小字段判据（与 `_iter_segment` 的 torn 判据同源）。"""
    return (isinstance(rec, dict)
            and bool(rec.get("event_id"))
            and isinstance(rec.get("seq"), int)
            and bool(rec.get("kind")))


def _is_user_turn_target_record(rec: Mapping[str, Any]) -> bool:
    """user turn target 索引键判据（与 SQLite 派生部分索引同口径）。"""
    if str(rec.get("kind") or "") not in ("turn", "sys_recovery"):
        return False
    payload = rec.get("payload")
    if not isinstance(payload, Mapping):
        return False
    turn = payload.get("turn")
    if not isinstance(turn, Mapping):
        return False
    return str(turn.get("role") or "") == "user"


def _normalize_payload_filter(
        payload_field: Any, payload_values: Any
) -> tuple[str | None, tuple[Any, ...]]:
    """校验可选的 payload 字段/取值过滤（count_events_by_kinds 复用）。"""
    if payload_field is None:
        if payload_values is not None:
            raise ValueError("payload_values 需要同时提供 payload_field")
        return None, ()
    if not isinstance(payload_field, str) or not payload_field:
        raise ValueError(f"非法 payload_field={payload_field!r}")
    parts = payload_field.split(".")
    if any(not part.isidentifier() for part in parts):
        raise ValueError(f"非法 payload_field={payload_field!r}")
    if payload_values is None:
        raise ValueError("payload_field 需要同时提供 payload_values")
    if isinstance(payload_values, (str, bytes, Mapping)):
        raise ValueError(f"非法 payload_values={payload_values!r}")
    values: list[Any] = []
    for value in payload_values:
        if isinstance(value, (Mapping, list, tuple, set)):
            raise ValueError(f"非法 payload_values 项={value!r}")
        if value not in values:
            values.append(value)
    return payload_field, tuple(values)


def _payload_filter_matches(
        rec: Mapping[str, Any], field: str, values: tuple[Any, ...]) -> bool:
    payload = rec.get("payload")
    if not isinstance(payload, Mapping):
        return False
    cur: Any = payload
    for part in field.split("."):
        if not isinstance(cur, Mapping) or part not in cur:
            return False
        cur = cur[part]
    return cur in values


def _rfind_newline(fh, before: int) -> int:
    """在 [0, before) 内从后向前找换行；返回绝对偏移，找不到 -1。"""
    pos = int(before)
    while pos > 0:
        start = max(0, pos - TAIL_SCAN_CHUNK)
        fh.seek(start)
        chunk = fh.read(pos - start)
        idx = chunk.rfind(b"\n")
        if idx >= 0:
            return start + idx
        pos = start
    return -1


def _read_span(fh, start: int, end: int) -> bytes:
    fh.seek(start)
    return fh.read(max(0, end - start))


def _last_nonempty_line(fh, size: int
                        ) -> tuple[int, int, str, bool] | None:
    """当前段最后一条非空行：(start, end, text, missing_newline)。

    `end` 是行内容结束偏移（不含换行）；`missing_newline=True` 表示文件
    末尾没有换行（该行可能是半行）。全空文件 ⇒ None。
    """
    if size <= 0:
        return None
    fh.seek(size - 1)
    if fh.read(1) != b"\n":
        start = _rfind_newline(fh, size) + 1
        text = _read_span(fh, start, size).decode(
            "utf-8", errors="replace").strip()
        if not text:
            return None
        return start, size, text, True
    end = size - 1                      # 末尾换行的偏移（行内容到此为止）
    while True:
        start = _rfind_newline(fh, end) + 1
        text = _read_span(fh, start, end).decode(
            "utf-8", errors="replace").strip()
        if text:
            return start, end, text, False
        if start == 0:
            return None
        end = start - 1                 # 跳过前一个换行，继续找上一行


def _prev_nonempty_line(fh, before_start: int
                        ) -> tuple[int, int, str, bool] | None:
    """`before_start` 之前最近的非空行（用于确认 torn tail 是单一坏行）。"""
    if before_start <= 0:
        return None
    end = before_start - 1              # 上一行结尾的换行偏移
    while end >= 0:
        start = _rfind_newline(fh, end) + 1
        text = _read_span(fh, start, end).decode(
            "utf-8", errors="replace").strip()
        if text:
            return start, end, text, False
        if start == 0:
            return None
        end = start - 1
    return None


def _line_is_event(text: str) -> bool:
    try:
        rec = json.loads(text)
    except json.JSONDecodeError:
        return False
    return _event_shape_ok(rec)


def repair_dangling(events: Iterable[dict], path: Path) -> list[dict]:
    """单遍扫描事件流，追加崩溃恢复事件；返回**新增**事件列表。

    兼容入口：按 `<sessions_dir>/<sid>/events.jsonl` 定位并委托
    `EventJournal.repair_dangling`（规范化 tail + 同一 journal 原子追加）。
    """
    p = Path(path)
    journal = EventJournal(p.parent.parent, p.parent.name)
    try:
        return journal.repair_dangling(events)
    finally:
        try:
            journal.close()
        except Exception:                                   # noqa: BLE001
            pass


def _segment_paths(sessions_dir: Path | str, session_id: str) -> list[Path]:
    """轮转段顺序（最旧 → 最新）：.N … .1, events.jsonl。"""
    current = events_path(sessions_dir, session_id)
    parent = current.parent
    if not parent.is_dir():
        return []
    archives = []
    for p in parent.glob("events.jsonl.*"):
        suffix = p.name[len("events.jsonl."):]
        if suffix.isdigit():
            archives.append((int(suffix), p))
    archives.sort(key=lambda x: -x[0])
    paths = [p for _, p in archives]
    if current.is_file():
        paths.append(current)
    return paths


#: 稀疏索引只保存 seq/event_id/segment/offset；不保存 payload。
INDEX_NAME = "events.jsonl.index"
INDEX_VERSION = 2
INDEX_STRIDE = 64
#: 内存 index state 的批量落盘间隔（每 N 个事件整份原子替换一次）。
#: 不再每个 event 读+重写整份 index；页读取在 index 落后时用最后
#: anchor + tail scan 补齐，正确性不依赖该间隔。
INDEX_FLUSH_EVENTS = 256


def _index_path(sessions_dir: Path | str, session_id: str) -> Path:
    return events_path(sessions_dir, session_id).with_name(INDEX_NAME)


def _segment_signature(paths: list[Path]) -> list[dict[str, Any]]:
    return [{"name": p.name, "size": p.stat().st_size} for p in paths]


def _iter_segment(path: Path, *, current: bool,
                  torn: list[int] | None = None,
                  prefix: list[dict] | None = None,
                  start_offset: int = 0
                  ) -> Iterator[tuple[int, dict]]:
    """流式读一个段；返回 (byte_offset, event)。

    - 当前段最后一非空行坏 ⇒ 计 torn 并丢弃（与 load_events 一致）；
    - 归档段/当前段中间坏行 ⇒ EventLogCorrupt。
    """
    line_no = 0
    try:
        fh = open(path, "rb")
    except OSError:
        return
    with fh:
        if start_offset:
            fh.seek(start_offset)
        offset = start_offset
        while True:
            raw = fh.readline()
            if not raw:
                return
            start = offset
            offset += len(raw)
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            line_no += 1
            try:
                rec = json.loads(line)
            except json.JSONDecodeError as exc:
                if current and not fh.read().strip():
                    if torn is not None:
                        torn[0] += 1
                    return
                raise EventLogCorrupt(path, line_no, "JSON 解析失败",
                                      events=prefix) from exc
            if not (isinstance(rec, dict) and rec.get("event_id")
                    and isinstance(rec.get("seq"), int) and rec.get("kind")):
                if current and not fh.read().strip():
                    if torn is not None:
                        torn[0] += 1
                    return
                raise EventLogCorrupt(path, line_no, "事件字段不完整",
                                      events=prefix)
            if prefix is not None:
                prefix.append(rec)
            yield start, rec


def _iter_all(sessions_dir: Path | str, session_id: str,
              torn: list[int] | None = None,
              prefix: list[dict] | None = None
              ) -> Iterator[tuple[Path, int, dict]]:
    paths = _segment_paths(sessions_dir, session_id)
    if not paths:
        return
    current = events_path(sessions_dir, session_id)
    for path in paths:
        for offset, rec in _iter_segment(
                path, current=(path == current), torn=torn, prefix=prefix):
            yield path, offset, rec


def _iter_from_anchor(sessions_dir: Path | str, session_id: str,
                      entry: dict[str, Any]
                      ) -> Iterator[tuple[Path, int, dict]]:
    """从 index anchor 的 segment/offset 起读取后续段（不从头扫）。"""
    paths = _segment_paths(sessions_dir, session_id)
    names = [p.name for p in paths]
    try:
        start = names.index(str(entry["segment"]))
    except (ValueError, KeyError) as exc:
        raise EventIndexCorrupt(
            f"索引 anchor 指向不存在的段: {entry.get('segment')!r}") from exc
    current = events_path(sessions_dir, session_id)
    for i in range(start, len(paths)):
        path = paths[i]
        off = int(entry["offset"]) if i == start else 0
        for offset, rec in _iter_segment(
                path, current=(path == current), start_offset=off):
            yield path, offset, rec


def _read_at(path: Path, offset: int) -> dict | None:
    try:
        with open(path, "rb") as fh:
            fh.seek(offset)
            raw = fh.readline()
        rec = json.loads(raw.decode("utf-8", errors="replace"))
        if isinstance(rec, dict):
            return rec
    except (OSError, json.JSONDecodeError):
        return None
    return None


def _page(events: list[dict], *, has_before: bool,
          has_after: bool) -> EventPage:
    if not events:
        return EventPage((), 0, 0, has_before, has_after)
    return EventPage(tuple(events), int(events[0]["seq"]),
                     int(events[-1]["seq"]), has_before, has_after)


def _build_index(sessions_dir: Path | str, session_id: str,
                 paths: list[Path]) -> dict:
    entries: list[dict[str, Any]] = []
    count = 0
    last_seq = 0
    for path, offset, rec in _iter_all(sessions_dir, session_id):
        if count % INDEX_STRIDE == 0:
            entries.append({"seq": int(rec["seq"]),
                            "event_id": str(rec["event_id"]),
                            "segment": path.name, "offset": int(offset)})
        count += 1
        last_seq = int(rec["seq"])
    return {"version": INDEX_VERSION, "stride": INDEX_STRIDE,
            "count": count, "last_seq": last_seq,
            "segments": _segment_signature(paths), "entries": entries}


def _read_index_raw(sessions_dir: Path | str, session_id: str) -> dict | None:
    ipath = _index_path(sessions_dir, session_id)
    if not ipath.is_file():
        return None
    try:
        data = json.loads(ipath.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise EventIndexCorrupt(f"事件索引损坏: {ipath}") from exc
    if not isinstance(data, dict):
        raise EventIndexCorrupt(f"事件索引格式非法: {ipath}")
    if data.get("version") != INDEX_VERSION:
        raise EventIndexCorrupt(f"事件索引版本不兼容（需 rebuild）: {ipath}")
    if data.get("stride") != INDEX_STRIDE:
        raise EventIndexCorrupt(f"事件索引 stride 不兼容: {ipath}")
    entries = data.get("entries")
    if not isinstance(entries, list) or not isinstance(data.get("count"), int):
        raise EventIndexCorrupt(f"事件索引 entries/count 非法: {ipath}")
    seqs = []
    for e in entries:
        if not (isinstance(e, dict) and isinstance(e.get("seq"), int)
                and isinstance(e.get("event_id"), str)
                and isinstance(e.get("segment"), str)
                and isinstance(e.get("offset"), int)):
            raise EventIndexCorrupt(f"事件索引 entry 非法: {ipath}")
        seqs.append(e["seq"])
    if seqs != sorted(seqs):
        raise EventIndexCorrupt(f"事件索引 entries 未按 seq 排序: {ipath}")
    return data


def _empty_index() -> dict:
    return {"version": INDEX_VERSION, "stride": INDEX_STRIDE,
            "count": 0, "last_seq": 0, "segments": [], "entries": []}


def _load_index_for_read(sessions_dir: Path | str, session_id: str,
                         paths: list[Path]) -> dict:
    """读路径加载 index：只做结构校验，容忍“事件已写、index 尚未 flush”。

    - 空 entries（会话刚建立/首轮 append 未 flush）⇒ 无 anchor 可用，
      调用方走只读全量扫描；不要求段签名一致（不能因落后而失效）。
    - 有 entries ⇒ 段名必须一致（rotation 必须已重建），且实际文件不得
      比 index 记录更短；实际更长 = 正常 tail 落后，允许最后 anchor +
      tail scan 补齐。
    - version/stride/entry 结构非法 ⇒ fail-visible（与历史一致）。
    """
    data = _read_index_raw(sessions_dir, session_id)
    if data is None:
        raise EventIndexCorrupt(
            f"事件索引缺失（需显式 rebuild_index）: {session_id}")
    entries = data.get("entries") or []
    if not entries:
        return data
    names = [p.name for p in paths]
    if [s.get("name") for s in data.get("segments") or []] != names:
        raise EventIndexCorrupt(f"事件索引陈旧（需 rebuild）: {session_id}")
    actual = {p.name: p.stat().st_size for p in paths}
    for seg in data.get("segments") or []:
        if actual.get(str(seg.get("name")), -1) < int(seg.get("size") or 0):
            raise EventIndexCorrupt(
                f"事件索引陈旧（段长度回退需 rebuild）: {session_id}")
    return data


def _require_index(sessions_dir: Path | str, session_id: str) -> dict:
    paths = _segment_paths(sessions_dir, session_id)
    if not paths:
        return _empty_index()
    return _load_index_for_read(sessions_dir, session_id, paths)


def _ensure_index(sessions_dir: Path | str, session_id: str) -> dict:
    """维护入口：确保 index 存在且与事件段同步（允许写盘）。

    - 缺失/空会话 ⇒ 写空 index；
    - 旧版本（v1）或段集合/长度变化 ⇒ 重建；
    - v2 结构损坏 ⇒ EventIndexCorrupt fail-visible（需显式 rebuild）；
    - events 中间/归档坏行 ⇒ EventLogCorrupt fail-visible。
    """
    paths = _segment_paths(sessions_dir, session_id)
    signature = _segment_signature(paths)
    ipath = _index_path(sessions_dir, session_id)
    if ipath.is_file():
        try:
            raw = json.loads(ipath.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise EventIndexCorrupt(f"事件索引损坏: {ipath}") from exc
        if not isinstance(raw, dict):
            raise EventIndexCorrupt(f"事件索引格式非法: {ipath}")
        if (raw.get("version") != INDEX_VERSION
                or raw.get("stride") != INDEX_STRIDE):
            # 旧版本/旧 stride 是可重建的派生缓存，不是损坏。
            return rebuild_index(sessions_dir, session_id)
        data = _read_index_raw(sessions_dir, session_id)
        if data is not None and data.get("segments") == signature:
            return data
    return rebuild_index(sessions_dir, session_id)


def _write_index_atomic(sessions_dir: Path | str, session_id: str,
                        data: dict) -> None:
    ipath = _index_path(sessions_dir, session_id)
    ipath.parent.mkdir(parents=True, exist_ok=True)
    tmp = ipath.with_name(f".{ipath.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    replace_with_retry(tmp, ipath)


def rebuild_index(sessions_dir: Path | str, session_id: str) -> dict:
    """显式重建稀疏索引（损坏索引的唯一恢复入口）。"""
    paths = _segment_paths(sessions_dir, session_id)
    data = _build_index(sessions_dir, session_id, paths)
    ipath = _index_path(sessions_dir, session_id)
    ipath.parent.mkdir(parents=True, exist_ok=True)
    tmp = ipath.with_name(f".{ipath.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    replace_with_retry(tmp, ipath)
    return data


def load_events(sessions_dir: Path | str, session_id: str
                ) -> tuple[list[dict], int]:
    """读取事件日志（跨轮转段；严格坏行语义）。

    流式读行，但返回完整 list（兼容恢复/测试路径）；分页读取不使用本函数。
    """
    events: list[dict] = []
    torn = [0]
    for _path, _offset, _rec in _iter_all(
            sessions_dir, session_id, torn=torn, prefix=events):
        pass
    return events, torn[0]


@runtime_checkable
class EventJournalPort(Protocol):
    """会话事件日志端口（调用方唯一可依赖的事件读取/写入契约）。

    2026-12-14（PLAN-000446 Phase 0.5）：`EventJournal` 是 File 后端的
    concrete 实现；product 与第三方存储消费者**不得**直接 import/构造它。
    统一经 `SessionStore.open_journal(session_id, read_only=…, lease=…)`
    取得本端口对象。`SqliteSessionStore`（Phase 1）返回自己的 SQLite
    实现，调用方零改动。

    语义保持当前事件契约：
    - append-only（事件 id/seq 不丢）；
    - 读路径 `iter_events`/`page_*`/`get_event` 不写盘（索引维护仅显式
      `ensure_index`/`rebuild_index`/`recover` 路径）；
    - 写租约由 store 的 `acquire_writer`/`release_writer` 提供，journal
      只校验并拒绝失效租约；
    - `close()` 幂等。
    """

    sessions_dir: Path
    session_id: str
    lease: Any
    last_tail_repair: dict

    @property
    def read_only(self) -> bool:
        """True = 只读实例（append/repair 等写入口拒绝）。

        维护入口 `ensure_index`/`rebuild_index` 属显式恢复/维护路径，
        展示读路径不得调用（读路径不写盘是调用方纪律）。
        """
        ...

    def append(self, event: Any, *, critical: bool | None = None) -> None: ...

    def append_many(self, events: list, *,
                    critical: bool | None = None) -> None: ...

    def flush(self) -> None: ...

    def close(self) -> None: ...

    def iter_events(self, *, torn: list[int] | None = None
                    ) -> Iterator[dict]: ...

    def iter_events_by_kinds(
            self, kinds: Iterable[str], *, after_seq: int = 0,
            upto_seq: int | None = None) -> Iterator[dict]: ...

    def count_events_by_kinds(
            self, kinds: Iterable[str], *, after_seq: int = 0,
            upto_seq: int | None = None,
            payload_field: str | None = None,
            payload_values: Iterable[Any] | None = None) -> int: ...

    def page_user_turn_targets_before(
            self, *, before_seq: int, limit: int,
            after_seq: int = 0) -> list[dict]: ...

    def seqs_by_ids(self, event_ids: Iterable[str]) -> dict[str, int]: ...

    def page_before(self, seq: int,
                    limit: int = DEFAULT_PAGE_LIMIT) -> EventPage: ...

    def page_after(self, seq: int,
                   limit: int = DEFAULT_PAGE_LIMIT) -> EventPage: ...

    def get_event(self, event_id: str) -> dict: ...

    def earliest_seq(self) -> int | None: ...

    def latest_seq(self) -> int | None: ...

    def latest_seq_of_kind(self, kind: str) -> int | None: ...

    def latest_event_ts(self) -> str | None: ...

    def ensure_index(self) -> dict: ...

    def rebuild_index(self) -> dict: ...

    def normalize_torn_tail(self) -> dict: ...

    def repair_dangling(self, events: Iterable[dict] | None = None
                        ) -> list[dict]: ...

    def sync_existing(self, events: list[dict]) -> None: ...


class EventJournal:
    """单写者事件日志（append-only）。"""

    def __init__(self, sessions_dir: Path | str, session_id: str, *,
                 queue_size: int = 1024,
                 max_bytes: int = 8 * 1024 * 1024,
                 read_only: bool = False,
                 lease: Any = None) -> None:
        self.sessions_dir = Path(sessions_dir)
        self.session_id = str(session_id)
        self.path = events_path(self.sessions_dir, self.session_id)
        if lease is not None:
            lease_sid = str(getattr(lease, "session_id", "") or "")
            if lease_sid != self.session_id:
                raise ValueError(
                    "EventJournal lease 与 session_id 不匹配："
                    f"{lease_sid!r} != {self.session_id!r}")
            if read_only:
                raise ValueError("只读 EventJournal 不接受写租约")
        #: 可选写租约（RES-089）：writable 产品路径必须传入；测试/低层可 None。
        self.lease = lease
        # 只读实例不得因为“打开展示页”而创建会话目录；缺失由 page/index
        # 读取 fail-visible。写实例才建立目录。
        if not read_only:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._q: queue.Queue = queue.Queue(maxsize=max(16, int(queue_size)))
        self._thread: threading.Thread | None = None
        self._started = False
        self._closed = False
        self._max_bytes = max(0, int(max_bytes))
        self._read_only = bool(read_only)
        self._error: BaseException | None = None
        self._error_lock = threading.Lock()
        self._index_lock = threading.Lock()
        # 内存 index state（仅写线程/维护入口更新）；磁盘 index 批量 flush。
        self._index_state: dict | None = None
        self._index_dirty = False
        self._index_since_flush = 0
        #: 最近一次 `normalize_torn_tail` 的修复报告（恢复路径审计）。
        self.last_tail_repair: dict = {}
        # 初始化维护入口：新会话写空 index；已有事件/旧 index 立即重建。
        # page/get 读路径不调用本入口（不写盘）。只读实例完全跳过派生索引
        # 维护（load_window 的纯读路径；iter_events 不依赖索引）。
        if self._read_only:
            return
        # 可写实例的构造会维护派生索引（写盘）——旧/已释放租约必须拒绝。
        self._check_lease()
        try:
            self.ensure_index()
        except EventLogCorrupt:
            # 事件日志本身损坏：保持“构造只建对象”的既有语义，由
            # page/rebuild 显式 fail-visible，不在这里自动修/吞掉。
            self._index_state = None

    @property
    def read_only(self) -> bool:
        """True = 只读实例（EventJournalPort 公开只读位）。"""
        return self._read_only

    # ---- 初始化已有上下文（attach 时） --------------------------------
    def normalize_torn_tail(self) -> dict:
        """规范化**当前段末尾**的 torn tail（唯一显式维护入口）。

        语义：
        - 只看 `events.jsonl` 末尾；归档段/中间坏行一律不动；
        - 末尾无换行但该行已是完整合法事件 ⇒ 只补一个换行（不改 JSON）
          并 fsync，保留事件（writer 写完 JSON、未写换行时崩溃）；
          reason=`missing_newline_complete`；
        - 末尾无换行且非法/半行 ⇒ 截断到上一完整换行，半行不参与后续
          append；reason=`missing_newline_truncated`；
        - 末尾整行带换行但不是合法事件（崩溃截断但带换行）⇒ 移除该末行；
          reason=`invalid_tail_line`；
        - 修复后 fsync，并重建派生索引（段长度已变化）；
        - 若末行之前仍是坏行 ⇒ `EventLogCorrupt` fail-visible（不是单一
          torn tail，禁止继续追加制造中间坏行）。

        返回：`{"repaired", "bytes_added", "bytes_removed",
        "tail_lines_removed", "reason", "path"}`——无修复时
        `repaired=False`。
        """
        if self._read_only:
            raise EventJournalError("只读 EventJournal 不可 normalize_torn_tail")
        self._check_lease()
        if self._started:
            raise RuntimeError("EventJournal 已开始写入，不能 normalize_torn_tail")
        report: dict[str, Any] = {
            "repaired": False, "bytes_added": 0, "bytes_removed": 0,
            "tail_lines_removed": 0, "reason": "",
            "path": str(self.path),
        }
        self.last_tail_repair = report
        if not self.path.is_file():
            return report
        size = self.path.stat().st_size
        if size <= 0:
            return report
        with open(self.path, "rb") as fh:
            last = _last_nonempty_line(fh, size)
            if last is None:
                return report
            start, _end, text, missing_newline = last
            invalid_line = not _line_is_event(text)
            if not missing_newline and not invalid_line:
                return report
            # 单一 torn tail 才可修；前面仍有坏行 = 中间损坏，fail-visible。
            prev = _prev_nonempty_line(fh, start)
            if prev is not None and not _line_is_event(prev[2]):
                raise EventLogCorrupt(
                    self.path, 0,
                    "末尾连续坏行（不是单一 torn tail；拒绝自动修复）")
            if missing_newline and not invalid_line:
                # 完整 JSON 只缺终止符：补换行保留事件，不截断。
                preserve = True
                cut = size
                reason = "missing_newline_complete"
            else:
                preserve = False
                cut = start                # 保留上一行末尾换行，删掉残缺末行
                reason = ("missing_newline_truncated" if missing_newline
                          else "invalid_tail_line")
        if preserve:
            with open(self.path, "ab") as fh:
                fh.write(b"\n")
                fh.flush()
                os.fsync(fh.fileno())
        else:
            if cut >= size:
                return report
            with open(self.path, "r+b") as fh:
                fh.truncate(cut)
                fh.flush()
                os.fsync(fh.fileno())
        # 段长度已变化：派生索引必须失效/重建，否则 latest_seq/page 会因
        # “索引陈旧（段长度回退）”拒绝读取。
        self.ensure_index()
        report.update({
            "repaired": True,
            "bytes_added": 1 if preserve else 0,
            "bytes_removed": 0 if preserve else int(size - cut),
            "tail_lines_removed": 0 if preserve else 1,
            "reason": reason,
        })
        return report

    def sync_existing(self, events: list[dict]) -> None:
        """把内存中已有事件补齐到日志（新文件全写；已有文件只补 seq 之后）。

        只允许在 append 之前调用；用于 resume/attach 时把既有 EventLog 落盘。
        **先规范化 torn tail**，再计算 missing——禁止在半行后直接 append。
        """
        if self._started:
            raise RuntimeError("EventJournal 已开始写入，不能 sync_existing")
        self._check_lease()
        # Phase B/C：生产只读边界——用索引/tail 扫描取最新 seq，不再
        # `load_events` 全量（完整读取只允许 recovery/test/export）。
        self.normalize_torn_tail()
        latest = self.latest_seq()
        max_seq = int(latest) if latest is not None else 0
        missing = [e for e in events if int(e.get("seq") or 0) > max_seq]
        if not missing:
            return
        if not self.path.exists():
            self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "a", encoding="utf-8") as fh:
            for ev in missing:
                fh.write(json.dumps(ev, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        # 直写事件后 index 签名已变：维护入口重建，保证 page/get 立即可用。
        self.ensure_index()

    def repair_dangling(self, events: Iterable[dict] | None = None
                        ) -> list[dict]:
        """规范化 tail + 单遍扫描 + 经同一 journal 原子追加恢复事件。

        - `events=None` ⇒ 规范化后通过 `iter_events()` 读取（同一真源）；
        - 追加走 `append_many`（单写者/一次 flush），不再直接写文件；
        - 追加后 `ensure_index()`，1 个/2 个 recovery 事件都可立即读。
        """
        if self._read_only:
            raise EventJournalError("只读 EventJournal 不可 repair_dangling")
        self._check_lease()
        if self._started:
            raise RuntimeError("EventJournal 已开始写入，不能 repair_dangling")
        self.normalize_torn_tail()
        stream = self.iter_events() if events is None else events
        pending: dict[str, str] = {}
        _open_tools: dict[str, dict] = {}
        max_seq = 0
        for ev in stream:
            max_seq = max(max_seq, int(ev.get("seq") or 0))
            kind = ev.get("kind")
            payload = ev.get("payload") or {}
            turn = payload.get("turn") or {}
            if kind in ("turn", "sys_recovery"):
                for part in turn.get("parts") or []:
                    if not isinstance(part, Mapping):
                        continue
                    if (part.get("type") == "tool_call"
                            and part.get("tool_call_id")):
                        pending[str(part["tool_call_id"])] = str(
                            part.get("tool_name") or "")
                    elif (part.get("type") == "tool_result"
                          and part.get("tool_call_id")):
                        pending.pop(str(part["tool_call_id"]), None)
            if kind == "sys_tool_start":
                _uid = str(payload.get("call_uid") or "")
                if _uid:
                    _open_tools[_uid] = dict(payload)
            elif kind == "sys_tool_end":
                _open_tools.pop(str(payload.get("call_uid") or ""), None)

        seq = max_seq + 1
        import time as _time
        import uuid as _uuid
        _extra: list[dict] = []
        for _uid, _p in _open_tools.items():
            _extra.append({
                "event_id": f"evt-{seq:06d}-{_uuid.uuid4().hex[:8]}",
                "seq": seq, "kind": "sys_tool_end",
                "payload": {
                    **_p, "status": "unknown", "outcome": "unknown",
                    "error_code": "E_INTERRUPTED",
                },
                "ts": _time.strftime("%Y-%m-%dT%H:%M:%SZ", _time.gmtime()),
            })
            seq += 1
        if pending:
            _extra.append({
                "event_id": f"evt-{seq:06d}-{_uuid.uuid4().hex[:8]}",
                "seq": seq, "kind": "sys_recovery",
                "payload": {
                    "reason": "missing_tool_result",
                    "turn": {
                        "role": "tool",
                        "parts": [{
                            "type": "tool_result",
                            "tool_call_id": cid,
                            "tool_name": name,
                            "tool_result": INTERRUPTED_TOOL_NOTE,
                        } for cid, name in pending.items()],
                    },
                },
                "ts": _time.strftime("%Y-%m-%dT%H:%M:%SZ", _time.gmtime()),
            })
        if not _extra:
            return []
        from deeparche.core.context import ConversationEvent
        self.append_many(
            [ConversationEvent.from_dict(e) for e in _extra], critical=True)
        self.ensure_index()
        return _extra

    def ensure_index(self) -> dict:
        """维护入口：确保 index 存在且与事件段同步（允许写盘）。

        只在初始化/attach/repair 等写路径调用；page/get 读路径绝不调用。
        """
        with self._index_lock:
            data = _ensure_index(self.sessions_dir, self.session_id)
            self._index_state = data
            self._index_dirty = False
            self._index_since_flush = 0
            return data

    def _record_index_event(self, event: Any, offset: int) -> None:
        """writer 内更新**内存** index state；按批次 flush，不逐事件重写。"""
        try:
            with self._index_lock:
                data = self._index_state
                if data is None:
                    return
                seq = int(getattr(event, "seq", 0)
                          or event.to_dict().get("seq", 0))
                eid = str(getattr(event, "event_id", "")
                          or event.to_dict().get("event_id", ""))
                count = int(data.get("count") or 0)
                if count % INDEX_STRIDE == 0:
                    data.setdefault("entries", []).append(
                        {"seq": seq, "event_id": eid,
                         "segment": self.path.name, "offset": int(offset)})
                data["count"] = count + 1
                data["last_seq"] = max(int(data.get("last_seq") or 0), seq)
                self._index_dirty = True
                self._index_since_flush += 1
                if self._index_since_flush >= INDEX_FLUSH_EVENTS:
                    self._flush_index_locked()
        except Exception as exc:  # noqa: BLE001 —— 索引只是派生缓存
            warnings.warn(f"[event-index] 增量扩展失败：{exc}", RuntimeWarning)

    def _flush_index_locked(self) -> None:
        """把内存 index state 批量原子落盘（调用方持有 _index_lock）。"""
        if self._index_state is None or not self._index_dirty:
            return
        try:
            paths = _segment_paths(self.sessions_dir, self.session_id)
            self._index_state["segments"] = _segment_signature(paths)
            _write_index_atomic(self.sessions_dir, self.session_id,
                                self._index_state)
            self._index_dirty = False
        finally:
            # 失败也归零间隔，避免每个 event 反复重试写盘。
            self._index_since_flush = 0

    def _rebuild_index_state_locked(self) -> None:
        """rotation 后立即重建 index（调用方持有 _index_lock）。"""
        try:
            self._index_state = rebuild_index(self.sessions_dir, self.session_id)
            self._index_dirty = False
            self._index_since_flush = 0
        except Exception as exc:  # noqa: BLE001 —— 派生缓存，事件写入优先
            self._index_state = None
            warnings.warn(f"[event-index] rotation 重建失败：{exc}",
                          RuntimeWarning)

    # ---- 写入 ---------------------------------------------------------
    def _check_lease(self) -> None:
        """写前租约 guard：已释放/旧 epoch 的租约拒绝写入。"""
        lease = self.lease
        if lease is None:
            return
        if not getattr(lease, "active", False):
            from deeparche.orch.session_lock import SessionLeaseLost
            raise SessionLeaseLost(
                f"会话 {self.session_id} 的写租约已失效（epoch "
                f"{getattr(lease, 'writer_epoch', '?')}）——"
                "拒绝写入；请重新 acquire 并重载最新 events/checkpoint")

    def _ensure_started(self) -> None:
        if self._started:
            return
        self._started = True
        self._thread = threading.Thread(
            target=self._writer, name=f"event-journal-{self.session_id[:8]}",
            daemon=True)
        self._thread.start()

    def append(self, event: Any, *, critical: bool | None = None) -> None:
        """追加事件；critical=True 时等待 fsync 完成，失败抛 EventJournalError。

        critical=None ⇒ 按事件 kind 的默认策略（关键事件 fsync）；
        显式 critical 覆盖 kind 策略（如 title 的 sys_internal 由调用方置 True）。
        turn 事件按 kind 统一 critical，不按 role 细分（初始策略；D1 为后续开关）。
        """
        if self._read_only:
            raise EventJournalError("只读 EventJournal 不可写")
        if self._closed:
            raise EventJournalError("EventJournal 已关闭")
        self._check_lease()
        if critical is None:
            critical = getattr(event, "kind", "") in CRITICAL_KINDS
        self._raise_if_error()
        self._ensure_started()
        done = threading.Event()
        try:
            self._q.put((event, bool(critical), done), timeout=5)
        except queue.Full as exc:
            raise EventJournalError("事件日志队列持续满（写入背压）") from exc
        if critical:
            if not done.wait(timeout=60):
                raise EventJournalError("事件日志 fsync 超时")
            self._raise_if_error()

    def append_many(self, events: list, *, critical: bool | None = None
                    ) -> None:
        """一批事件作为单一逻辑提交（一次入队/一次 flush；失败整批可见）。"""
        if not events:
            return
        if self._read_only:
            raise EventJournalError("只读 EventJournal 不可写")
        if self._closed:
            raise EventJournalError("EventJournal 已关闭")
        self._check_lease()
        items: list[tuple[object, bool]] = []
        for event in events:
            crit = (bool(critical) if critical is not None
                    else getattr(event, "kind", "") in CRITICAL_KINDS)
            items.append((event, crit))
        self._raise_if_error()
        self._ensure_started()
        done = threading.Event()
        try:
            self._q.put((("__many__", items), any(c for _, c in items), done),
                        timeout=5)
        except queue.Full as exc:
            raise EventJournalError("事件日志队列持续满（写入背压）") from exc
        if any(c for _, c in items):
            if not done.wait(timeout=60):
                raise EventJournalError("事件日志 fsync 超时")
            self._raise_if_error()

    def flush(self) -> None:
        """屏障：等待所有已入队事件写完并 fsync（回合末调用）。"""
        if not self._started:
            return
        self._check_lease()
        self._raise_if_error()
        done = threading.Event()
        self._q.put(("__flush__", False, done))
        if not done.wait(timeout=60):
            raise EventJournalError("事件日志 flush 超时")
        self._raise_if_error()

    def close(self) -> None:
        if self._closed:
            return
        try:
            self.flush()
        finally:
            self._closed = True
            if self._thread is not None:
                self._q.put(("__stop__", False, threading.Event()))
                self._thread.join(timeout=5)
                self._thread = None

    # ---- 只读分页 / 稀疏索引 ------------------------------------------
    def earliest_seq(self) -> int | None:
        """日志中最早事件的 seq；空会话 → None（不调用 load_events）。

        优先 sparse index 的首个 anchor（构建/增量索引总锚定首事件）；
        无 anchor（全新/索引落后）时流式读取首个事件，内存有界。跨段正确。
        """
        with self._index_lock:
            data = _require_index(self.sessions_dir, self.session_id)
        entries = data.get("entries") or []
        if entries:
            return int(entries[0]["seq"])
        for _path, _offset, rec in _iter_all(
                self.sessions_dir, self.session_id):
            return int(rec["seq"])
        return None

    def latest_seq(self) -> int | None:
        """日志中最新事件的 seq；空会话 → None（不调用 load_events）。

        从最后一个 sparse anchor 流式读到当前段末（索引批量 flush 的落后
        由 tail scan 补齐）；无 anchor 时流式扫描全段。跨段正确。
        """
        with self._index_lock:
            data = _require_index(self.sessions_dir, self.session_id)
        entries = data.get("entries") or []
        if entries:
            stream = _iter_from_anchor(
                self.sessions_dir, self.session_id, entries[-1])
        else:
            stream = _iter_all(self.sessions_dir, self.session_id)
        last: int | None = None
        for _path, _offset, rec in stream:
            last = int(rec["seq"])
        return last

    def latest_seq_of_kind(self, kind: str) -> int | None:
        if not isinstance(kind, str) or not kind:
            raise ValueError("kind 不能为空")
        last: int | None = None
        for _path, _offset, rec in _iter_all(
                self.sessions_dir, self.session_id):
            if str(rec.get("kind") or "") != kind:
                continue
            seq = rec.get("seq")
            if isinstance(seq, int) and not isinstance(seq, bool):
                last = int(seq)
        return last

    def latest_event_ts(self) -> str | None:
        last: str | None = None
        for _path, _offset, rec in _iter_all(
                self.sessions_dir, self.session_id):
            last = str(rec.get("ts") or "") or None
        return last

    def page_before(self, seq: int, limit: int = DEFAULT_PAGE_LIMIT) -> EventPage:
        """从 sparse anchor 起读 seq 之前最近 limit 个事件。"""
        limit = validate_page_limit(limit)
        if not isinstance(seq, int) or seq < 0:
            raise ValueError(f"非法 page seq={seq!r}")
        with self._index_lock:
            data = _require_index(self.sessions_dir, self.session_id)
        entries = data.get("entries") or []
        if not entries:
            # index 尚无 anchor（首轮 append 未 flush/全新会话）：只读全量
            # 扫描；page/get 读路径不写 index。
            kept: list[dict] = []
            total_before = 0
            seen_after = False
            for _p, _o, rec in _iter_all(self.sessions_dir, self.session_id):
                rseq = int(rec["seq"])
                if rseq >= seq:
                    seen_after = True
                    break
                total_before += 1
                kept.append(rec)
                if len(kept) > limit:
                    kept.pop(0)
            return _page(kept, has_before=total_before > len(kept),
                         has_after=seen_after)
        seqs = [int(e["seq"]) for e in entries]
        pos = bisect.bisect_left(seqs, seq) - 1
        if pos < 0:
            return _page([], has_before=False,
                         has_after=seq <= int(data.get("last_seq") or 0))
        # 每 anchor 最多 64 个事件；向前多取一个 anchor 保证 limit 可填满。
        start = max(0, pos - ((limit + INDEX_STRIDE - 1) // INDEX_STRIDE))
        kept: list[dict] = []
        seen_after = False
        total_before = 0
        for _p, _o, rec in _iter_from_anchor(
                self.sessions_dir, self.session_id, entries[start]):
            rseq = int(rec["seq"])
            if rseq >= seq:
                seen_after = True
                break
            total_before += 1
            kept.append(rec)
            if len(kept) > limit:
                kept.pop(0)
        return _page(
            kept, has_before=(start > 0 or total_before > len(kept)),
            has_after=seen_after)

    def page_after(self, seq: int, limit: int = DEFAULT_PAGE_LIMIT) -> EventPage:
        """从 sparse anchor 起读 seq 之后最早 limit 个事件。"""
        limit = validate_page_limit(limit)
        if not isinstance(seq, int) or seq < 0:
            raise ValueError(f"非法 page seq={seq!r}")
        with self._index_lock:
            data = _require_index(self.sessions_dir, self.session_id)
        entries = data.get("entries") or []
        if not entries:
            # 无 anchor：只读全量扫描（不重建 index）。
            kept: list[dict] = []
            seen_before = False
            seen_after = False
            for _p, _o, rec in _iter_all(self.sessions_dir, self.session_id):
                rseq = int(rec["seq"])
                if rseq <= seq:
                    seen_before = True
                    continue
                if len(kept) >= limit:
                    seen_after = True
                    break
                kept.append(rec)
            return _page(kept, has_before=seen_before, has_after=seen_after)
        seqs = [int(e["seq"]) for e in entries]
        pos = bisect.bisect_right(seqs, seq)
        start = max(0, pos - 1)
        kept: list[dict] = []
        seen_before = False
        seen_after = False
        for _p, _o, rec in _iter_from_anchor(
                self.sessions_dir, self.session_id, entries[start]):
            rseq = int(rec["seq"])
            if rseq <= seq:
                seen_before = True
                continue
            if len(kept) >= limit:
                seen_after = True
                break
            kept.append(rec)
        return _page(kept, has_before=seen_before, has_after=seen_after)

    def get_event(self, event_id: str) -> dict:
        """event_id → 事件 dict；索引命中则定位读取，否则流式扫描。"""
        if not event_id:
            raise EventNotFoundError("event_id 不能为空")
        with self._index_lock:
            paths = _segment_paths(self.sessions_dir, self.session_id)
            if _index_path(self.sessions_dir, self.session_id).is_file():
                data = _load_index_for_read(
                    self.sessions_dir, self.session_id, paths)
            else:
                data = None
        for entry in (data or {}).get("entries") or []:
            if entry.get("event_id") != event_id:
                continue
            path = self.path.parent / entry["segment"]
            rec = _read_at(path, int(entry["offset"]))
            if rec is not None and str(rec.get("event_id")) == event_id:
                return rec
        for _p, _o, rec in _iter_all(self.sessions_dir, self.session_id):
            if str(rec.get("event_id")) == event_id:
                return rec
        raise EventNotFoundError(f"event_id 不存在: {event_id}")

    def iter_events(self, *, torn: list[int] | None = None):
        """流式读取所有有效事件（不构造全量 list）。

        `torn` 传入计数槽时，返回当前段末尾被丢弃的 torn 行数（读取语义
        与 `load_events` 一致；中间/归档坏行仍 `EventLogCorrupt`）。
        """
        for _path, _offset, rec in _iter_all(
                self.sessions_dir, self.session_id, torn=torn):
            yield rec

    def iter_events_by_kinds(self, kinds: Iterable[str], *,
                             after_seq: int = 0,
                             upto_seq: int | None = None):
        """按 kind 集合流式读取事件（seq 升序；File 后端内部回退扫描）。

        `after_seq` 为开区间下界（seq > after_seq）；`upto_seq` 为闭区间
        上界（seq <= upto_seq）。只读路径，不写 index；SQLite 后端走
        `idx_events_kind_seq` 索引，File 后端保留同语义的流式回退。
        """
        wanted = {str(kind) for kind in kinds if str(kind or "")}
        if not wanted:
            return
        if (isinstance(after_seq, bool) or not isinstance(after_seq, int)
                or after_seq < 0):
            raise ValueError(f"非法 after_seq={after_seq!r}")
        if upto_seq is not None and (
                isinstance(upto_seq, bool) or not isinstance(upto_seq, int)
                or upto_seq < 0):
            raise ValueError(f"非法 upto_seq={upto_seq!r}")
        if upto_seq is not None and upto_seq <= after_seq:
            return
        for _path, _offset, rec in _iter_all(
                self.sessions_dir, self.session_id):
            seq = rec.get("seq")
            if not isinstance(seq, int) or isinstance(seq, bool):
                continue
            if seq <= after_seq:
                continue
            if upto_seq is not None and seq > upto_seq:
                break
            if str(rec.get("kind") or "") in wanted:
                yield rec

    def count_events_by_kinds(
            self, kinds: Iterable[str], *, after_seq: int = 0,
            upto_seq: int | None = None,
            payload_field: str | None = None,
            payload_values: Iterable[Any] | None = None) -> int:
        """按 kind 计数（可选 payload 字段取值过滤；File 流式回退）。

        `after_seq` 为开区间下界（seq > after_seq）；`upto_seq` 为闭区间
        上界（seq <= upto_seq）；`payload_field` 为 `payload` 内点分路径，
        `payload_values` 为允许取值集合（二者需同时提供）。只读路径，
        不构造事件列表、不写盘。
        """
        field, values = _normalize_payload_filter(
            payload_field, payload_values)
        if (isinstance(after_seq, bool) or not isinstance(after_seq, int)
                or after_seq < 0):
            raise ValueError(f"非法 after_seq={after_seq!r}")
        if upto_seq is not None and (
                isinstance(upto_seq, bool) or not isinstance(upto_seq, int)
                or upto_seq < 0):
            raise ValueError(f"非法 upto_seq={upto_seq!r}")
        wanted = {str(kind) for kind in kinds if str(kind or "")}
        if not wanted:
            return 0
        if upto_seq is not None and upto_seq <= after_seq:
            return 0
        if field is not None and not values:
            return 0
        count = 0
        for _path, _offset, rec in _iter_all(
                self.sessions_dir, self.session_id):
            seq = rec.get("seq")
            if not isinstance(seq, int) or isinstance(seq, bool):
                continue
            if seq <= after_seq:
                continue
            if upto_seq is not None and seq > upto_seq:
                break
            if str(rec.get("kind") or "") not in wanted:
                continue
            if field is not None and not _payload_filter_matches(
                    rec, field, values):
                continue
            count += 1
        return count

    def page_user_turn_targets_before(
            self, *, before_seq: int, limit: int,
            after_seq: int = 0) -> list[dict]:
        """user turn target 候选页（seq 降序；D 类目标索引 / File 流式回退）。

        条件：`after_seq < seq < before_seq`，kind ∈ {turn, sys_recovery} 且
        `payload.turn.role == "user"`。File 后端内部流式过滤且内存仅保留
        limit 条；SQLite 后端走派生部分索引 `idx_events_user_target_seq`。
        """
        limit = validate_page_limit(limit)
        if (isinstance(before_seq, bool) or not isinstance(before_seq, int)
                or before_seq < 0):
            raise ValueError(f"非法 before_seq={before_seq!r}")
        if (isinstance(after_seq, bool) or not isinstance(after_seq, int)
                or after_seq < 0):
            raise ValueError(f"非法 after_seq={after_seq!r}")
        if before_seq <= after_seq:
            return []
        kept: deque[dict] = deque(maxlen=limit)
        for _path, _offset, rec in _iter_all(
                self.sessions_dir, self.session_id):
            seq = rec.get("seq")
            if not isinstance(seq, int) or isinstance(seq, bool):
                continue
            if seq <= after_seq:
                continue
            if seq >= before_seq:
                continue
            if not _is_user_turn_target_record(rec):
                continue
            kept.append(rec)
        return list(reversed(kept))

    def seqs_by_ids(self, event_ids: Iterable[str]) -> dict[str, int]:
        """批量解析 event_id → seq（只读；File 流式回退，不逐目标 get_event）。"""
        wanted = {str(eid) for eid in event_ids if str(eid or "")}
        if not wanted:
            return {}
        out: dict[str, int] = {}
        for _path, _offset, rec in _iter_all(
                self.sessions_dir, self.session_id):
            eid = str(rec.get("event_id") or "")
            if eid not in wanted:
                continue
            seq = rec.get("seq")
            if isinstance(seq, int) and not isinstance(seq, bool):
                out[eid] = int(seq)
                if len(out) >= len(wanted):
                    break
        return out

    def rebuild_index(self) -> dict:
        """显式重建稀疏索引（损坏索引的唯一恢复入口）。"""
        with self._index_lock:
            data = rebuild_index(self.sessions_dir, self.session_id)
            self._index_state = data
            self._index_dirty = False
            self._index_since_flush = 0
            return data

    # ---- 轮转 ---------------------------------------------------------
    def _rotate(self) -> None:
        """events.jsonl → .1；已有 .N 顺移，绝不删账。"""
        if not self.path.is_file():
            return
        parent = self.path.parent
        archives = []
        for p in parent.glob("events.jsonl.*"):
            suffix = p.name[len("events.jsonl."):]
            if suffix.isdigit():
                archives.append((int(suffix), p))
        for n, p in sorted(archives, reverse=True):
            p.replace(parent / f"events.jsonl.{n + 1}")
        self.path.replace(parent / "events.jsonl.1")

    # ---- 单写者 -------------------------------------------------------
    def _set_error(self, exc: BaseException) -> None:
        with self._error_lock:
            if self._error is None:
                self._error = exc

    def _raise_if_error(self) -> None:
        with self._error_lock:
            exc = self._error
        if exc is not None:
            raise EventJournalError(f"事件日志写入失败: {exc}") from exc

    def _writer(self) -> None:
        fh = None
        try:
            fh = open(self.path, "a", encoding="utf-8")
            while True:
                item = self._q.get()
                event, critical, done = item
                if event == "__stop__":
                    break
                if event == "__flush__":
                    if fh is not None:
                        fh.flush()
                        os.fsync(fh.fileno())
                    try:
                        with self._index_lock:
                            self._flush_index_locked()
                    except Exception as exc:  # noqa: BLE001
                        warnings.warn(
                            f"[event-index] flush 失败：{exc}", RuntimeWarning)
                    done.set()
                    continue
                try:
                    if (isinstance(event, tuple) and len(event) == 2
                            and event[0] == "__many__"):
                        many = event[1]
                        for ev, _crit in many:
                            offset = fh.tell()
                            fh.write(json.dumps(ev.to_dict(),
                                                ensure_ascii=False) + "\n")
                            fh.flush()
                            if _crit:
                                os.fsync(fh.fileno())
                            if self._max_bytes and fh.tell() >= self._max_bytes:
                                fh.flush()
                                os.fsync(fh.fileno())
                                fh.close()
                                self._rotate()
                                fh = open(self.path, "a", encoding="utf-8")
                                # rotation 改变段名集合：立即重建 index
                                with self._index_lock:
                                    self._rebuild_index_state_locked()
                            else:
                                self._record_index_event(ev, offset)
                        if any(c for _, c in many) and not critical:
                            os.fsync(fh.fileno())
                        done.set()
                        continue
                    offset = fh.tell()
                    fh.write(json.dumps(event.to_dict(),
                                        ensure_ascii=False) + "\n")
                    fh.flush()
                    if critical:
                        os.fsync(fh.fileno())
                    if self._max_bytes and fh.tell() >= self._max_bytes:
                        fh.flush()
                        os.fsync(fh.fileno())
                        fh.close()
                        self._rotate()
                        fh = open(self.path, "a", encoding="utf-8")
                        with self._index_lock:
                            self._rebuild_index_state_locked()
                    else:
                        self._record_index_event(event, offset)
                    done.set()
                except BaseException as exc:  # noqa: BLE001
                    self._set_error(exc)
                    done.set()
                    # 唤醒所有等待者：后续 append/flush 会读到 _error
                    while True:
                        try:
                            _e, _c, _d = self._q.get_nowait()
                        except queue.Empty:
                            break
                        _d.set()
                    return
        except BaseException as exc:  # noqa: BLE001
            self._set_error(exc)
        finally:
            if fh is not None:
                try:
                    fh.flush()
                    os.fsync(fh.fileno())
                    fh.close()
                except OSError:
                    pass
            try:
                with self._index_lock:
                    self._flush_index_locked()
            except Exception as exc:  # noqa: BLE001
                warnings.warn(f"[event-index] close 落盘失败：{exc}",
                              RuntimeWarning)
