"""SQLite 会话存储后端（PLAN-000446 Phase 1——per-session content）。

设计（DEC-000140 / REPORT-000733 / CONTRACT.md「会话存储端口与字段权威」）：

- 每个会话目录自包含：``session.meta.json`` + ``session.db`` + ``attachments/``；
- ``session.db`` 是所有 durable 状态的**唯一权威**：
  A 类 ``session_meta``、B 类 ``session_state``、C 类 ``events``
  （append-only）、D 类 ``session_derived``（cost 派生缓存）；
- ``session.meta.json`` 只是 A 类 discovery cache：从 DB ``session_meta``
  派生、固定小体积、原子替换、可丢失/可重建，不是第二真相源；
- 事件读取/分页/索引维护通过 ``SqliteEventJournal`` 实现
  ``EventJournalPort``；窗口/压缩/分支查询走 SQL 索引（``events(kind, seq)``
  与 ``window_events``/``branch_events``/``epoch_events`` 视图），不扫描
  ``events.jsonl``，也不另存文本事件日志；
- 只使用 Python 标准库 ``sqlite3``；不引入 ORM/外部依赖；
- 不创建 workspace session-index 树，不提供 index refresh API；
- 不读取 0.50.10 旧 File 格式（旧目录由 Phase 3 静态迁移脚本处理）。

FileSessionStore 仍是平台 File 后端；本模块是另一个 ``SessionStore`` 实现，
两者共享 ``tests/test_session_store_contract.py`` 合同测试。

**物理 fork 克隆原语（PLAN-000449）**：``clone_session_storage`` 在
``through_seq=None`` 时走一致性整库 backup（兼容 source WAL/active writer），
有界前缀时用 SQL 复制 ``seq <= through_seq``（不带 tail、无全量前缀重放）；
目标先写入隐藏 staging，由 ``finalize_cloned_session`` 校验 schema/外键/
meta 后原子发布（派生 ``session.meta.json``）。
"""

from __future__ import annotations

import copy
import errno
import json
import os
import shutil
import sqlite3
import tempfile
import threading
import time
import warnings
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any
from uuid import uuid4

from deeparche.core.atomic import replace_with_retry
from deeparche.core.event_window import (
    DEFAULT_PAGE_LIMIT,
    EventNotFoundError,
    EventPage,
    validate_page_limit,
)
from deeparche.orch.event_journal import (
    EventJournalError,
    _normalize_payload_filter,
)
from deeparche.orch.session import (
    CloneStorageResult,
    EventTransform,
    EventWrite,
    ImportStats,
    SessionCloneError,
    SessionDerivedWrite,
    SessionEntry,
    SessionIndexUnsupported,
    SessionLayout,
    SessionMeta,
    SessionMetaWrite,
    SessionScanResult,
    SessionScanSkip,
    SessionSnapshot,
    SessionStateWrite,
    SessionStorageInspection,
    UNSET,
    _event_transform_validated,
    _make_clone_staging_dir,
    _normalize_snapshot_target,
    _prune_empty_parents,
    _publish_clone_directory,
    _require_session_snapshot,
    _validate_clone_session_id,
    _validate_clone_through_seq,
    _validate_meta_update_values,
    _validated_event_writes,
    copy_session_entries,
    derive_session_fork,
    derive_session_identity,
    remove_session_entries,
    validate_session_id,
)

#: 会话目录内固定文件名（A 类 cache / C+B+D 内容权威）。
META_FILENAME = "session.meta.json"
DB_FILENAME = "session.db"
ATTACHMENTS_DIRNAME = "attachments"

#: session.meta.json 自身格式版本（A 类 cache）。
META_FORMAT = "session-meta"
META_SCHEMA_VERSION = 1

#: session.db schema 版本（PRAGMA user_version）。
DB_SCHEMA_VERSION = 1

#: SQLite 单语句参数上限（保守分块；SQLite 3.32+ 默认 32766，旧版 999）。
_SQL_PARAM_CHUNK = 900


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS session_meta (
    session_id TEXT PRIMARY KEY,
    name TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL DEFAULT 'default',
    agent_kind TEXT NOT NULL DEFAULT 'primary',
    parent_session_id TEXT NOT NULL DEFAULT '',
    root_session_id TEXT NOT NULL DEFAULT '',
    depth INTEGER NOT NULL DEFAULT 0,
    agent TEXT NOT NULL DEFAULT '',
    fork_parent_session_id TEXT NOT NULL DEFAULT '',
    fork_root_session_id TEXT NOT NULL DEFAULT '',
    forked_from_event_id TEXT NOT NULL DEFAULT '',
    forked_at_seq INTEGER NOT NULL DEFAULT 0,
    fork_name TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    last_active REAL NOT NULL,
    message_count INTEGER NOT NULL DEFAULT 0,
    count_is_estimate INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS session_state (
    session_id TEXT PRIMARY KEY
        REFERENCES session_meta(session_id) ON DELETE CASCADE,
    system_prompt TEXT NOT NULL DEFAULT '',
    system_spec_json TEXT,
    checkpoint_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS session_derived (
    session_id TEXT PRIMARY KEY
        REFERENCES session_meta(session_id) ON DELETE CASCADE,
    cost_data_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY CHECK (seq > 0),
    event_id TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT '',
    turn_id TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_events_kind_seq ON events(kind, seq);
CREATE INDEX IF NOT EXISTS idx_events_user_target_seq
    ON events(seq)
    WHERE kind IN ('turn', 'sys_recovery')
      AND json_extract(payload_json, '$.turn.role') = 'user';

CREATE VIEW IF NOT EXISTS window_events AS
    SELECT seq, event_id, kind, payload_json, created_at, turn_id
    FROM events WHERE kind = 'sys_compaction';
CREATE VIEW IF NOT EXISTS branch_events AS
    SELECT seq, event_id, kind, payload_json, created_at, turn_id
    FROM events WHERE kind = 'sys_branch';
CREATE VIEW IF NOT EXISTS epoch_events AS
    SELECT seq, event_id, kind, payload_json, created_at, turn_id
    FROM events WHERE kind = 'epoch';
"""


_META_COLUMNS = (
    "session_id", "name", "role", "agent_kind", "parent_session_id",
    "root_session_id", "depth", "agent", "fork_parent_session_id",
    "fork_root_session_id", "forked_from_event_id", "forked_at_seq",
    "fork_name", "created_at", "last_active", "message_count",
    "count_is_estimate",
)

_EVENT_COLUMNS = "seq, event_id, kind, payload_json, created_at, turn_id"

_META_REQUIRED_KEYS = tuple(_META_COLUMNS)


# ============================================================
# 路径 / 连接 / schema
# ============================================================

def _safe_id(session_id: str) -> str:
    """文件名安全 id（路径遍历防护——与 FileSessionStore 同口径）。"""
    return (str(session_id).replace("/", "_").replace("\\", "_")
            .replace("..", "_"))


def _session_dir(sessions_dir: Path, session_id: str) -> Path:
    return Path(sessions_dir) / _safe_id(session_id)


def _db_path(sessions_dir: Path, session_id: str) -> Path:
    return _session_dir(sessions_dir, session_id) / DB_FILENAME


def _meta_path(sessions_dir: Path, session_id: str) -> Path:
    return _session_dir(sessions_dir, session_id) / META_FILENAME


def _unsupported(message: str) -> SessionIndexUnsupported:
    return SessionIndexUnsupported(
        f"{message}；当前存储只支持 session.db schema v{DB_SCHEMA_VERSION}，"
        "不支持旧格式/自动迁移；请删除或重建该会话")


def _is_legacy_session_dir(directory: Path) -> bool:
    """目录是否是 0.50.10 旧 File 会话（无 session.db 但有旧格式文件）。"""
    try:
        if (directory / DB_FILENAME).is_file():
            return False
        names = [p.name for p in directory.iterdir()]
    except OSError:
        return False
    return any(
        name == "session.json" or name.startswith("events.jsonl")
        for name in names)


def _legacy_error(session_ids: Iterable[str]) -> SessionIndexUnsupported:
    ids = sorted({str(sid) for sid in session_ids if str(sid or "")})
    sample = "、".join(ids[:5])
    suffix = f" 等 {len(ids)} 个会话" if len(ids) > 5 else ""
    return SessionIndexUnsupported(
        "检测到 0.50.10 旧 File 格式会话"
        f"（{sample}{suffix}）：当前运行时只支持 session.db 新格式，"
        "不读取/不迁移旧格式；请运行随版本分发的迁移脚本把这些会话转换为"
        "新存储后重试")


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (name,)).fetchone()
    return row is not None


_USER_TARGET_INDEX = "idx_events_user_target_seq"

_DERIVED_INDEX_SQL = (
    ("idx_events_kind_seq",
     "CREATE INDEX IF NOT EXISTS idx_events_kind_seq ON events(kind, seq)"),
    (_USER_TARGET_INDEX,
     "CREATE INDEX IF NOT EXISTS idx_events_user_target_seq "
     "ON events(seq) WHERE kind IN ('turn', 'sys_recovery') "
     "AND json_extract(payload_json, '$.turn.role') = 'user'"),
)


def _ensure_derived_indexes(conn: sqlite3.Connection) -> None:
    """确保 D 类派生索引存在（只由 events 派生；可由 rebuild_index 重建）。"""
    for _name, sql in _DERIVED_INDEX_SQL:
        conn.execute(sql)


def _init_schema(conn: sqlite3.Connection) -> None:
    """按平台单源 schema 初始化空 DB（schema/索引/视图/user_version）。"""
    conn.executescript(_SCHEMA_SQL)
    conn.execute(f"PRAGMA user_version = {DB_SCHEMA_VERSION}")


def _validate_or_init_schema(conn: sqlite3.Connection, *,
                             read_only: bool) -> None:
    version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    if version == 0:
        if read_only:
            raise _unsupported("session.db schema 未初始化")
        has_any_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' "
            "AND name NOT LIKE 'sqlite_%' LIMIT 1").fetchone() is not None
        if has_any_table:
            raise _unsupported("session.db 缺少 schema 版本标记（非当前格式）")
        _init_schema(conn)
        return
    if version != DB_SCHEMA_VERSION:
        raise _unsupported(
            f"session.db schema 版本不受支持（v{version} != "
            f"v{DB_SCHEMA_VERSION}）")
    missing = [name for name in (
        "session_meta", "session_state", "session_derived", "events")
        if not _has_table(conn, name)]
    if missing:
        raise _unsupported(f"session.db schema 缺少表：{missing}")
    if not read_only:
        _ensure_derived_indexes(conn)


def _connect(db_path: Path, *, read_only: bool = False,
             create: bool = False) -> sqlite3.Connection | None:
    """打开 session.db（read_only 缺失文件返回 None；不写旧格式）。"""
    db_path = Path(db_path)
    if read_only:
        if not db_path.is_file():
            return None
        uri = db_path.resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5.0,
                               check_same_thread=False)
    else:
        if create:
            db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(db_path), timeout=5.0,
                               isolation_level=None,
                               check_same_thread=False)
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = FULL")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA foreign_keys = ON")
    _validate_or_init_schema(conn, read_only=read_only)
    if read_only:
        conn.execute("PRAGMA query_only = ON")
    return conn


_CLONE_REQUIRED_OBJECTS = frozenset({
    "session_meta", "session_state", "session_derived", "events",
    "window_events", "branch_events", "epoch_events",
})
_CLONE_REQUIRED_INDEXES = ("idx_events_kind_seq", "idx_events_user_target_seq")


def _source_read_uri(source_db: Path) -> str:
    """源库只读 URI：无 WAL 时 immutable（不建 sidecar）；有活跃 WAL 时 mode=ro。"""
    wal = source_db.with_name(source_db.name + "-wal")
    try:
        has_wal = wal.is_file() and wal.stat().st_size > 0
    except OSError:
        has_wal = False
    uri = source_db.resolve().as_uri()
    return uri + ("?mode=ro" if has_wal else "?mode=ro&immutable=1")


def _clone_source_connection(source_db: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(
        _source_read_uri(source_db), uri=True, timeout=5.0,
        check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA foreign_keys = ON")
    _validate_or_init_schema(conn, read_only=True)
    conn.execute("PRAGMA query_only = ON")
    return conn


def _normalize_staged_db(db_path: Path) -> None:
    """staging DB 收口为单文件（journal_mode=DELETE；无 WAL 残留）。"""
    conn = sqlite3.connect(str(db_path), timeout=5.0, isolation_level=None)
    try:
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("PRAGMA journal_mode = DELETE")
    finally:
        conn.close()
    wal = db_path.with_name(db_path.name + "-wal")
    if wal.is_file() and wal.stat().st_size > 0:
        raise SessionCloneError("staging session.db WAL 未清空")
    for suffix in ("-wal", "-shm", "-journal"):
        side = db_path.with_name(db_path.name + suffix)
        if side.is_file():
            try:
                side.unlink()
            except OSError:
                pass


def _clone_sqlite_head(source_db: Path, staging_db: Path
                       ) -> tuple[int, int, int]:
    """SQLite 一致性 backup -> staging DB（完整行/结构/schema/user_version）。"""
    source = _clone_source_connection(source_db)
    try:
        target = sqlite3.connect(str(staging_db))
        try:
            source.backup(target)
        finally:
            target.close()
    finally:
        source.close()
    _normalize_staged_db(staging_db)
    conn = _connect(staging_db, read_only=True)
    if conn is None:
        raise SessionCloneError("staging session.db 缺失")
    try:
        row = conn.execute(
            "SELECT COUNT(*), COALESCE(MAX(seq), 0) FROM events").fetchone()
        events_copied = int(row[0] or 0)
        max_seq = int(row[1] or 0)
    finally:
        conn.close()
    return events_copied, max_seq, max_seq


def _clone_sqlite_prefix(source_db: Path, staging_db: Path,
                         through_seq: int) -> tuple[int, int, int]:
    """当前 schema + ATTACH source 只读 + INSERT SELECT raw events prefix。"""
    source = _clone_source_connection(source_db)
    source.close()
    conn = sqlite3.connect(str(staging_db), timeout=5.0,
                           isolation_level=None, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = DELETE")
        _validate_or_init_schema(conn, read_only=False)
        conn.execute("ATTACH DATABASE ? AS src",
                     (_source_read_uri(source_db),))
        try:
            version = int(conn.execute(
                "PRAGMA src.user_version").fetchone()[0])
            if version != DB_SCHEMA_VERSION:
                raise _unsupported(
                    f"源 session.db schema 版本不受支持（v{version} != "
                    f"v{DB_SCHEMA_VERSION}）")
            conn.execute("BEGIN IMMEDIATE")
            try:
                source_head = int(conn.execute(
                    "SELECT COALESCE(MAX(seq), 0) FROM src.events"
                ).fetchone()[0] or 0)
                conn.execute(
                    f"INSERT INTO main.events ({_EVENT_COLUMNS}) "
                    f"SELECT {_EVENT_COLUMNS} FROM src.events "
                    "WHERE seq <= ? ORDER BY seq", (int(through_seq),))
                row = conn.execute(
                    "SELECT COUNT(*), COALESCE(MAX(seq), 0) FROM main.events"
                ).fetchone()
                events_copied = int(row[0] or 0)
                max_seq = int(row[1] or 0)
                conn.execute("COMMIT")
            except BaseException:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
        finally:
            try:
                conn.execute("DETACH DATABASE src")
            except sqlite3.Error:
                pass
    finally:
        conn.close()
    _normalize_staged_db(staging_db)
    return events_copied, max_seq, source_head


def _validate_clone_sqlite_db(db_path: Path, *, prefix: bool,
                              through_seq: int | None,
                              events_copied: int, max_seq: int) -> None:
    """校验 staging 克隆产物：schema/索引/外键/事件计数与 prefix 边界。"""
    conn = _connect(db_path, read_only=True)
    if conn is None:
        raise SessionCloneError("克隆产物 session.db 缺失")
    try:
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if version != DB_SCHEMA_VERSION:
            raise SessionCloneError(
                f"克隆产物 schema 版本不匹配：v{version}")
        objects = {str(row[0]) for row in conn.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type IN ('table', 'view')")}
        missing = sorted(_CLONE_REQUIRED_OBJECTS - objects)
        if missing:
            raise SessionCloneError(f"克隆产物 schema 缺少对象：{missing}")
        if prefix:
            indexes = {str(row[0]) for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'")}
            missing_idx = [name for name in _CLONE_REQUIRED_INDEXES
                           if name not in indexes]
            if missing_idx:
                raise SessionCloneError(
                    f"克隆产物 schema 缺少索引：{missing_idx}")
        fk_rows = conn.execute("PRAGMA foreign_key_check").fetchall()
        if fk_rows:
            raise SessionCloneError("克隆产物外键校验失败")
        row = conn.execute(
            "SELECT COUNT(*), COALESCE(MAX(seq), 0) FROM events").fetchone()
        actual_events = int(row[0] or 0)
        actual_max = int(row[1] or 0)
        if actual_events != events_copied or actual_max != max_seq:
            raise SessionCloneError(
                "克隆产物事件计数/边界不一致："
                f"count={actual_events}/{events_copied} "
                f"max_seq={actual_max}/{max_seq}")
        if prefix:
            if through_seq is not None and actual_max > through_seq:
                raise SessionCloneError(
                    f"prefix 产物包含 seq > through_seq：{actual_max}")
            for table in ("session_meta", "session_state", "session_derived"):
                count = int(conn.execute(
                    f"SELECT COUNT(*) FROM {table}").fetchone()[0])
                if count:
                    raise SessionCloneError(
                        f"prefix 产物不得包含 {table} 行（found {count}）")
    finally:
        conn.close()


def _row_to_event(row: sqlite3.Row) -> dict:
    try:
        payload = json.loads(str(row["payload_json"]))
    except (TypeError, ValueError) as exc:
        raise _unsupported(
            f"事件 payload_json 损坏（seq={row['seq']}）") from exc
    if not isinstance(payload, dict):
        raise _unsupported(f"事件 payload 非对象（seq={row['seq']}）")
    return {
        "event_id": str(row["event_id"]),
        "seq": int(row["seq"]),
        "kind": str(row["kind"]),
        "payload": payload,
        "ts": str(row["created_at"] or ""),
    }


def _json_object(raw: Any, *, what: str) -> dict:
    if isinstance(raw, Mapping):
        return dict(raw)
    if raw is None or raw == "":
        return {}
    try:
        data = json.loads(str(raw))
    except (TypeError, ValueError) as exc:
        raise _unsupported(f"{what} JSON 损坏") from exc
    if not isinstance(data, dict):
        raise _unsupported(f"{what} JSON 非对象")
    return data


def _json_any(raw: Any, *, what: str) -> Any:
    if raw is None or raw == "":
        return None
    try:
        return json.loads(str(raw))
    except (TypeError, ValueError) as exc:
        raise _unsupported(f"{what} JSON 损坏") from exc


def _select_meta(conn: sqlite3.Connection, session_id: str
                 ) -> sqlite3.Row | None:
    return conn.execute(
        f"SELECT {', '.join(_META_COLUMNS)} FROM session_meta "
        "WHERE session_id = ?", (session_id,)).fetchone()


def _select_state(conn: sqlite3.Connection,
                  session_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT system_prompt, system_spec_json, checkpoint_json "
        "FROM session_state WHERE session_id = ?",
        (session_id,)).fetchone()


def _select_derived(conn: sqlite3.Connection,
                    session_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT cost_data_json FROM session_derived WHERE session_id = ?",
        (session_id,)).fetchone()


def _has_events(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM events LIMIT 1").fetchone() is not None


def _max_seq(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT MAX(seq) FROM events").fetchone()
    return int(row[0] or 0)


def _event_exists(conn: sqlite3.Connection, event_id: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM events WHERE event_id = ? LIMIT 1",
        (event_id,)).fetchone() is not None


def _last_event(conn: sqlite3.Connection, kind: str, *,
                upto: int | None = None) -> sqlite3.Row | None:
    sql = (f"SELECT {_EVENT_COLUMNS} FROM events WHERE kind = ?")
    params: list[Any] = [kind]
    if upto is not None:
        sql += " AND seq <= ?"
        params.append(int(upto))
    sql += " ORDER BY seq DESC LIMIT 1"
    return conn.execute(sql, params).fetchone()


def _events_after(conn: sqlite3.Connection, seq: int, *,
                  upto: int | None = None) -> list[dict]:
    sql = f"SELECT {_EVENT_COLUMNS} FROM events WHERE seq > ?"
    params: list[Any] = [int(seq)]
    if upto is not None:
        sql += " AND seq <= ?"
        params.append(int(upto))
    sql += " ORDER BY seq ASC"
    return [_row_to_event(r) for r in conn.execute(sql, params)]


def _events_upto(conn: sqlite3.Connection, seq: int) -> list[dict]:
    return [_row_to_event(r) for r in conn.execute(
        f"SELECT {_EVENT_COLUMNS} FROM events WHERE seq <= ? "
        "ORDER BY seq ASC", (int(seq),))]


def _events_le_kinds(conn: sqlite3.Connection, seq: int,
                     kinds: Iterable[str]) -> list[dict]:
    kinds = tuple(kinds)
    if not kinds:
        return []
    marks = ", ".join("?" for _ in kinds)
    sql = (f"SELECT {_EVENT_COLUMNS} FROM events "
           f"WHERE seq <= ? AND kind IN ({marks}) ORDER BY seq ASC")
    params = [int(seq), *kinds]
    return [_row_to_event(r) for r in conn.execute(sql, params)]


def _events_by_ids(conn: sqlite3.Connection,
                   event_ids: Iterable[str]) -> dict[str, dict]:
    wanted = [str(eid) for eid in event_ids if str(eid or "")]
    out: dict[str, dict] = {}
    for start in range(0, len(wanted), _SQL_PARAM_CHUNK):
        chunk = wanted[start:start + _SQL_PARAM_CHUNK]
        marks = ", ".join("?" for _ in chunk)
        for row in conn.execute(
                f"SELECT {_EVENT_COLUMNS} FROM events "
                f"WHERE event_id IN ({marks})", chunk):
            ev = _row_to_event(row)
            out[str(ev["event_id"])] = ev
    return out


# ============================================================
# A 类 cache（session.meta.json）
# ============================================================

def _meta_from_row(row: sqlite3.Row) -> SessionMeta:
    return SessionMeta(
        session_id=str(row["session_id"]),
        role=str(row["role"] or "default"),
        created_at=float(row["created_at"] or 0.0),
        last_active=float(row["last_active"] or 0.0),
        message_count=int(row["message_count"] or 0),
        name=str(row["name"] or ""),
        count_is_estimate=bool(row["count_is_estimate"]),
        agent_kind=str(row["agent_kind"] or "primary"),
        parent_session_id=str(row["parent_session_id"] or ""),
        root_session_id=str(row["root_session_id"] or ""),
        depth=int(row["depth"] or 0),
        agent=str(row["agent"] or ""),
        fork_parent_session_id=str(row["fork_parent_session_id"] or ""),
        fork_root_session_id=str(row["fork_root_session_id"] or ""),
        forked_from_event_id=str(row["forked_from_event_id"] or ""),
        forked_at_seq=int(row["forked_at_seq"] or 0),
        fork_name=str(row["fork_name"] or ""),
    )


def _meta_payload_from_row(row: sqlite3.Row) -> dict:
    return {
        "format": META_FORMAT,
        "schema_version": META_SCHEMA_VERSION,
        **{name: row[name] for name in _META_COLUMNS},
        "count_is_estimate": bool(row["count_is_estimate"]),
    }


def _meta_cache_status(
        conn: sqlite3.Connection | None, meta_path: Path,
        session_id: str) -> tuple[str, str | None, int | None]:
    """A cache 状态：ok/missing/stale/invalid（stale=与 DB 权威不一致）。"""
    if not meta_path.is_file():
        return "missing", None, None
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "invalid", None, None
    if not isinstance(data, dict):
        return "invalid", None, None
    raw_format = data.get("format")
    raw_version = data.get("schema_version")
    meta_format = (str(raw_format) if raw_format is not None else None)
    meta_version = (int(raw_version)
                    if isinstance(raw_version, int)
                    and not isinstance(raw_version, bool) else None)
    if meta_format != META_FORMAT or meta_version != META_SCHEMA_VERSION:
        return "invalid", meta_format, meta_version
    if any(key not in data for key in _META_REQUIRED_KEYS):
        return "invalid", meta_format, meta_version
    if str(data.get("session_id") or "") != str(session_id):
        return "stale", meta_format, meta_version
    if conn is None:
        return "ok", meta_format, meta_version
    try:
        row = _select_meta(conn, str(session_id))
    except sqlite3.Error:
        return "invalid", meta_format, meta_version
    if row is None:
        return "stale", meta_format, meta_version
    for key in _META_COLUMNS:
        want = row[key]
        got = data.get(key)
        if key == "count_is_estimate":
            if bool(got) != bool(want):
                return "stale", meta_format, meta_version
        elif got != want:
            return "stale", meta_format, meta_version
    return "ok", meta_format, meta_version


def _staging_connection(db_path: Path) -> sqlite3.Connection:
    """打开 staging session.db（单文件 DELETE journal；只校验不初始化）。"""
    db_path = Path(db_path)
    if not db_path.is_file():
        raise FileNotFoundError(
            f"staging session.db 缺失：{db_path.parent.name}")
    conn = sqlite3.connect(str(db_path), timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = DELETE")
    _validate_or_init_schema(conn, read_only=True)
    return conn


def _event_write_row(event: EventWrite) -> tuple[Any, ...]:
    payload = dict(event.payload)
    turn = payload.get("turn")
    turn_id = (str(turn.get("event_id") or "")
               if isinstance(turn, Mapping) else "")
    try:
        payload_json = json.dumps(payload, ensure_ascii=False,
                                  default=_json_default)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"事件 payload 不可 JSON 序列化（seq={event.seq}）：{exc}") from exc
    return (int(event.seq), str(event.event_id), str(event.kind),
            payload_json, str(event.ts or ""), turn_id)


def _wal_pending(directory: Path) -> bool:
    for suffix in ("-wal", "-shm"):
        path = directory / (DB_FILENAME + suffix)
        try:
            if path.is_file() and path.stat().st_size > 0:
                return True
        except OSError:
            continue
    return False


def _merge_publish_children(staging_dir: Path, target_dir: Path) -> None:
    """把 staging 目录内容逐项原子搬入既有目标目录（冲突零写入）。"""
    children = sorted(staging_dir.iterdir(), key=lambda p: p.name)
    for child in children:
        if (target_dir / child.name).exists():
            raise FileExistsError(
                f"目标会话产物已存在（拒绝覆盖/合并）：{child.name}")
    moved: list[str] = []
    try:
        for child in children:
            replace_with_retry(child, target_dir / child.name)
            moved.append(child.name)
    except BaseException:
        for name in reversed(moved):
            try:
                replace_with_retry(target_dir / name, staging_dir / name)
            except OSError:
                pass
        raise
    try:
        staging_dir.rmdir()
    except OSError:
        pass


def _meta_from_cache(data: Any, session_id: str) -> SessionMeta | None:
    if not isinstance(data, dict):
        return None
    if data.get("format") != META_FORMAT:
        return None
    if data.get("schema_version") != META_SCHEMA_VERSION:
        return None
    if str(data.get("session_id") or "") != session_id:
        return None
    if any(key not in data for key in _META_REQUIRED_KEYS):
        return None
    try:
        return SessionMeta(
            session_id=session_id,
            role=str(data.get("role") or "default"),
            created_at=float(data.get("created_at") or 0.0),
            last_active=float(data.get("last_active") or 0.0),
            message_count=int(data.get("message_count") or 0),
            name=str(data.get("name") or ""),
            count_is_estimate=bool(data.get("count_is_estimate")),
            agent_kind=str(data.get("agent_kind") or "primary"),
            parent_session_id=str(data.get("parent_session_id") or ""),
            root_session_id=str(data.get("root_session_id") or ""),
            depth=int(data.get("depth") or 0),
            agent=str(data.get("agent") or ""),
            fork_parent_session_id=str(
                data.get("fork_parent_session_id") or ""),
            fork_root_session_id=str(
                data.get("fork_root_session_id") or ""),
            forked_from_event_id=str(
                data.get("forked_from_event_id") or ""),
            forked_at_seq=int(data.get("forked_at_seq") or 0),
            fork_name=str(data.get("fork_name") or ""),
        )
    except (TypeError, ValueError):
        return None


def _read_meta_cache(path: Path, session_id: str) -> SessionMeta | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return _meta_from_cache(data, session_id)


def _write_meta_atomic(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(
        f".{path.name}.{os.getpid()}.{uuid4().hex[:8]}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    replace_with_retry(tmp, path)


def _fork_dict_from_row(row: sqlite3.Row) -> dict:
    fork = {
        "parent_session_id": str(row["fork_parent_session_id"] or ""),
        "root_session_id": str(row["fork_root_session_id"] or ""),
        "from_event_id": str(row["forked_from_event_id"] or ""),
        "from_seq": int(row["forked_at_seq"] or 0),
        "name": str(row["fork_name"] or ""),
    }
    return fork if any(fork.values()) else {}


def _fork_dict_from_meta(meta: SessionMeta) -> dict:
    fork = {
        "parent_session_id": meta.fork_parent_session_id,
        "root_session_id": meta.fork_root_session_id,
        "from_event_id": meta.forked_from_event_id,
        "from_seq": int(meta.forked_at_seq or 0),
        "name": meta.fork_name,
    }
    return fork if any(fork.values()) else {}


def _identity_values(checkpoint: dict | None) -> dict[str, Any]:
    return derive_session_identity(checkpoint or {}).to_dict()


def _fork_values(fork: dict | None) -> dict[str, Any]:
    return derive_session_fork(fork or {}).to_dict()


# ============================================================
# SQLite 事件日志（EventJournalPort 实现）
# ============================================================

class SqliteEventJournal:
    """session.db ``events`` 上的 append-only 事件端口。

    - 写入走 SQLite 事务（``BEGIN IMMEDIATE`` + COMMIT；``synchronous=FULL``），
      批量写入整批回滚/整批可见；
    - 读取只读连接（``mode=ro`` + ``query_only``），不写派生索引；
    - ``ensure_index``/``rebuild_index`` 返回当前索引状态；SQL 索引/视图随
      事件写入事务自动维护；
    - 无 torn tail 概念：事务保证单条事件完整，``normalize_torn_tail``
      只返回无修复报告；``repair_dangling`` 仍按事件内容补工具中断恢复。
    """

    def __init__(self, sessions_dir: Path, session_id: str, *,
                 read_only: bool = False, lease: Any = None,
                 on_commit: Any = None) -> None:
        self.sessions_dir = Path(sessions_dir)
        self.session_id = str(session_id)
        self.db_path = _db_path(self.sessions_dir, self.session_id)
        if lease is not None:
            lease_sid = str(getattr(lease, "session_id", "") or "")
            if lease_sid != self.session_id:
                raise ValueError(
                    "SqliteEventJournal lease 与 session_id 不匹配："
                    f"{lease_sid!r} != {self.session_id!r}")
            if read_only:
                raise ValueError("只读 SqliteEventJournal 不接受写租约")
        self.lease = lease
        self._on_commit = on_commit
        self._read_only = bool(read_only)
        self._lock = threading.RLock()
        self._closed = False
        self._written = False
        self.last_tail_repair: dict = {}
        self._conn: sqlite3.Connection | None = None
        if not self._read_only:
            self._check_lease()
            self._conn = _connect(self.db_path, create=True)

    @property
    def read_only(self) -> bool:
        return self._read_only

    # ---- 连接 / 租约 -------------------------------------------------
    def _check_lease(self) -> None:
        lease = self.lease
        if lease is None:
            return
        if not getattr(lease, "active", False):
            from deeparche.orch.session_lock import SessionLeaseLost
            raise SessionLeaseLost(
                f"会话 {self.session_id} 的写租约已失效（epoch "
                f"{getattr(lease, 'writer_epoch', '?')}）——"
                "拒绝写入；请重新 acquire 并重载最新 events/checkpoint")

    def _ensure_read_conn(self) -> sqlite3.Connection | None:
        if self._conn is None and self._read_only:
            if not self.db_path.is_file():
                return None
            self._conn = _connect(self.db_path, read_only=True)
        return self._conn

    def _close_conn(self) -> None:
        conn = self._conn
        self._conn = None
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    def _refresh_cache(self) -> None:
        callback = self._on_commit
        if callback is None:
            return
        try:
            callback(self.session_id)
        except Exception as exc:  # noqa: BLE001 —— cache 失败不回滚 DB
            warnings.warn(
                f"[sqlite-session] session.meta.json 刷新失败：{exc}",
                RuntimeWarning, stacklevel=2)

    # ---- 写入 ---------------------------------------------------------
    def _event_values(self, event: Any) -> tuple[int, str, str, str, str, str]:
        if hasattr(event, "to_dict"):
            data = event.to_dict()
        elif isinstance(event, Mapping):
            data = dict(event)
        else:
            raise TypeError(
                "事件必须是 ConversationEvent 或可 to_dict 的对象")
        if not isinstance(data, Mapping):
            raise TypeError("事件 to_dict 必须返回对象")
        event_id = str(data.get("event_id") or "")
        kind = str(data.get("kind") or "")
        seq = data.get("seq")
        if not event_id or isinstance(seq, bool) or not isinstance(seq, int) \
                or seq <= 0 or not kind:
            raise ValueError(
                f"非法事件（event_id={event_id!r}, seq={seq!r}, "
                f"kind={kind!r}）")
        payload = data.get("payload") or {}
        if not isinstance(payload, Mapping):
            raise ValueError(f"事件 payload 非对象（seq={seq}）")
        turn = payload.get("turn")
        turn_id = ""
        if isinstance(turn, Mapping):
            turn_id = str(turn.get("event_id") or "")
        try:
            payload_json = json.dumps(dict(payload), ensure_ascii=False,
                                      default=_json_default)
        except (TypeError, ValueError) as exc:
            raise EventJournalError(
                f"事件 payload 不可 JSON 序列化（seq={seq}）：{exc}") from exc
        return (int(seq), event_id, kind, payload_json,
                str(data.get("ts") or ""), turn_id)

    def _write_events(self, events: list[Any]) -> None:
        if self._read_only:
            raise EventJournalError("只读 SqliteEventJournal 不可写")
        if self._closed:
            raise EventJournalError("SqliteEventJournal 已关闭")
        self._check_lease()
        rows = [self._event_values(ev) for ev in events]
        if not rows:
            return
        conn = self._conn
        assert conn is not None
        with self._lock:
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.executemany(
                    "INSERT INTO events "
                    "(seq, event_id, kind, payload_json, created_at, turn_id) "
                    "VALUES (?, ?, ?, ?, ?, ?)", rows)
                conn.execute(
                    "UPDATE session_meta SET last_active = ? "
                    "WHERE session_id = ?", (time.time(), self.session_id))
                conn.execute("COMMIT")
            except sqlite3.Error as exc:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise EventJournalError(
                    f"session.db 事件写入失败（{self.session_id}）：{exc}"
                ) from exc
        self._written = True
        self._refresh_cache()

    def append(self, event: Any, *, critical: bool | None = None) -> None:
        del critical                       # SQLite 提交即 durable（FULL）
        self._write_events([event])

    def append_many(self, events: list, *,
                    critical: bool | None = None) -> None:
        del critical
        self._write_events(list(events or []))

    def flush(self) -> None:
        if self._closed or self._read_only:
            return
        self._check_lease()
        # autocommit + synchronous=FULL：已 COMMIT 的事件已 durable。
        if self._conn is not None:
            with self._lock:
                try:
                    self._conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
                except sqlite3.Error:
                    pass

    def close(self) -> None:
        if self._closed:
            return
        try:
            self.flush()
        finally:
            self._closed = True
            with self._lock:
                self._close_conn()

    def sync_existing(self, events: list[dict]) -> None:
        """把内存已有事件补齐到 DB（只补 seq > 当前 max）。"""
        if self._read_only:
            raise EventJournalError("只读 SqliteEventJournal 不可 sync_existing")
        if self._written:
            raise RuntimeError(
                "SqliteEventJournal 已开始写入，不能 sync_existing")
        self._check_lease()
        latest = self.latest_seq()
        max_seq = int(latest) if latest is not None else 0
        missing = [ev for ev in (events or [])
                   if int(ev.get("seq") or 0) > max_seq]
        if missing:
            self._write_events(missing)

    # ---- 恢复 / 索引 ---------------------------------------------------
    def normalize_torn_tail(self) -> dict:
        """SQLite 事务保证无 torn tail；返回无修复报告（审计兼容）。"""
        if self._read_only:
            raise EventJournalError(
                "只读 SqliteEventJournal 不可 normalize_torn_tail")
        self._check_lease()
        report = {
            "repaired": False,
            "bytes_added": 0,
            "bytes_removed": 0,
            "tail_lines_removed": 0,
            "reason": "",
            "path": str(self.db_path),
        }
        self.last_tail_repair = report
        return report

    def repair_dangling(self,
                        events: Iterable[dict] | None = None) -> list[dict]:
        """按事件内容补齐中断的工具调用（与 File 后端同语义）。"""
        if self._read_only:
            raise EventJournalError("只读 SqliteEventJournal 不可 repair_dangling")
        self._check_lease()
        if self._written:
            raise RuntimeError(
                "SqliteEventJournal 已开始写入，不能 repair_dangling")
        self.normalize_torn_tail()
        stream = self.iter_events() if events is None else events
        pending: dict[str, str] = {}
        open_tools: dict[str, dict] = {}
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
                uid = str(payload.get("call_uid") or "")
                if uid:
                    open_tools[uid] = dict(payload)
            elif kind == "sys_tool_end":
                open_tools.pop(str(payload.get("call_uid") or ""), None)

        seq = max_seq + 1
        extra: list[dict] = []
        for _uid, payload in open_tools.items():
            extra.append({
                "event_id": f"evt-{seq:06d}-{uuid4().hex[:8]}",
                "seq": seq,
                "kind": "sys_tool_end",
                "payload": {
                    **payload, "status": "unknown", "outcome": "unknown",
                    "error_code": "E_INTERRUPTED",
                },
                "ts": _now_ts(),
            })
            seq += 1
        if pending:
            extra.append({
                "event_id": f"evt-{seq:06d}-{uuid4().hex[:8]}",
                "seq": seq,
                "kind": "sys_recovery",
                "payload": {
                    "reason": "missing_tool_result",
                    "turn": {
                        "role": "tool",
                        "parts": [{
                            "type": "tool_result",
                            "tool_call_id": cid,
                            "tool_name": name,
                            "tool_result": (
                                "工具调用在进程中断时未返回（interrupted）"),
                        } for cid, name in pending.items()],
                    },
                },
                "ts": _now_ts(),
            })
        if not extra:
            return []
        from deeparche.core.context import ConversationEvent
        self.append_many(
            [ConversationEvent.from_dict(e) for e in extra], critical=True)
        return extra

    def _index_state(self) -> dict:
        conn = self._ensure_read_conn()
        if conn is None:
            return {"version": DB_SCHEMA_VERSION, "count": 0, "last_seq": 0}
        with self._lock:
            row = conn.execute(
                "SELECT COUNT(*), MAX(seq) FROM events").fetchone()
        return {
            "version": DB_SCHEMA_VERSION,
            "count": int(row[0] or 0),
            "last_seq": int(row[1] or 0),
        }

    def ensure_index(self) -> dict:
        if not self._read_only and self._conn is not None:
            with self._lock:
                _ensure_derived_indexes(self._conn)
        return self._index_state()

    def rebuild_index(self) -> dict:
        """重建 D 类派生索引（从 events 唯一真源；不新建内容表）。"""
        if self._read_only:
            raise EventJournalError("只读 SqliteEventJournal 不可 rebuild_index")
        self._check_lease()
        with self._lock:
            conn = self._conn
            if conn is None:
                raise EventJournalError("journal 已关闭，不能 rebuild_index")
            conn.execute("BEGIN IMMEDIATE")
            try:
                for name, _sql in _DERIVED_INDEX_SQL:
                    conn.execute(f"DROP INDEX IF EXISTS {name}")
                for _name, sql in _DERIVED_INDEX_SQL:
                    conn.execute(sql)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        return self._index_state()

    # ---- 读取 ---------------------------------------------------------
    def iter_events(self, *, torn: list[int] | None = None
                    ) -> Iterator[dict]:
        conn = self._ensure_read_conn()
        if conn is None:
            return
        with self._lock:
            cursor = conn.execute(
                f"SELECT {_EVENT_COLUMNS} FROM events ORDER BY seq ASC")
            try:
                for row in cursor:
                    yield _row_to_event(row)
            finally:
                cursor.close()
        if torn is not None and torn:
            torn[0] = 0

    def iter_events_by_kinds(self, kinds: Iterable[str], *,
                             after_seq: int = 0,
                             upto_seq: int | None = None):
        """按 kind 集合读取事件（seq 升序；走 idx_events_kind_seq 索引）。

        `after_seq` 为开区间下界（seq > after_seq）；`upto_seq` 为闭区间
        上界（seq <= upto_seq）。只读路径，不写 schema/索引。
        """
        wanted = tuple(dict.fromkeys(
            str(kind) for kind in kinds if str(kind or "")))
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
        if len(wanted) > 1:
            # 多 kind 时每个 kind 走 idx_events_kind_seq 顺序范围扫描，再按 seq
            # 归并；避免 SQLite 对含大 payload 的整行做 TEMP B-TREE 排序。
            import heapq

            def _iter_one(kind: str):
                conn = self._ensure_read_conn()
                if conn is None:
                    return
                sql = (f"SELECT {_EVENT_COLUMNS} FROM events "
                       "WHERE kind = ? AND seq > ?")
                params: list[Any] = [kind, int(after_seq)]
                if upto_seq is not None:
                    sql += " AND seq <= ?"
                    params.append(int(upto_seq))
                sql += " ORDER BY seq ASC"
                with self._lock:
                    cursor = conn.execute(sql, params)
                    try:
                        for row in cursor:
                            yield _row_to_event(row)
                    finally:
                        cursor.close()

            gens = [_iter_one(kind) for kind in wanted]
            try:
                for ev in heapq.merge(
                        *gens,
                        key=lambda item: int(item.get("seq") or 0)):
                    yield ev
            finally:
                for gen in gens:
                    try:
                        gen.close()
                    except Exception:                   # noqa: BLE001
                        pass
            return
        conn = self._ensure_read_conn()
        if conn is None:
            return
        sql = (f"SELECT {_EVENT_COLUMNS} FROM events "
               "WHERE kind = ? AND seq > ?")
        params: list[Any] = [wanted[0], int(after_seq)]
        if upto_seq is not None:
            sql += " AND seq <= ?"
            params.append(int(upto_seq))
        sql += " ORDER BY seq ASC"
        with self._lock:
            cursor = conn.execute(sql, params)
            try:
                for row in cursor:
                    yield _row_to_event(row)
            finally:
                cursor.close()

    def count_events_by_kinds(
            self, kinds: Iterable[str], *, after_seq: int = 0,
            upto_seq: int | None = None,
            payload_field: str | None = None,
            payload_values: Iterable[Any] | None = None) -> int:
        """按 kind 计数（SQLite 走 idx_events_kind_seq；可选 payload 过滤）。

        与 `iter_events_by_kinds` 同一边界：`after_seq < seq <= upto_seq`。
        可选 `payload_field`（payload 内点分路径）/`payload_values` 用
        `json_extract` 过滤；只返回计数，不读取事件行/不构造事件列表。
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
        wanted = tuple(dict.fromkeys(
            str(kind) for kind in kinds if str(kind or "")))
        if not wanted:
            return 0
        if upto_seq is not None and upto_seq <= after_seq:
            return 0
        if field is not None and not values:
            return 0
        conn = self._ensure_read_conn()
        if conn is None:
            return 0
        marks = ", ".join("?" for _ in wanted)
        sql = (f"SELECT COUNT(*) FROM events "
               f"WHERE kind IN ({marks}) AND seq > ?")
        params: list[Any] = [*wanted, int(after_seq)]
        if upto_seq is not None:
            sql += " AND seq <= ?"
            params.append(int(upto_seq))
        if field is not None:
            value_marks = ", ".join("?" for _ in values)
            sql += (f" AND json_extract(payload_json, ?) "
                    f"IN ({value_marks})")
            params.append("$." + field)
            params.extend(values)
        with self._lock:
            row = conn.execute(sql, params).fetchone()
        return int(row[0] or 0) if row is not None else 0

    def page_user_turn_targets_before(
            self, *, before_seq: int, limit: int,
            after_seq: int = 0) -> list[dict]:
        """按 D 类目标派生索引取 user turn 候选页（seq 降序）。

        走 `idx_events_user_target_seq`（部分表达式索引），仅扫描匹配的
        user turn 条目并按 seq 反向范围取 limit 行；不扫 events 全表、
        不解析非 user turn payload。索引缺失 ⇒ fail-visible（可 rebuild_index）。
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
        conn = self._ensure_read_conn()
        if conn is None:
            return []
        with self._lock:
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master "
                "WHERE type = 'index' AND name = ?",
                (_USER_TARGET_INDEX,)).fetchone()
            if exists is None:
                raise _unsupported(
                    f"session.db 缺少派生索引 {_USER_TARGET_INDEX}"
                    "（可写打开或 rebuild_index 重建）")
            rows = conn.execute(
                f"SELECT {_EVENT_COLUMNS} FROM events "
                f"INDEXED BY {_USER_TARGET_INDEX} "
                "WHERE kind IN ('turn', 'sys_recovery') "
                "AND json_extract(payload_json, '$.turn.role') = 'user' "
                "AND seq > ? AND seq < ? "
                "ORDER BY seq DESC LIMIT ?",
                (int(after_seq), int(before_seq), limit)).fetchall()
        return [_row_to_event(row) for row in rows]

    def seqs_by_ids(self, event_ids: Iterable[str]) -> dict[str, int]:
        """批量解析 event_id → seq（event_id UNIQUE 索引；不读 payload_json）。"""
        wanted = sorted({str(eid) for eid in event_ids if str(eid or "")})
        if not wanted:
            return {}
        conn = self._ensure_read_conn()
        if conn is None:
            return {}
        out: dict[str, int] = {}
        with self._lock:
            for start in range(0, len(wanted), _SQL_PARAM_CHUNK):
                chunk = wanted[start:start + _SQL_PARAM_CHUNK]
                marks = ", ".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT event_id, seq FROM events "
                    f"WHERE event_id IN ({marks})", chunk).fetchall()
                for row in rows:
                    out[str(row["event_id"])] = int(row["seq"])
        return out

    def earliest_seq(self) -> int | None:
        conn = self._ensure_read_conn()
        if conn is None:
            return None
        with self._lock:
            row = conn.execute("SELECT MIN(seq) FROM events").fetchone()
        return int(row[0]) if row and row[0] is not None else None

    def latest_seq(self) -> int | None:
        conn = self._ensure_read_conn()
        if conn is None:
            return None
        with self._lock:
            row = conn.execute("SELECT MAX(seq) FROM events").fetchone()
        return int(row[0]) if row and row[0] is not None else None

    def latest_seq_of_kind(self, kind: str) -> int | None:
        if not isinstance(kind, str) or not kind:
            raise ValueError("kind 不能为空")
        conn = self._ensure_read_conn()
        if conn is None:
            return None
        with self._lock:
            row = conn.execute(
                "SELECT seq FROM events WHERE kind = ? "
                "ORDER BY seq DESC LIMIT 1", (kind,)).fetchone()
        return int(row[0]) if row and row[0] is not None else None

    def latest_event_ts(self) -> str | None:
        conn = self._ensure_read_conn()
        if conn is None:
            return None
        with self._lock:
            row = conn.execute(
                "SELECT created_at FROM events ORDER BY seq DESC LIMIT 1"
            ).fetchone()
        if row is None or row[0] in (None, ""):
            return None
        return str(row[0])

    def page_before(self, seq: int,
                    limit: int = DEFAULT_PAGE_LIMIT) -> EventPage:
        limit = validate_page_limit(limit)
        if isinstance(seq, bool) or not isinstance(seq, int) or seq < 0:
            raise ValueError(f"非法 page seq={seq!r}")
        conn = self._ensure_read_conn()
        if conn is None:
            return EventPage((), 0, 0, False, False)
        with self._lock:
            rows = conn.execute(
                f"SELECT {_EVENT_COLUMNS} FROM events WHERE seq < ? "
                "ORDER BY seq DESC LIMIT ?", (int(seq), limit)).fetchall()
            rows.reverse()
            events = [_row_to_event(r) for r in rows]
            has_before = False
            if events:
                has_before = conn.execute(
                    "SELECT 1 FROM events WHERE seq < ? LIMIT 1",
                    (int(events[0]["seq"]),)).fetchone() is not None
            has_after = conn.execute(
                "SELECT 1 FROM events WHERE seq >= ? LIMIT 1",
                (int(seq),)).fetchone() is not None
        if not events:
            return EventPage((), 0, 0, has_before, has_after)
        return EventPage(tuple(events), int(events[0]["seq"]),
                         int(events[-1]["seq"]), has_before, has_after)

    def page_after(self, seq: int,
                   limit: int = DEFAULT_PAGE_LIMIT) -> EventPage:
        limit = validate_page_limit(limit)
        if isinstance(seq, bool) or not isinstance(seq, int) or seq < 0:
            raise ValueError(f"非法 page seq={seq!r}")
        conn = self._ensure_read_conn()
        if conn is None:
            return EventPage((), 0, 0, False, False)
        with self._lock:
            rows = conn.execute(
                f"SELECT {_EVENT_COLUMNS} FROM events WHERE seq > ? "
                "ORDER BY seq ASC LIMIT ?", (int(seq), limit)).fetchall()
            events = [_row_to_event(r) for r in rows]
            has_before = conn.execute(
                "SELECT 1 FROM events WHERE seq <= ? LIMIT 1",
                (int(seq),)).fetchone() is not None
            has_after = False
            if events:
                has_after = conn.execute(
                    "SELECT 1 FROM events WHERE seq > ? LIMIT 1",
                    (int(events[-1]["seq"]),)).fetchone() is not None
        if not events:
            return EventPage((), 0, 0, has_before, has_after)
        return EventPage(tuple(events), int(events[0]["seq"]),
                         int(events[-1]["seq"]), has_before, has_after)

    def get_event(self, event_id: str) -> dict:
        if not event_id:
            raise EventNotFoundError("event_id 不能为空")
        conn = self._ensure_read_conn()
        if conn is None:
            raise EventNotFoundError(f"event_id 不存在: {event_id}")
        with self._lock:
            row = conn.execute(
                f"SELECT {_EVENT_COLUMNS} FROM events WHERE event_id = ?",
                (str(event_id),)).fetchone()
        if row is None:
            raise EventNotFoundError(f"event_id 不存在: {event_id}")
        return _row_to_event(row)


def _now_ts() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _json_default(value: Any) -> Any:
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, (list, tuple)):
        return list(value)
    raise TypeError(f"不可序列化类型：{type(value).__name__}")


def _delete_oserror_reason(exc: OSError) -> str:
    """把删除失败 OSError 归一为稳定理由（busy / missing / io-error）。"""
    if isinstance(exc, FileNotFoundError):
        return "missing"
    winerror = getattr(exc, "winerror", None)
    if winerror in (5, 32):
        return "busy"
    if getattr(exc, "errno", None) in (errno.EACCES, errno.EPERM, errno.EBUSY):
        return "busy"
    return "io-error"


# ============================================================
# SessionStore（SQLite 后端）
# ============================================================

class SqliteSessionStore:
    """每会话 SQLite 内容真源 + A 类 meta cache 的存储后端。

    端口与 FileSessionStore 相同（``SessionStore``）；生命周期/发现/租约
    语义一致，物理格式为 backend-local：

    ``<sessions_dir>/<sid>/session.meta.json``（A cache）
    ``<sessions_dir>/<sid>/session.db``（B/C/D 权威）
    ``<sessions_dir>/<sid>/attachments/**``（E 类）
    """

    def __init__(self, sessions_dir: Path, *,
                 extra_entries: Callable[
                     [Path, str], "list[tuple[str, Path]]"] | None = None
                 ) -> None:
        """初始化 SQLite 会话存储。

        `extra_entries` 与 FileSessionStore 同一依赖倒置契约：平台不解释
        条目语义，只把 `(rel, path)` 纳入该会话的产物集合，随复制/移动/
        删除一起走（产品经 `make_session_store` 注入旁路产物名册）。
        """
        self.sessions_dir = Path(sessions_dir)
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        self._extra_entries = extra_entries
        self._reserved: set[str] = set()
        self._reserve_lock = threading.Lock()
        self._index_locks: dict[str, threading.RLock] = {}
        self._index_locks_guard = threading.Lock()
        self._writer_leases: dict[str, Any] = {}
        self._writer_owners: dict[str, str] = {}
        self._writer_leases_lock = threading.Lock()

    # ---- 路径 / 占用 / 租约 ------------------------------------------
    @staticmethod
    def _safe_id(session_id: str) -> str:
        return _safe_id(session_id)

    def _session_dir(self, session_id: str) -> Path:
        return _session_dir(self.sessions_dir, session_id)

    def _db_path(self, session_id: str) -> Path:
        return _db_path(self.sessions_dir, session_id)

    def _session_exists(self, session_id: str) -> bool:
        return self._db_path(session_id).is_file()

    def _raise_if_legacy(self, session_id: str) -> None:
        """旧 0.50.10 File 会话 fail-visible（不自动迁移/兼容读取）。"""
        if self._db_path(session_id).is_file():
            return
        directory = self._session_dir(session_id)
        if directory.is_dir() and _is_legacy_session_dir(directory):
            raise _legacy_error([str(session_id)])

    def reserve_sid(self, session_id: str) -> bool:
        sid = str(session_id or "")
        with self._reserve_lock:
            if sid in self._reserved or self._session_exists(sid):
                return False
            self._reserved.add(sid)
            return True

    def acquire_writer(self, session_id: str, owner_id: str) -> Any:
        from deeparche.orch.session_lock import (
            SessionLease, SessionOwnerBusy, require_writer_owner)
        sid = str(session_id or "")
        if not sid:
            raise ValueError("session_id 不能为空")
        owner = require_writer_owner(owner_id)
        with self._writer_leases_lock:
            existing = self._writer_leases.get(sid)
            if existing is not None and getattr(existing, "active", False):
                held_owner = self._writer_owners.get(sid)
                if held_owner == owner:
                    return existing
                raise SessionOwnerBusy(
                    sid, owner, held_owner if held_owner is not None else "<unknown>")
            if existing is not None:
                self._writer_leases.pop(sid, None)
                self._writer_owners.pop(sid, None)
            lease = SessionLease.acquire(self.sessions_dir, sid)
            self._writer_leases[sid] = lease
            self._writer_owners[sid] = owner
            return lease

    def release_writer(self, session_id: str, owner_id: str) -> None:
        from deeparche.orch.session_lock import (
            WriterOwnerMismatch, require_writer_owner)
        sid = str(session_id or "")
        if not sid:
            raise ValueError("session_id 不能为空")
        owner = require_writer_owner(owner_id)
        with self._writer_leases_lock:
            lease = self._writer_leases.get(sid)
            held_owner = self._writer_owners.get(sid)
            if lease is None or not getattr(lease, "active", False):
                self._writer_leases.pop(sid, None)
                self._writer_owners.pop(sid, None)
                return
            if held_owner != owner:
                raise WriterOwnerMismatch(
                    sid, owner, held_owner if held_owner is not None else "<unknown>")
            self._writer_leases.pop(sid, None)
            self._writer_owners.pop(sid, None)
        lease.release()

    def writer_lease(self, session_id: str) -> Any:
        sid = str(session_id or "")
        with self._writer_leases_lock:
            lease = self._writer_leases.get(sid)
            owner = self._writer_owners.get(sid)
        if (lease is not None and owner is not None
                and getattr(lease, "active", False)):
            return lease
        return None

    def close(self) -> None:
        with self._writer_leases_lock:
            leases = list(self._writer_leases.values())
            self._writer_leases.clear()
            self._writer_owners.clear()
        for lease in leases:
            try:
                lease.release()
            except Exception as exc:  # noqa: BLE001 —— 关闭不掩盖首个错误
                warnings.warn(
                    f"[session-lock] 释放租约失败：{exc}",
                    RuntimeWarning, stacklevel=2)

    def _index_lock_for(self, session_id: str) -> threading.RLock:
        key = str(session_id)
        with self._index_locks_guard:
            lock = self._index_locks.get(key)
            if lock is None:
                lock = threading.RLock()
                self._index_locks[key] = lock
            return lock

    # ---- 事件端口 -----------------------------------------------------
    def open_journal(self, session_id: str, *, read_only: bool = False,
                     lease: Any = None) -> SqliteEventJournal:
        """返回该会话在 session.db.events 上的事件端口。

        可写打开同时按 DB 权威刷新 A cache（open 的 cache 修复入口）；
        只读打开不写盘。旧 0.50.10 File 目录 fail-visible（不建新 DB）。
        """
        self._raise_if_legacy(str(session_id))
        journal = SqliteEventJournal(
            self.sessions_dir, session_id, read_only=read_only,
            lease=lease, on_commit=self._refresh_meta_cache)
        if not read_only:
            self._refresh_meta_cache(str(session_id))
        return journal

    # ---- A cache 刷新 -------------------------------------------------
    def _refresh_meta_cache(self, session_id: str) -> None:
        try:
            db_path = self._db_path(session_id)
            if not db_path.is_file():
                return
            conn = _connect(db_path, read_only=True)
            if conn is None:
                return
            try:
                row = _select_meta(conn, str(session_id))
            finally:
                conn.close()
            if row is None:
                return
            _write_meta_atomic(_meta_path(self.sessions_dir, session_id),
                               _meta_payload_from_row(row))
        except Exception as exc:  # noqa: BLE001 —— cache 是派生，不阻断 DB
            warnings.warn(
                f"[sqlite-session] session.meta.json 刷新失败"
                f"（{session_id}）：{exc}", RuntimeWarning, stacklevel=2)

    # ---- 公开存储能力（PLAN-000453 Phase 1） -------------------------
    def validate_session_id(self, session_id: str) -> str:
        return validate_session_id(session_id)

    def session_layout(self, session_id: str) -> SessionLayout:
        sid = validate_session_id(session_id)
        directory = self._session_dir(sid)
        db_path = directory / DB_FILENAME
        return SessionLayout(
            session_dir=directory,
            attachments_dir=directory / ATTACHMENTS_DIRNAME,
            native=db_path.is_file(),
            legacy_file=(not db_path.is_file()
                         and _is_legacy_session_dir(directory)),
            exists=directory.exists())

    def inspect_session_storage(
            self, session_id: str) -> SessionStorageInspection:
        sid = validate_session_id(session_id)
        directory = self._session_dir(sid)
        db_path = directory / DB_FILENAME
        meta_path = directory / META_FILENAME
        if db_path.is_file():
            try:
                conn = sqlite3.connect(
                    db_path.resolve().as_uri() + "?mode=ro", uri=True,
                    timeout=5.0)
                conn.row_factory = sqlite3.Row
                try:
                    user_version = int(conn.execute(
                        "PRAGMA user_version").fetchone()[0] or 0)
                    state, fmt, ver = _meta_cache_status(
                        conn, meta_path, sid)
                finally:
                    conn.close()
            except sqlite3.Error as exc:
                raise SessionIndexUnsupported(
                    f"session.db 不可读（{sid}）：{exc}") from exc
            return SessionStorageInspection(
                backend="sqlite", db_schema_version=user_version,
                meta_format=fmt, meta_schema_version=ver,
                meta_cache=state, wal_pending=_wal_pending(directory),
                user_version=user_version)
        state, fmt, ver = _meta_cache_status(None, meta_path, sid)
        backend = ("legacy" if _is_legacy_session_dir(directory)
                   else "missing")
        return SessionStorageInspection(
            backend=backend, db_schema_version=None, meta_format=fmt,
            meta_schema_version=ver, meta_cache=state, wal_pending=False,
            user_version=None)

    def validate_session_storage(
            self, session_id: str, *,
            expected_id: str | None = None) -> SessionStorageInspection:
        sid = validate_session_id(session_id)
        db_path = self._db_path(sid)
        if not db_path.is_file():
            self._raise_if_legacy(sid)
            raise FileNotFoundError(f"会话不存在：{sid}")
        conn = _connect(db_path, read_only=True)
        if conn is None:
            raise FileNotFoundError(f"会话不存在：{sid}")
        try:
            objects = {str(row[0]) for row in conn.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type IN ('table', 'view')")}
            missing = sorted(_CLONE_REQUIRED_OBJECTS - objects)
            if missing:
                raise SessionCloneError(
                    f"session.db schema 缺少对象：{missing}")
            indexes = {str(row[0]) for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'")}
            missing_idx = [name for name in _CLONE_REQUIRED_INDEXES
                           if name not in indexes]
            if missing_idx:
                raise SessionCloneError(
                    f"session.db schema 缺少索引：{missing_idx}")
            if conn.execute("PRAGMA foreign_key_check").fetchall():
                raise SessionCloneError("session.db 外键校验失败")
            if expected_id is not None:
                row = _select_meta(conn, str(expected_id))
                if row is None:
                    raise SessionCloneError(
                        f"session_meta 缺少目标行：{expected_id}")
        finally:
            conn.close()
        return self.inspect_session_storage(sid)

    def repair_meta_cache(self, session_id: str) -> bool:
        sid = validate_session_id(session_id)
        db_path = self._db_path(sid)
        if not db_path.is_file():
            self._raise_if_legacy(sid)
            raise FileNotFoundError(f"会话不存在：{sid}")
        meta_path = _meta_path(self.sessions_dir, sid)
        conn = _connect(db_path, read_only=True)
        if conn is None:
            raise FileNotFoundError(f"会话不存在：{sid}")
        try:
            row = _select_meta(conn, sid)
            state, _fmt, _ver = _meta_cache_status(conn, meta_path, sid)
        finally:
            conn.close()
        if row is None or state == "ok":
            return False
        _write_meta_atomic(meta_path, _meta_payload_from_row(row))
        return True

    def write_session_snapshot(self, session_id: str,
                               snapshot: SessionSnapshot) -> None:
        sid = validate_session_id(session_id)
        snap = _require_session_snapshot(snapshot)
        if snap.meta.session_id != sid:
            raise ValueError(
                f"snapshot.session_id 不匹配：{snap.meta.session_id!r} != "
                f"{sid!r}")
        meta = snap.meta
        self._raise_if_legacy(sid)
        with self._index_lock_for(sid):
            conn = _connect(self._db_path(sid), create=True)
            assert conn is not None
            try:
                conn.execute("BEGIN IMMEDIATE")
                values = meta.to_dict()
                self._upsert_meta(
                    conn, sid, name=str(meta.name or ""),
                    role=str(meta.role or "default"),
                    created=float(meta.created_at or 0.0),
                    last_active=float(meta.last_active or 0.0),
                    message_count=max(0, int(meta.message_count or 0)),
                    count_is_estimate=bool(meta.count_is_estimate),
                    identity=values, fork_values=values)
                conn.execute(
                    "INSERT INTO session_state "
                    "(session_id, system_prompt, system_spec_json, "
                    " checkpoint_json) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(session_id) DO UPDATE SET "
                    "system_prompt = excluded.system_prompt, "
                    "system_spec_json = excluded.system_spec_json, "
                    "checkpoint_json = excluded.checkpoint_json",
                    (sid, str(snap.state.system_prompt or ""),
                     (json.dumps(snap.state.system_spec, ensure_ascii=False)
                      if snap.state.system_spec is not None else None),
                     json.dumps(dict(snap.state.checkpoint or {}),
                                ensure_ascii=False)))
                conn.execute(
                    "INSERT INTO session_derived "
                    "(session_id, cost_data_json) VALUES (?, ?) "
                    "ON CONFLICT(session_id) DO UPDATE SET "
                    "cost_data_json = excluded.cost_data_json",
                    (sid, json.dumps(dict(snap.derived.cost_data or {}),
                                     ensure_ascii=False)))
                conn.execute("COMMIT")
            except BaseException:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()
            self._refresh_meta_cache(sid)

    def update_session_meta(
            self, session_id: str, *, name: Any = UNSET, role: Any = UNSET,
            last_active: Any = UNSET, message_count: Any = UNSET,
            count_is_estimate: Any = UNSET) -> None:
        sid = validate_session_id(session_id)
        _validate_meta_update_values(
            name=name, role=role, last_active=last_active,
            message_count=message_count,
            count_is_estimate=count_is_estimate)
        self._raise_if_legacy(sid)
        with self._index_lock_for(sid):
            db_path = self._db_path(sid)
            if not db_path.is_file():
                raise FileNotFoundError(f"会话不存在：{sid}")
            conn = _connect(db_path)
            assert conn is not None
            try:
                conn.execute("BEGIN IMMEDIATE")
                sets: list[str] = []
                params: list[Any] = []
                if name is not UNSET:
                    sets.append("name = ?")
                    params.append(str(name))
                if role is not UNSET:
                    sets.append("role = ?")
                    params.append(str(role or "default"))
                if last_active is not UNSET:
                    sets.append("last_active = ?")
                    params.append(float(last_active))
                if message_count is not UNSET:
                    sets.append("message_count = ?")
                    params.append(int(message_count))
                if count_is_estimate is not UNSET:
                    sets.append("count_is_estimate = ?")
                    params.append(int(bool(count_is_estimate)))
                if sets:
                    cur = conn.execute(
                        "UPDATE session_meta SET "
                        + ", ".join(sets)
                        + " WHERE session_id = ?", [*params, sid])
                    if cur.rowcount == 0:
                        conn.execute("ROLLBACK")
                        raise SessionIndexUnsupported(
                            f"session_meta 缺少目标行：{sid}")
                elif _select_meta(conn, sid) is None:
                    conn.execute("ROLLBACK")
                    raise SessionIndexUnsupported(
                        f"session_meta 缺少目标行：{sid}")
                conn.execute("COMMIT")
            except BaseException:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()
            self._refresh_meta_cache(sid)

    def read_staged_snapshot(self, staging_id: str, *,
                             source_id: str) -> SessionSnapshot:
        sid = validate_session_id(staging_id)
        src = validate_session_id(source_id)
        db_path = self._db_path(sid)
        if not db_path.is_file():
            raise FileNotFoundError(f"staging 会话不存在：{sid}")
        conn = _connect(db_path, read_only=True)
        if conn is None:
            raise FileNotFoundError(f"staging 会话不存在：{sid}")
        try:
            row = _select_meta(conn, src)
            state = _select_state(conn, src)
            derived = _select_derived(conn, src)
        finally:
            conn.close()
        if row is None:
            return SessionSnapshot(
                meta=SessionMetaWrite(
                    session_id=src, message_count=0,
                    count_is_estimate=True))
        spec = (_json_any(state["system_spec_json"], what="system_spec")
                if state is not None else None)
        if spec is not None and not isinstance(spec, dict):
            raise SessionIndexUnsupported(
                f"staging system_spec 非对象：{sid}")
        checkpoint = (_json_object(state["checkpoint_json"],
                                   what="checkpoint")
                      if state is not None else {})
        cost = (_json_object(derived["cost_data_json"], what="cost_data")
                if derived is not None else {})
        meta = SessionMetaWrite(
            session_id=str(row["session_id"]),
            name=str(row["name"] or ""),
            role=str(row["role"] or "default"),
            agent_kind=str(row["agent_kind"] or "primary"),
            parent_session_id=str(row["parent_session_id"] or ""),
            root_session_id=str(row["root_session_id"] or ""),
            depth=int(row["depth"] or 0),
            agent=str(row["agent"] or ""),
            fork_parent_session_id=str(
                row["fork_parent_session_id"] or ""),
            fork_root_session_id=str(row["fork_root_session_id"] or ""),
            forked_from_event_id=str(row["forked_from_event_id"] or ""),
            forked_at_seq=int(row["forked_at_seq"] or 0),
            fork_name=str(row["fork_name"] or ""),
            created_at=float(row["created_at"] or 0.0),
            last_active=float(row["last_active"] or 0.0),
            message_count=int(row["message_count"] or 0),
            count_is_estimate=bool(row["count_is_estimate"]))
        return SessionSnapshot(
            meta=meta,
            state=SessionStateWrite(
                system_prompt=(str(state["system_prompt"] or "")
                               if state is not None else ""),
                system_spec=spec, checkpoint=checkpoint),
            derived=SessionDerivedWrite(cost_data=cost))

    def rewrite_staged_session(
            self, staging_id: str, *, target_id: str,
            snapshot: SessionSnapshot,
            event_transform: EventTransform | None = None,
            append_events: Sequence[EventWrite] = ()) -> None:
        sid = validate_session_id(staging_id)
        tgt = validate_session_id(target_id)
        if sid == tgt:
            raise ValueError(f"staging 与目标 session_id 不能相同：{sid!r}")
        snap = _normalize_snapshot_target(
            snapshot, target_id=tgt, default_now=True)
        transform = _event_transform_validated(event_transform)
        events = list(append_events or ())
        db_path = self._db_path(sid)
        conn = _staging_connection(db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute("DELETE FROM session_state")
                conn.execute("DELETE FROM session_derived")
                conn.execute("DELETE FROM session_meta")
                values = snap.meta.to_dict()
                self._upsert_meta(
                    conn, tgt, name=str(snap.meta.name or ""),
                    role=str(snap.meta.role or "default"),
                    created=float(snap.meta.created_at or 0.0),
                    last_active=float(snap.meta.last_active or 0.0),
                    message_count=max(0, int(snap.meta.message_count or 0)),
                    count_is_estimate=bool(snap.meta.count_is_estimate),
                    identity=values, fork_values=values)
                conn.execute(
                    "INSERT INTO session_state "
                    "(session_id, system_prompt, system_spec_json, "
                    " checkpoint_json) VALUES (?, ?, ?, ?)",
                    (tgt, str(snap.state.system_prompt or ""),
                     (json.dumps(snap.state.system_spec, ensure_ascii=False)
                      if snap.state.system_spec is not None else None),
                     json.dumps(dict(snap.state.checkpoint or {}),
                                ensure_ascii=False)))
                conn.execute(
                    "INSERT INTO session_derived "
                    "(session_id, cost_data_json) VALUES (?, ?)",
                    (tgt, json.dumps(dict(snap.derived.cost_data or {}),
                                     ensure_ascii=False)))
                if transform is not None:
                    sql = "SELECT seq, kind, payload_json FROM events"
                    clauses: list[str] = []
                    params: list[Any] = []
                    if transform.kinds:
                        marks = ", ".join("?" for _ in transform.kinds)
                        clauses.append(f"kind IN ({marks})")
                        params.extend(transform.kinds)
                    if transform.prefilter_tokens:
                        token_clause = " OR ".join(
                            "instr(payload_json, ?) > 0"
                            for _ in transform.prefilter_tokens)
                        clauses.append(f"({token_clause})")
                        params.extend(transform.prefilter_tokens)
                    if clauses:
                        sql += " WHERE " + " AND ".join(clauses)
                    sql += " ORDER BY seq ASC"
                    for row in conn.execute(sql, params).fetchall():
                        kind = str(row["kind"])
                        payload_json = str(row["payload_json"])
                        if transform.prefilter_tokens and not any(
                                token in payload_json
                                for token in transform.prefilter_tokens):
                            continue
                        try:
                            payload = json.loads(payload_json)
                        except (TypeError, ValueError) as exc:
                            raise SessionCloneError(
                                "staging 事件 payload 损坏："
                                f"seq={row['seq']}") from exc
                        if not isinstance(payload, dict):
                            raise SessionCloneError(
                                f"staging 事件 payload 非对象："
                                f"seq={row['seq']}")
                        rewritten = transform.rewrite(
                            kind, copy.deepcopy(payload))
                        if rewritten is None:
                            continue
                        if not isinstance(rewritten, Mapping):
                            raise SessionCloneError(
                                "EventTransform.rewrite 返回非对象："
                                f"kind={kind!r}")
                        new_payload = dict(rewritten)
                        if new_payload == payload:
                            continue
                        turn = new_payload.get("turn")
                        turn_id = (str(turn.get("event_id") or "")
                                   if isinstance(turn, Mapping) else "")
                        try:
                            payload_text = json.dumps(
                                new_payload, ensure_ascii=False,
                                default=_json_default)
                        except (TypeError, ValueError) as exc:
                            raise SessionCloneError(
                                "变换后事件 payload 不可 JSON 序列化："
                                f"seq={row['seq']}") from exc
                        conn.execute(
                            "UPDATE events SET payload_json = ?, "
                            "turn_id = ? WHERE seq = ?",
                            (payload_text, turn_id, int(row["seq"])))
                if events:
                    max_row = conn.execute(
                        "SELECT COALESCE(MAX(seq), 0) FROM events"
                    ).fetchone()
                    max_seq = int(max_row[0] or 0)
                    seen_ids = {
                        str(item[0]) for item in conn.execute(
                            "SELECT event_id FROM events")}
                    rows = _validated_event_writes(
                        events, max_seq=max_seq, seen_ids=seen_ids)
                    conn.executemany(
                        "INSERT INTO events "
                        "(seq, event_id, kind, payload_json, created_at, "
                        " turn_id) VALUES (?, ?, ?, ?, ?, ?)",
                        [_event_write_row(event) for event in rows])
                if conn.execute("PRAGMA foreign_key_check").fetchall():
                    raise SessionCloneError("staging 外键校验失败")
                conn.execute("COMMIT")
            except BaseException:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
        finally:
            conn.close()
        _normalize_staged_db(db_path)
        self._refresh_staged_meta_cache(sid, tgt)

    def _refresh_staged_meta_cache(self, staging_id: str,
                                   row_id: str) -> None:
        """staging DB 的行 id 与目录 id 可以不同（import/fork target）。"""
        db_path = self._db_path(staging_id)
        if not db_path.is_file():
            return
        conn = _connect(db_path, read_only=True)
        if conn is None:
            return
        try:
            row = _select_meta(conn, row_id)
        finally:
            conn.close()
        if row is not None:
            _write_meta_atomic(_meta_path(self.sessions_dir, staging_id),
                               _meta_payload_from_row(row))

    # ---- SQLite migration/import（仅 SQLite） -------------------------
    def create_import_staging(self, staging_id: str) -> None:
        sid = validate_session_id(staging_id)
        directory = self._session_dir(sid)
        if directory.exists():
            raise FileExistsError(f"staging 会话已存在：{sid}")
        db_path = directory / DB_FILENAME
        conn = _connect(db_path, create=True)
        assert conn is not None
        conn.close()
        _normalize_staged_db(db_path)

    def write_import_snapshot(self, staging_id: str,
                              snapshot: SessionSnapshot) -> None:
        sid = validate_session_id(staging_id)
        snap = _require_session_snapshot(snapshot)
        target = validate_session_id(snap.meta.session_id)
        # -1 = 计数未知哨兵（events-only 迁移）；与 save_index 语义一致，
        # 直接写入 staging A 行，finalize 后无需 product 二次写入恢复。
        message_count = int(snap.meta.message_count or 0)
        if message_count < -1:
            raise ValueError(
                "write_import_snapshot: message_count 不能小于 -1"
                "（-1=计数未知哨兵）")
        db_path = self._db_path(sid)
        conn = _staging_connection(db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing = conn.execute(
                    "SELECT session_id FROM session_meta LIMIT 1").fetchone()
                if existing is not None and str(existing[0]) != target:
                    raise SessionCloneError(
                        "staging 已存在其它 session_meta 行："
                        f"{existing[0]!r} != {target!r}")
                values = snap.meta.to_dict()
                self._upsert_meta(
                    conn, target, name=str(snap.meta.name or ""),
                    role=str(snap.meta.role or "default"),
                    created=float(snap.meta.created_at or 0.0),
                    last_active=float(snap.meta.last_active or 0.0),
                    message_count=message_count,
                    count_is_estimate=bool(snap.meta.count_is_estimate),
                    identity=values, fork_values=values)
                conn.execute(
                    "INSERT INTO session_state "
                    "(session_id, system_prompt, system_spec_json, "
                    " checkpoint_json) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(session_id) DO UPDATE SET "
                    "system_prompt = excluded.system_prompt, "
                    "system_spec_json = excluded.system_spec_json, "
                    "checkpoint_json = excluded.checkpoint_json",
                    (target, str(snap.state.system_prompt or ""),
                     (json.dumps(snap.state.system_spec, ensure_ascii=False)
                      if snap.state.system_spec is not None else None),
                     json.dumps(dict(snap.state.checkpoint or {}),
                                ensure_ascii=False)))
                conn.execute(
                    "INSERT INTO session_derived "
                    "(session_id, cost_data_json) VALUES (?, ?) "
                    "ON CONFLICT(session_id) DO UPDATE SET "
                    "cost_data_json = excluded.cost_data_json",
                    (target, json.dumps(dict(snap.derived.cost_data or {}),
                                        ensure_ascii=False)))
                conn.execute("COMMIT")
            except BaseException:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
        finally:
            conn.close()
        _normalize_staged_db(db_path)
        self._refresh_staged_meta_cache(sid, target)

    def append_import_events(
            self, staging_id: str,
            events: Sequence[EventWrite]) -> ImportStats:
        sid = validate_session_id(staging_id)
        batch = list(events or ())
        db_path = self._db_path(sid)
        conn = _staging_connection(db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                max_row = conn.execute(
                    "SELECT COALESCE(MAX(seq), 0) FROM events").fetchone()
                max_seq = int(max_row[0] or 0)
                seen_ids = {
                    str(item[0]) for item in conn.execute(
                        "SELECT event_id FROM events")}
                rows = _validated_event_writes(
                    batch, max_seq=max_seq, seen_ids=seen_ids)
                if rows:
                    conn.executemany(
                        "INSERT INTO events "
                        "(seq, event_id, kind, payload_json, created_at, "
                        " turn_id) VALUES (?, ?, ?, ?, ?, ?)",
                        [_event_write_row(event) for event in rows])
                conn.execute("COMMIT")
            except BaseException:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            stats = conn.execute(
                "SELECT COUNT(*), COALESCE(MIN(seq), 0), "
                "COALESCE(MAX(seq), 0) FROM events").fetchone()
            last = conn.execute(
                "SELECT event_id FROM events ORDER BY seq DESC LIMIT 1"
            ).fetchone()
        finally:
            conn.close()
        _normalize_staged_db(db_path)
        return ImportStats(
            events_written=int(stats[0] or 0),
            min_seq=int(stats[1] or 0),
            max_seq=int(stats[2] or 0),
            last_event_id=str(last[0]) if last is not None else "")

    def validate_import_staging(
            self, staging_id: str, *,
            target_id: str) -> SessionStorageInspection:
        sid = validate_session_id(staging_id)
        target = validate_session_id(target_id)
        directory = self._session_dir(sid)
        db_path = directory / DB_FILENAME
        if not db_path.is_file():
            raise FileNotFoundError(f"staging 会话不存在：{sid}")
        if _wal_pending(directory):
            raise SessionCloneError("staging session.db WAL 未清空")
        conn = _connect(db_path, read_only=True)
        if conn is None:
            raise FileNotFoundError(f"staging 会话不存在：{sid}")
        try:
            objects = {str(row[0]) for row in conn.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type IN ('table', 'view')")}
            missing = sorted(_CLONE_REQUIRED_OBJECTS - objects)
            if missing:
                raise SessionCloneError(
                    f"staging schema 缺少对象：{missing}")
            indexes = {str(row[0]) for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'")}
            missing_idx = [name for name in _CLONE_REQUIRED_INDEXES
                           if name not in indexes]
            if missing_idx:
                raise SessionCloneError(
                    f"staging schema 缺少索引：{missing_idx}")
            if conn.execute("PRAGMA foreign_key_check").fetchall():
                raise SessionCloneError("staging 外键校验失败")
            count = int(conn.execute(
                "SELECT COUNT(*) FROM session_meta").fetchone()[0] or 0)
            if count != 1:
                raise SessionCloneError(
                    f"staging session_meta 行数必须为 1（实际 {count}）")
            row = _select_meta(conn, target)
            if row is None:
                raise SessionCloneError(
                    f"staging session_meta 缺少目标行：{target}")
            state, _fmt, _ver = _meta_cache_status(
                conn, directory / META_FILENAME, target)
            if state != "ok":
                raise SessionCloneError(
                    f"staging session.meta.json 校验失败：{state}")
            user_version = int(conn.execute(
                "PRAGMA user_version").fetchone()[0] or 0)
        finally:
            conn.close()
        return SessionStorageInspection(
            backend="sqlite", db_schema_version=user_version,
            meta_format=META_FORMAT, meta_schema_version=META_SCHEMA_VERSION,
            meta_cache="ok", wal_pending=False, user_version=user_version)

    def finalize_import(self, staging_id: str, target_id: str) -> None:
        sid = validate_session_id(staging_id)
        tgt = validate_session_id(target_id)
        if sid == tgt:
            raise ValueError(f"staging 与目标 session_id 不能相同：{sid!r}")
        self.validate_import_staging(sid, target_id=tgt)
        staging_dir = self._session_dir(sid)
        target_dir = self._session_dir(tgt)
        db_path = staging_dir / DB_FILENAME
        _normalize_staged_db(db_path)
        conn = _connect(db_path, read_only=True)
        if conn is None:
            raise SessionCloneError(f"staging session.db 不可读：{sid}")
        try:
            row = _select_meta(conn, tgt)
        finally:
            conn.close()
        if row is None:
            raise SessionCloneError(
                f"staging session_meta 缺少目标行：{tgt}")
        _write_meta_atomic(staging_dir / META_FILENAME,
                           _meta_payload_from_row(row))
        if target_dir.exists():
            if (target_dir / DB_FILENAME).is_file() or (
                    target_dir / META_FILENAME).is_file():
                raise FileExistsError(f"目标会话已存在：{tgt}")
            _merge_publish_children(staging_dir, target_dir)
        else:
            _publish_clone_directory(staging_dir, target_dir)
        with self._reserve_lock:
            self._reserved.discard(tgt)

    # ---- UI 索引 / 状态写入 ------------------------------------------
    def save_index(self, session_id: str, *, name: str = "",
                   system_prompt: str = "", cost_data: dict | None = None,
                   checkpoint: dict | None = None,
                   system_spec: dict | None = None,
                   message_count: int = 0,
                   count_is_estimate: bool | None = None,
                   fork: dict | None = None,
                   created_at: float | None = None,
                   role: str | None = None,
                   last_active: float | None = None) -> None:
        """写 A/B/D：DB 事务提交后刷新 A cache（失败不回滚 DB）。

        `role=None` 保留既有角色（新建默认 "default"）；
        `last_active=None` 使用当前时间。
        """
        sid = str(session_id)
        self._raise_if_legacy(sid)
        with self._index_lock_for(sid):
            conn = _connect(self._db_path(sid), create=True)
            assert conn is not None
            try:
                conn.execute("BEGIN IMMEDIATE")
                old_row = _select_meta(conn, sid)
                old_state = _select_state(conn, sid)
                is_new = old_row is None
                if is_new and count_is_estimate is None:
                    raise SessionIndexUnsupported(
                        f"新建会话索引必须显式 count_is_estimate: {sid}")
                now = time.time()
                old_cp = (_json_object(old_state["checkpoint_json"],
                                       what="checkpoint")
                          if old_state is not None else {})
                old_fork = (_fork_dict_from_row(old_row)
                            if old_row is not None else {})
                if count_is_estimate is None:
                    assert old_row is not None
                    estimate = bool(old_row["count_is_estimate"])
                else:
                    estimate = bool(count_is_estimate)
                created = (float(old_row["created_at"])
                           if old_row is not None
                           else float(created_at if created_at is not None
                                      else now))
                _role = (str(role) if role is not None else
                         (str(old_row["role"] or "default")
                          if old_row is not None else "default"))
                _last_active = (float(last_active) if last_active is not None
                                else now)
                _name = (name or str(old_row["name"] or "")
                         if old_row is not None else name)
                _checkpoint = (old_cp if checkpoint is None
                               else dict(checkpoint or {}))
                _fork = (old_fork if fork is None else dict(fork or {}))
                old_spec = (old_state["system_spec_json"]
                            if old_state is not None else None)
                spec_json = (old_spec if system_spec is None
                             else json.dumps(system_spec, ensure_ascii=False))
                identity = _identity_values(_checkpoint)
                fork_values = _fork_values(_fork)
                self._upsert_meta(
                    conn, sid, name=_name, role=_role,
                    created=created, last_active=_last_active,
                    message_count=int(message_count),
                    count_is_estimate=estimate,
                    identity=identity, fork_values=fork_values)
                conn.execute(
                    "INSERT INTO session_state "
                    "(session_id, system_prompt, system_spec_json, "
                    " checkpoint_json) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(session_id) DO UPDATE SET "
                    "system_prompt = excluded.system_prompt, "
                    "system_spec_json = excluded.system_spec_json, "
                    "checkpoint_json = excluded.checkpoint_json",
                    (sid, str(system_prompt or ""), spec_json,
                     json.dumps(_checkpoint, ensure_ascii=False)))
                conn.execute(
                    "INSERT INTO session_derived "
                    "(session_id, cost_data_json) VALUES (?, ?) "
                    "ON CONFLICT(session_id) DO UPDATE SET "
                    "cost_data_json = excluded.cost_data_json",
                    (sid, json.dumps(cost_data or {}, ensure_ascii=False)))
                conn.execute("COMMIT")
            except BaseException:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()
            self._refresh_meta_cache(sid)

    def _upsert_meta(self, conn: sqlite3.Connection, sid: str, *, name: str,
                     role: str, created: float, last_active: float,
                     message_count: int, count_is_estimate: bool,
                     identity: Mapping[str, Any],
                     fork_values: Mapping[str, Any]) -> None:
        columns = [
            "session_id", "name", "role", "agent_kind",
            "parent_session_id", "root_session_id", "depth", "agent",
            "fork_parent_session_id", "fork_root_session_id",
            "forked_from_event_id", "forked_at_seq", "fork_name",
            "created_at", "last_active", "message_count",
            "count_is_estimate",
        ]
        values = [
            sid, str(name or ""), str(role or "default"),
            str(identity.get("agent_kind") or "primary"),
            str(identity.get("parent_session_id") or ""),
            str(identity.get("root_session_id") or ""),
            int(identity.get("depth") or 0),
            str(identity.get("agent") or ""),
            str(fork_values.get("fork_parent_session_id") or ""),
            str(fork_values.get("fork_root_session_id") or ""),
            str(fork_values.get("forked_from_event_id") or ""),
            int(fork_values.get("forked_at_seq") or 0),
            str(fork_values.get("fork_name") or ""),
            float(created), float(last_active), int(message_count),
            int(bool(count_is_estimate)),
        ]
        updates = ", ".join(
            f"{name} = excluded.{name}" for name in columns[1:])
        conn.execute(
            f"INSERT INTO session_meta ({', '.join(columns)}) "
            f"VALUES ({', '.join('?' for _ in columns)}) "
            f"ON CONFLICT(session_id) DO UPDATE SET {updates}", values)

    def update_checkpoint(self, session_id: str,
                          checkpoint: dict) -> bool:
        """只更新 B checkpoint（保留 system/cost/meta 其他字段）。"""
        sid = str(session_id)
        with self._index_lock_for(sid):
            db_path = self._db_path(sid)
            if not db_path.is_file():
                self._raise_if_legacy(sid)
                return False
            conn = _connect(db_path)
            assert conn is not None
            try:
                conn.execute("BEGIN IMMEDIATE")
                old_row = _select_meta(conn, sid)
                if old_row is None:
                    conn.execute("ROLLBACK")
                    return False
                old_state = _select_state(conn, sid)
                cp = dict(checkpoint or {})
                identity = _identity_values(cp)
                conn.execute(
                    "INSERT INTO session_state "
                    "(session_id, system_prompt, system_spec_json, "
                    " checkpoint_json) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(session_id) DO UPDATE SET "
                    "checkpoint_json = excluded.checkpoint_json",
                    (sid,
                     (str(old_state["system_prompt"] or "")
                      if old_state is not None else ""),
                     (old_state["system_spec_json"]
                      if old_state is not None else None),
                     json.dumps(cp, ensure_ascii=False)))
                conn.execute(
                    "UPDATE session_meta SET last_active = ?, "
                    "agent_kind = ?, parent_session_id = ?, "
                    "root_session_id = ?, depth = ?, agent = ? "
                    "WHERE session_id = ?",
                    (time.time(),
                     str(identity.get("agent_kind") or "primary"),
                     str(identity.get("parent_session_id") or ""),
                     str(identity.get("root_session_id") or ""),
                     int(identity.get("depth") or 0),
                     str(identity.get("agent") or ""), sid))
                conn.execute("COMMIT")
            except BaseException:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()
            self._refresh_meta_cache(sid)
            return True

    def set_name(self, session_id: str, name: str) -> bool:
        sid = str(session_id)
        with self._index_lock_for(sid):
            db_path = self._db_path(sid)
            if not db_path.is_file():
                self._raise_if_legacy(sid)
                return False
            conn = _connect(db_path)
            assert conn is not None
            try:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(
                    "UPDATE session_meta SET name = ?, last_active = ? "
                    "WHERE session_id = ?",
                    (str(name), time.time(), sid))
                if cur.rowcount == 0:
                    conn.execute("ROLLBACK")
                    return False
                conn.execute("COMMIT")
            except BaseException:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()
            self._refresh_meta_cache(sid)
            return True

    # ---- 发现 ---------------------------------------------------------
    def _rebuild_meta_from_db(self, db_path: Path,
                              session_id: str) -> SessionMeta | None:
        conn = _connect(db_path, read_only=True)
        if conn is None:
            return None
        try:
            row = _select_meta(conn, session_id)
            if row is not None:
                return _meta_from_row(row)
            if not _has_events(conn):
                return None
            try:
                mtime = db_path.stat().st_mtime
            except OSError:
                mtime = 0.0
            return SessionMeta(
                session_id=session_id, role="default",
                created_at=mtime, last_active=mtime,
                message_count=-1, name="", count_is_estimate=True)
        finally:
            conn.close()

    def scan_sessions(self) -> SessionScanResult:
        """扫描 sessions/：返回有效会话 + 跳过/旧格式/错误诊断。

        - 有效会话：读 A cache；cache 缺失/坏时单会话从 DB 重建（不打开
          其它 session.db）；
        - 0.50.10 旧 File 目录/不可识别目录/不可读会话：跳过并记录诊断，
          不修改旧目录、不建 DB、不自动迁移；
        - 单会话错误不升级为整个集合异常（集合扫描 partial success）。
        """
        sessions: list[SessionMeta] = []
        skipped: list[SessionScanSkip] = []
        legacy_ids: list[str] = []
        errors: list[str] = []
        try:
            dirs = sorted(
                (d for d in self.sessions_dir.iterdir()
                 if d.is_dir() and not d.name.startswith(".")),
                key=lambda p: p.name)
        except OSError as exc:
            errors.append(f"{self.sessions_dir}: {exc}")
            dirs = []
        for d in dirs:
            db_path = d / DB_FILENAME
            if not db_path.is_file():
                if _is_legacy_session_dir(d):
                    legacy_ids.append(d.name)
                    skipped.append(SessionScanSkip(d.name, "legacy"))
                else:
                    skipped.append(SessionScanSkip(d.name, "unrecognized"))
                continue
            try:
                meta = _read_meta_cache(d / META_FILENAME, d.name)
                if meta is None:
                    meta = self._rebuild_meta_from_db(db_path, d.name)
            except Exception as exc:  # noqa: BLE001 —— 单会话损坏跳过
                detail = f"{type(exc).__name__}: {exc}"
                skipped.append(SessionScanSkip(d.name, "unreadable", detail))
                errors.append(f"{d.name}: {detail}")
                continue
            if meta is None:
                detail = "meta cache 缺失且 session.db 无会话元数据"
                skipped.append(SessionScanSkip(d.name, "unreadable", detail))
                errors.append(f"{d.name}: {detail}")
                continue
            sessions.append(meta)
        sessions.sort(key=lambda m: (
            0 if m.name else 1,
            -(m.last_active or 0.0),
            str(m.session_id),
        ))
        return SessionScanResult(
            sessions=tuple(sessions),
            skipped=tuple(skipped),
            legacy_ids=tuple(sorted(legacy_ids)),
            errors=tuple(errors),
        )

    def list_sessions(self) -> list[SessionMeta]:
        """返回有效会话元数据（legacy/不可识别目录跳过；诊断见 scan_sessions）。"""
        return list(self.scan_sessions().sessions)

    def load_detail(self, session_id: str) -> dict | None:
        """轻量读取会话 metadata + checkpoint（不读事件、不扫历史）。"""
        sid = str(session_id)
        db_path = self._db_path(sid)
        if not db_path.is_file():
            self._raise_if_legacy(sid)
            return None
        conn = _connect(db_path, read_only=True)
        if conn is None:
            return None
        try:
            meta_row = _select_meta(conn, sid)
            state = _select_state(conn, sid)
            if meta_row is None and state is None and not _has_events(conn):
                return None
            if meta_row is not None:
                meta = _meta_from_row(meta_row)
            else:
                try:
                    mtime = db_path.stat().st_mtime
                except OSError:
                    mtime = 0.0
                meta = SessionMeta(
                    session_id=sid, role="default",
                    created_at=mtime, last_active=mtime,
                    message_count=-1, name="", count_is_estimate=True)
            checkpoint = (
                _json_object(state["checkpoint_json"], what="checkpoint")
                if state is not None else {})
            return {"meta": meta, "checkpoint": checkpoint}
        finally:
            conn.close()

    # ---- 加载（窗口 / 分支 / 全量） ----------------------------------
    def _load_persisted(self, conn: sqlite3.Connection, db_path: Path,
                        session_id: str
                        ) -> tuple[SessionMeta, bool, str, Any, dict, dict]:
        row = _select_meta(conn, session_id)
        has_meta = row is not None
        if row is not None:
            meta = _meta_from_row(row)
        else:
            try:
                mtime = db_path.stat().st_mtime
            except OSError:
                mtime = 0.0
            meta = SessionMeta(
                session_id=session_id, role="default",
                created_at=mtime, last_active=mtime,
                message_count=-1, name="", count_is_estimate=True)
        state = _select_state(conn, session_id)
        derived = _select_derived(conn, session_id)
        system_prompt = (str(state["system_prompt"] or "")
                         if state is not None else "")
        spec = (_json_any(state["system_spec_json"], what="system_spec")
                if state is not None else None)
        checkpoint = (_json_object(state["checkpoint_json"],
                                   what="checkpoint")
                      if state is not None else {})
        cost = (_json_object(derived["cost_data_json"], what="cost_data")
                if derived is not None else {})
        return meta, has_meta, system_prompt, spec, checkpoint, cost

    @staticmethod
    def _system_from_epoch(epoch_ev: dict | None,
                           fallback: str) -> str:
        if epoch_ev is not None:
            system = str((epoch_ev.get("payload") or {}).get("system") or "")
            if system:
                return system
        return fallback

    @staticmethod
    def _cost_for_load(cost: dict, events: list[dict]) -> dict:
        from deeparche.orch.session import _current_cost_data, rebuild_cost_data
        current = _current_cost_data(cost)
        if current:
            return current
        return rebuild_cost_data({}, events)

    @staticmethod
    def _loaded_cost(cost: dict, journal: "SqliteEventJournal") -> dict:
        """cost cache 命中不读全量；缺失时才从完整事件归档重建。"""
        from deeparche.orch.session import _current_cost_data, rebuild_cost_data
        current = _current_cost_data(cost)
        if current:
            return current
        return rebuild_cost_data({}, list(journal.iter_events()))

    def load_window(self, session_id: str) -> dict | None:
        """从 session.db 按索引/窗口读取；无事件返回 None（fail-closed）。"""
        sid = str(session_id)
        db_path = self._db_path(sid)
        if not db_path.is_file():
            self._raise_if_legacy(sid)
            return None
        conn = _connect(db_path, read_only=True)
        if conn is None:
            return None
        journal: SqliteEventJournal | None = None
        try:
            if not _has_events(conn):
                return None
            journal = self.open_journal(sid, read_only=True)
            legacy = conn.execute(
                "SELECT event_id, kind FROM events "
                "WHERE kind IN ('sys_revert', 'sys_context_window') "
                "LIMIT 1").fetchone()
            if legacy is not None:
                from deeparche.core.event_window import ContextWindowError
                raise ContextWindowError(
                    "旧双事件分支/上下文窗口不受支持（B3/B5）："
                    f"event_id={legacy['event_id']!r}；请删除或重建该会话，"
                    "不做迁移/双读")
            max_seq = _max_seq(conn)
            last_window = _last_event(conn, "sys_compaction")
            last_branch = _last_event(conn, "sys_branch")
            persisted = self._load_persisted(conn, db_path, sid)
            if (last_branch is not None
                    and (last_window is None
                         or int(last_branch["seq"])
                         > int(last_window["seq"]))):
                return self._load_branch(
                    conn, journal, sid, persisted, last_branch, max_seq)
            if last_window is None:
                return self._load_unbounded(conn, journal, sid, persisted)
            return self._load_windowed(
                conn, journal, sid, persisted, last_window, max_seq)
        except BaseException:
            if journal is not None:
                journal.close()
            raise
        finally:
            conn.close()

    def _collect_window(self, conn: sqlite3.Connection,
                        journal: SqliteEventJournal, checkpoint: Any,
                        *, target_seq: int | None) -> dict:
        from deeparche.core.event_window import ContextWindowError
        window_ids = tuple(checkpoint.window_event_ids)
        by_id = _events_by_ids(conn, window_ids)
        missing = [eid for eid in window_ids if eid not in by_id]
        if missing:
            raise ContextWindowError(
                f"上下文窗口引用不存在：{sorted(missing)}"
                "（必须可从 session.db.events 按 event_id 加载）")
        if target_seq is None:
            tail = _events_after(conn, int(checkpoint.through_seq))
        else:
            tail = _events_after(conn, int(checkpoint.through_seq),
                                 upto=int(target_seq))
        collected: dict[str, dict] = {
            str(ev["event_id"]): ev for ev in by_id.values()}
        for ev in tail:
            collected[str(ev["event_id"])] = ev
        for ev in self._active_cleanup_events(
                conn, journal, int(checkpoint.through_seq)):
            collected.setdefault(str(ev["event_id"]), ev)
        events = sorted(collected.values(),
                        key=lambda ev: int(ev.get("seq") or 0))
        return {"events": events, "tail_events": tail}

    def _active_cleanup_events(self, conn: sqlite3.Connection,
                               journal: SqliteEventJournal,
                               through: int) -> list[dict]:
        """窗口边界前仍在活动的 cleanup 事件（与 File 后端同语义）。"""
        from deeparche.core.context import (
            KIND_BRANCH, KIND_CLEANUP, KIND_CLEANUP_RESTORE, KIND_RESET)
        from deeparche.core.event_window import ContextWindowError
        from deeparche.core.request_cleanup import active_plans_from_events
        control = _events_le_kinds(
            conn, through,
            (KIND_CLEANUP, KIND_CLEANUP_RESTORE, KIND_RESET, KIND_BRANCH))
        if not control:
            return []
        resolved = {str(ev["event_id"]): ev for ev in control}
        for ev in control:
            if str(ev.get("kind") or "") != KIND_BRANCH:
                continue
            target_id = str((ev.get("payload") or {}).get(
                "target_event_id") or "")
            if not target_id or target_id in resolved:
                continue
            try:
                resolved[target_id] = journal.get_event(target_id)
            except EventNotFoundError as exc:
                raise ContextWindowError(
                    f"无法解析 revert 目标 {target_id!r}：不能确定窗口边界处"
                    "的 active cleanup（fail-visible）") from exc
        active_ops = {
            plan.op_id for plan in active_plans_from_events(
                sorted(resolved.values(),
                       key=lambda ev: int(ev.get("seq") or 0)))}
        if not active_ops:
            return []
        latest: dict[str, dict] = {}
        for ev in control:
            if str(ev.get("kind") or "") != KIND_CLEANUP:
                continue
            op_id = str((ev.get("payload") or {}).get("op_id") or "")
            if op_id in active_ops:
                latest[op_id] = ev
        missing = active_ops - set(latest)
        if missing:
            raise ContextWindowError(
                f"窗口边界 active cleanup 缺少事件：{sorted(missing)}"
                "（fail-visible）")
        return list(latest.values())

    def _load_unbounded(self, conn: sqlite3.Connection,
                        journal: SqliteEventJournal, sid: str,
                        persisted: tuple) -> dict:
        from deeparche.orch.transcript import (
            DisplayProjector, conversation_count)
        meta, has_meta, state_system, spec, checkpoint, cost = persisted
        events = list(journal.iter_events())
        epoch_ev = _last_event(conn, "epoch")
        system = self._system_from_epoch(
            _row_to_event(epoch_ev) if epoch_ev is not None else None,
            state_system)
        records = DisplayProjector.project(events)
        count = conversation_count(records)
        idx_count = int(meta.message_count or 0) if has_meta else 0
        meta.message_count = count
        meta.count_is_estimate = False
        meta.count_stale = bool(has_meta and idx_count and idx_count != count)
        return {
            "meta": meta,
            "system_prompt": system,
            "system_spec": spec,
            "transcript": records,
            "cost_data": self._cost_for_load(cost, events),
            "checkpoint": checkpoint,
            "fork": _fork_dict_from_meta(meta),
            "events": events,
            "half_lines": 0,
            "event_journal": True,
            "windowed": False,
            "unbounded": True,
            "branch": None,
            "event_archive": journal,
        }

    @staticmethod
    def _tail_page_records(
        events: list[dict],
        *,
        resolve_seqs: Callable[[tuple[str, ...]], Mapping[str, int]]
        | None = None,
    ) -> list[dict]:
        """窗口化展示尾页（与 File 后端一致：投影**整段**尾页事件）。

        `events` 来自 `_display_tail_events`（末尾按页边界取足一页）；
        页基线只从该段构造（revision/reclaim/reset 等元数据），不额外
        扫描窗口外历史。页内 target 走 `seq_by_id` 快路径；页外 target
        只对未命中集合调用一次 `resolve_seqs`（`journal.seqs_by_ids`
        的 event_id UNIQUE 索引；不逐个 `get_event`、不重扫全量事件）。
        目标确实缺失仍由 `extend_page_base` 抛 ValueError（fail-visible）。
        """
        from deeparche.orch.transcript import (
            DisplayPageBase, DisplayProjector)
        if not events:
            return []
        seq_by_id = {str(ev.get("event_id") or ""): int(ev.get("seq") or 0)
                     for ev in events}

        page_base = DisplayProjector.extend_page_base(
            DisplayPageBase(), events,
            resolve_seqs=resolve_seqs, seq_by_id=seq_by_id)
        return DisplayProjector.project_page(
            events, page_base, start_seq=int(events[0]["seq"]))

    @staticmethod
    def _display_tail_events(journal: "SqliteEventJournal",
                             max_seq: int) -> list[dict]:
        """展示尾页事件集（按 seq 倒序分页读，通常 100–200 个事件）。

        与 File 后端一致：transcript 是**对话展示尾页**（压缩不隐藏历史），
        不是模型窗口事件集。从末尾按页回退，直到命中一个
        `is_page_boundary` 且累计 >= DEFAULT_PAGE_LIMIT 的段起点；最多
        回退 MAX_PAGE_LIMIT 个事件（病态超长回合的硬上界）。
        """
        from deeparche.core.event_window import (
            DEFAULT_PAGE_LIMIT, MAX_PAGE_LIMIT)
        from deeparche.orch.transcript import is_page_boundary

        def _start(events: list[dict]) -> int | None:
            count = 0
            for idx in range(len(events) - 1, -1, -1):
                count += 1
                if count >= DEFAULT_PAGE_LIMIT and is_page_boundary(events[idx]):
                    return idx
            return None

        if max_seq <= 0:
            return []
        events: list[dict] = []
        cursor = max_seq + 1
        pages = max(1, MAX_PAGE_LIMIT // DEFAULT_PAGE_LIMIT)
        start: int | None = None
        for _ in range(pages):
            page = journal.page_before(cursor, DEFAULT_PAGE_LIMIT)
            batch = list(page.events)
            if not batch:
                break
            events = batch + events
            cursor = int(batch[0]["seq"])
            start = _start(events)
            if start is not None or not page.has_before:
                break
        return events[start or 0:]

    def _load_windowed(self, conn: sqlite3.Connection,
                       journal: SqliteEventJournal, sid: str,
                       persisted: tuple, window_row: sqlite3.Row,
                       max_seq: int) -> dict:
        from deeparche.core.event_window import (
            ContextWindowCheckpoint, ContextWindowError)
        from deeparche.orch.transcript import conversation_count
        meta, has_meta, state_system, spec, checkpoint, cost = persisted
        try:
            payload = json.loads(str(window_row["payload_json"]))
        except (TypeError, ValueError) as exc:
            raise ContextWindowError(
                f"sys_compaction payload 损坏：{exc}") from exc
        if not isinstance(payload, dict):
            raise ContextWindowError("sys_compaction payload 非对象")
        try:
            window = ContextWindowCheckpoint.from_dict(payload)
        except ContextWindowError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise ContextWindowError(
                f"sys_compaction payload 非法：{exc}") from exc
        if str(window.summary_event_id) != str(window_row["event_id"]):
            raise ContextWindowError(
                "上下文窗口边界与最后一条 sys_compaction 不一致："
                f"{window.summary_event_id!r}")
        collected = self._collect_window(
            conn, journal, window, target_seq=None)
        events = collected["events"]
        epoch_row = _last_event(
            conn, "epoch", upto=int(window.through_seq))
        epoch_ev = _row_to_event(epoch_row) if epoch_row is not None else None
        if epoch_ev is not None:
            seen = {str(ev["event_id"]) for ev in events}
            if str(epoch_ev["event_id"]) not in seen:
                events.append(epoch_ev)
                events.sort(key=lambda ev: int(ev.get("seq") or 0))
        records = self._tail_page_records(
            self._display_tail_events(journal, max_seq),
            resolve_seqs=journal.seqs_by_ids)
        if has_meta:
            meta.message_count = int(meta.message_count or 0)
        else:
            meta.message_count = conversation_count(records)
            meta.count_is_estimate = True
        return {
            "meta": meta,
            "system_prompt": self._system_from_epoch(epoch_ev, state_system),
            "system_spec": spec,
            "transcript": records,
            "cost_data": self._loaded_cost(cost, journal),
            "checkpoint": checkpoint,
            "fork": _fork_dict_from_meta(meta),
            "events": events,
            "windowed": True,
            "branch": None,
            "context_window": window.to_dict(),
            "compaction_index": int(payload.get("index") or 0),
            "half_lines": 0,
            "event_archive": journal,
        }

    def _load_branch(self, conn: sqlite3.Connection,
                     journal: SqliteEventJournal, sid: str,
                     persisted: tuple, branch_row: sqlite3.Row,
                     max_seq: int) -> dict:
        from deeparche.core.event_window import (
            BranchMarker, ContextWindowCheckpoint, ContextWindowError)
        from deeparche.orch.transcript import (
            DisplayProjector, conversation_count)
        meta, has_meta, state_system, spec, _checkpoint, cost = persisted
        try:
            marker = BranchMarker.from_dict(
                json.loads(str(branch_row["payload_json"])))
        except ContextWindowError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise ContextWindowError(
                f"sys_branch payload 非法：{exc}") from exc
        branch_seq = int(branch_row["seq"])
        target = int(marker.target_seq)
        target_id = (str(marker.target_event_id)
                     if marker.target_event_id is not None else "")
        if target_id and not _event_exists(conn, target_id):
            raise ContextWindowError(
                f"分支目标不可解析：{target_id}（fail-visible）")
        if target_id:
            target_row = conn.execute(
                "SELECT seq FROM events WHERE event_id = ?",
                (target_id,)).fetchone()
            if target_row is None or int(target_row["seq"]) != target:
                raise ContextWindowError(
                    "分支 target_seq 与 target_event_id 不一致："
                    f"{target} != "
                    f"{target_row['seq'] if target_row is not None else '?'}"
                    "（不自动修正）")
        elif target != 0:
            raise ContextWindowError(
                f"空分支 target_seq 必须为 0：{target!r}")
        if marker.branch_head_event_id is not None \
                and not _event_exists(conn, marker.branch_head_event_id):
            raise ContextWindowError(
                "分支 head 事件不可解析："
                f"{marker.branch_head_event_id}")

        selected: ContextWindowCheckpoint | None = None
        base_events: list[dict] = []
        note = ""
        windows = conn.execute(
            f"SELECT {_EVENT_COLUMNS} FROM events "
            "WHERE kind = 'sys_compaction' ORDER BY seq DESC").fetchall()
        for window_row in windows:
            try:
                ck = ContextWindowCheckpoint.from_dict(
                    json.loads(str(window_row["payload_json"])))
            except ContextWindowError:
                raise
            except Exception as exc:  # noqa: BLE001 —— 窗口损坏 fail-visible
                raise ContextWindowError(
                    f"sys_compaction payload 非法：{exc}") from exc
            if int(ck.through_seq) > target:
                continue
            by_id = _events_by_ids(conn, ck.window_event_ids)
            missing = [eid for eid in ck.window_event_ids
                       if eid not in by_id]
            if missing:
                raise ContextWindowError(
                    f"上下文窗口引用不存在：{sorted(missing)}")
            range_events = _events_after(
                conn, int(ck.through_seq), upto=target)
            collected = {str(ev["event_id"]): ev
                         for ev in by_id.values()}
            for ev in range_events:
                collected[str(ev["event_id"])] = ev
            for ev in self._active_cleanup_events(
                    conn, journal, int(ck.through_seq)):
                collected.setdefault(str(ev["event_id"]), ev)
            base_events = sorted(
                collected.values(), key=lambda ev: int(ev.get("seq") or 0))
            selected = ck
            break
        if selected is None:
            base_events = _events_upto(conn, target)
            note = "无 prior window：显式全量分支"
        epoch_row = _last_event(conn, "epoch", upto=target)
        epoch_ev = _row_to_event(epoch_row) if epoch_row is not None else None
        if epoch_ev is not None:
            seen = {str(ev.get("event_id") or "") for ev in base_events}
            if str(epoch_ev["event_id"]) not in seen:
                base_events.append(epoch_ev)
                base_events.sort(key=lambda ev: int(ev.get("seq") or 0))
        base_ids = {str(ev.get("event_id") or "") for ev in base_events}
        if target_id and target_id not in base_ids:
            raise ContextWindowError(
                f"分支目标不可解析：{target_id}"
                "（目标不在分支事件集中——fail-visible）")
        merged = {str(ev.get("event_id") or ""): ev for ev in base_events}
        for ev in _events_after(conn, branch_seq):
            merged[str(ev.get("event_id") or "")] = ev
        events = sorted(merged.values(),
                        key=lambda ev: int(ev.get("seq") or 0))
        records = DisplayProjector.project(events)
        count = conversation_count(records)
        idx_count = int(meta.message_count or 0) if has_meta else 0
        meta.message_count = count
        meta.count_is_estimate = False
        meta.count_stale = bool(has_meta and idx_count and idx_count != count)
        return {
            "meta": meta,
            "system_prompt": self._system_from_epoch(epoch_ev, state_system),
            "system_spec": spec,
            "transcript": records,
            "cost_data": self._loaded_cost(cost, journal),
            "checkpoint": _checkpoint,
            "fork": _fork_dict_from_meta(meta),
            "events": events,
            "windowed": selected is not None,
            "unbounded": False,
            "branch": marker.to_dict(),
            "branch_full": selected is None,
            "branch_note": note,
            "context_window": (selected.to_dict()
                               if selected is not None else None),
            "half_lines": 0,
            "event_archive": journal,
            "next_seq": max_seq + 1,
            "target_seq": target,
        }

    def load_window_at(self, session_id: str, target_seq: int) -> dict | None:
        """按目标 seq 读回滚分支（窗口 + through..target；无窗口显式全量）。"""
        from deeparche.core.event_window import (
            ContextWindowCheckpoint, ContextWindowError)
        if (isinstance(target_seq, bool) or not isinstance(target_seq, int)
                or target_seq < 0):
            raise ContextWindowError(f"非法回滚目标 seq={target_seq!r}")
        sid = str(session_id)
        db_path = self._db_path(sid)
        if not db_path.is_file():
            self._raise_if_legacy(sid)
            return None
        conn = _connect(db_path, read_only=True)
        if conn is None:
            return None
        journal: SqliteEventJournal | None = None
        try:
            if not _has_events(conn):
                return None
            legacy = conn.execute(
                "SELECT event_id, kind FROM events "
                "WHERE kind IN ('sys_revert', 'sys_context_window') "
                "LIMIT 1").fetchone()
            if legacy is not None:
                raise ContextWindowError(
                    "旧双事件分支/上下文窗口不受支持（B3/B5）："
                    f"event_id={legacy['event_id']!r}；请删除或重建该会话，"
                    "不做迁移/双读")
            journal = self.open_journal(sid, read_only=True)
            max_seq = _max_seq(conn)
            windows = conn.execute(
                f"SELECT {_EVENT_COLUMNS} FROM events "
                "WHERE kind = 'sys_compaction' ORDER BY seq DESC").fetchall()
            selected: ContextWindowCheckpoint | None = None
            events: list[dict] = []
            note = ""
            for window_row in windows:
                try:
                    payload = json.loads(str(window_row["payload_json"]))
                except (TypeError, ValueError) as exc:
                    raise ContextWindowError(
                        f"sys_compaction payload 损坏：{exc}") from exc
                if not isinstance(payload, dict):
                    raise ContextWindowError("sys_compaction payload 非对象")
                try:
                    ck = ContextWindowCheckpoint.from_dict(payload)
                except ContextWindowError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    raise ContextWindowError(
                        f"sys_compaction payload 非法：{exc}") from exc
                if int(ck.through_seq) > int(target_seq):
                    continue
                by_id = _events_by_ids(conn, ck.window_event_ids)
                missing = [eid for eid in ck.window_event_ids
                           if eid not in by_id]
                if missing:
                    raise ContextWindowError(
                        f"上下文窗口引用不存在：{sorted(missing)}")
                range_events = _events_after(
                    conn, int(ck.through_seq), upto=int(target_seq))
                collected = {str(ev["event_id"]): ev
                             for ev in by_id.values()}
                for ev in range_events:
                    collected[str(ev["event_id"])] = ev
                for ev in self._active_cleanup_events(
                        conn, journal, int(ck.through_seq)):
                    collected.setdefault(str(ev["event_id"]), ev)
                candidate = sorted(
                    collected.values(), key=lambda ev: int(ev.get("seq") or 0))
                candidate_ids = {str(ev.get("event_id") or "")
                                 for ev in candidate}
                bad = [
                    str((ev.get("payload") or {}).get("target_event_id"))
                    for ev in range_events
                    if str(ev.get("kind") or "") == "sys_branch"
                    and (ev.get("payload") or {}).get("target_event_id")
                    and str((ev.get("payload") or {}).get(
                        "target_event_id")) not in candidate_ids
                ]
                if bad:
                    note = ("该窗口无法承接段内 revert 目标："
                            f"{bad[:3]}，回退到更早窗口")
                    continue
                events = candidate
                selected = ck
                break
            if selected is None:
                events = _events_upto(conn, int(target_seq))
                note = note or "无 prior window：显式全量分支"
            else:
                epoch_row = _last_event(
                    conn, "epoch", upto=int(target_seq))
                if epoch_row is not None:
                    epoch_ev = _row_to_event(epoch_row)
                    seen = {str(ev.get("event_id") or "")
                            for ev in events}
                    if str(epoch_ev["event_id"]) not in seen:
                        events.append(epoch_ev)
                        events.sort(key=lambda ev: int(ev.get("seq") or 0))
            return {
                "events": events,
                "windowed": selected is not None,
                "branch": None,
                "branch_full": selected is None,
                "branch_note": note,
                "context_window": (selected.to_dict()
                                   if selected is not None else None),
                "window_through": (int(selected.through_seq)
                                   if selected is not None else None),
                "target_seq": int(target_seq),
                "next_seq": max_seq + 1,
                "half_lines": 0,
                "event_archive": journal,
            }
        except BaseException:
            if journal is not None:
                journal.close()
            raise
        finally:
            conn.close()

    def recover_window(self, session_id: str) -> dict | None:
        """显式恢复：repair_dangling 后走同一 load_window。"""
        from deeparche.core.event_window import ContextWindowError
        sid = str(session_id)
        db_path = self._db_path(sid)
        if not db_path.is_file():
            self._raise_if_legacy(sid)
            return None
        conn = _connect(db_path, read_only=True)
        if conn is None:
            return None
        try:
            if not _has_events(conn):
                return None
            legacy = conn.execute(
                "SELECT event_id, kind FROM events "
                "WHERE kind IN ('sys_revert', 'sys_context_window') "
                "LIMIT 1").fetchone()
            if legacy is not None:
                raise RuntimeError(
                    "拒绝自动修复：旧双事件分支/上下文窗口不受支持"
                    f"（event_id={legacy['event_id']!r}）；"
                    "请删除或重建该会话，不做迁移/双读")
        finally:
            conn.close()
        journal = self.open_journal(sid)
        try:
            journal.repair_dangling()
            report = dict(journal.last_tail_repair or {})
        finally:
            journal.close()
        try:
            loaded = self.load_window(sid)
        except ContextWindowError as exc:
            raise RuntimeError(
                f"拒绝窗口化恢复：{exc}（旧/缺窗口 schema 不支持兼容双读；"
                "请人工审计 session.db 或新建会话）") from exc
        if loaded is not None:
            loaded["torn_repaired"] = 0
            loaded["torn_repair"] = report
        return loaded

    # ---- 产物集合 / 生命周期 ------------------------------------------
    def session_entries(self, session_id: str) -> list[SessionEntry]:
        """会话产物：meta cache + session.db + attachments（含 uploads） + 声明条目。

        `.state` 由产品旁路产物名册经 `extra_entries` 提供（落在会话目录内）；
        `.locks`（工作区 writer 租约）与 supervisor 不属于会话产物；
        与平台条目重复的 `extra_entries` rel 去重（平台条目优先）。
        """
        d = self._session_dir(session_id)
        safe = _safe_id(session_id)
        by_rel: dict[str, SessionEntry] = {}
        for fname in (META_FILENAME, DB_FILENAME):
            path = d / fname
            if path.is_file():
                by_rel[f"{safe}/{fname}"] = SessionEntry(
                    f"{safe}/{fname}", path)
        attachments = d / ATTACHMENTS_DIRNAME
        if attachments.is_dir():
            for path in sorted(attachments.rglob("*")):
                if not path.is_file():
                    continue
                rel = (f"{safe}/{ATTACHMENTS_DIRNAME}/"
                       f"{path.relative_to(attachments).as_posix()}")
                by_rel[rel] = SessionEntry(rel, path)
        if self._extra_entries is not None:
            for rel, path in (self._extra_entries(
                    self.sessions_dir, session_id) or []):
                rel_text = str(rel)
                if rel_text.split("/", 1)[0] in (".locks", "supervisor"):
                    continue
                if rel_text in by_rel:
                    continue
                by_rel[rel_text] = SessionEntry(rel_text, Path(path))
        return sorted(by_rel.values(), key=lambda e: e.rel)

    def session_files(self, session_id: str) -> list[Path]:
        return [e.path for e in self.session_entries(session_id)]

    def _snapshot_db(self, session_id: str
                     ) -> tuple[Path, tempfile.TemporaryDirectory] | None:
        """生成 session.db 的一致性快照（SQLite backup；含 WAL 已提交内容）。

        复制/移动绝不直接拷 `session.db`：源库可能仍有 WAL/活跃连接；
        backup API 给出事务一致快照，后续仍走 `copy_session_entries` 的
        sha256/回滚语义。
        """
        db_path = self._db_path(session_id)
        if not db_path.is_file():
            return None
        tmpdir = tempfile.TemporaryDirectory(
            prefix="sqlite-copy-", dir=str(self.sessions_dir.parent))
        snap_path = Path(tmpdir.name) / DB_FILENAME
        source = _connect(db_path, read_only=True)
        if source is None:
            tmpdir.cleanup()
            return None
        try:
            target = sqlite3.connect(str(snap_path))
            try:
                source.backup(target)
            finally:
                target.close()
        except BaseException:
            tmpdir.cleanup()
            raise
        finally:
            source.close()
        return snap_path, tmpdir

    @staticmethod
    def _remove_sqlite_tail(session_id_dir: Path) -> None:
        """移动后清理 SQLite 附属文件（否则空目录残留）。"""
        for name in (DB_FILENAME + "-wal", DB_FILENAME + "-shm",
                     DB_FILENAME + "-journal"):
            path = session_id_dir / name
            if path.is_file():
                try:
                    path.unlink()
                except OSError:
                    pass

    def clone_session_storage(
            self, source_id: str, target_id: str, *,
            through_seq: int | None = None) -> CloneStorageResult:
        """平台存储克隆：head=SQLite backup；prefix=schema+raw events SQL。

        - `through_seq=None`：完整 DB 一致性 backup（当前 schema/索引/
          user_version；不复制 meta cache/attachments/sidecars/.locks）；
        - `through_seq=int`：仅当前 schema + `events` prefix（raw SQL 复制
          `seq <= through_seq`，不经过 Python JSON 解码/编码；不复制
          session_meta/session_state/session_derived；空 prefix=0 事件）；
        - staging 目录（sessions_dir 外同卷隐藏目录）构建/校验后原子落位；
          失败清理 staging/不留半套；源只读连接；不写源 meta/lease；
          目标已存在/路径非法/负 through_seq fail-visible。
        """
        src = _validate_clone_session_id(source_id, role="源")
        dst = _validate_clone_session_id(target_id, role="目标")
        seq = _validate_clone_through_seq(through_seq)
        self._raise_if_legacy(src)
        source_db = self._db_path(src)
        if not source_db.is_file():
            raise FileNotFoundError(f"源会话不存在：{src}")
        target_dir = self._session_dir(dst)
        if target_dir.exists():
            raise FileExistsError(f"目标会话已存在：{dst}")
        with self._reserve_lock:
            if dst in self._reserved:
                raise FileExistsError(f"目标会话已存在：{dst}")
        staging_dir = _make_clone_staging_dir(self.sessions_dir)
        published = False
        try:
            staging_db = staging_dir / DB_FILENAME
            if seq is None:
                events_copied, max_seq, source_head = _clone_sqlite_head(
                    source_db, staging_db)
            else:
                events_copied, max_seq, source_head = _clone_sqlite_prefix(
                    source_db, staging_db, seq)
            _validate_clone_sqlite_db(
                staging_db, prefix=seq is not None, through_seq=seq,
                events_copied=events_copied, max_seq=max_seq)
            size_bytes = int(staging_db.stat().st_size)
            _publish_clone_directory(staging_dir, target_dir)
            published = True
            return CloneStorageResult(
                source_id=src, target_id=dst, through_seq=seq,
                events_copied=events_copied, max_seq=max_seq,
                schema_version=DB_SCHEMA_VERSION,
                source_head=source_head, size_bytes=size_bytes)
        except BaseException:
            if published:
                shutil.rmtree(target_dir, ignore_errors=True)
            shutil.rmtree(staging_dir, ignore_errors=True)
            raise

    def finalize_cloned_session(self, staging_id: str,
                                target_id: str) -> None:
        """把隐藏 staging 会话原子发布为最终 `target_id`（SQLite 后端）。

        发布前从 staging DB 派生目标 A 类 cache（`session.meta.json`），
        并校验目标 `session_meta` 行存在 / schema 当前 / 外键为空；
        任何失败发生在目录 rename 之前，不暴露最终 sid。rename 失败不删
        staging（由调用方统一清理）。
        """
        src = _validate_clone_session_id(staging_id, role="staging")
        dst = _validate_clone_session_id(target_id, role="目标")
        if src == dst:
            raise ValueError(f"staging 与目标 session_id 不能相同：{src!r}")
        staging_dir = self._session_dir(src)
        target_dir = self._session_dir(dst)
        if not staging_dir.is_dir():
            raise FileNotFoundError(f"staging 会话不存在：{src}")
        staging_db = staging_dir / DB_FILENAME
        if not staging_db.is_file():
            raise SessionCloneError(f"staging 缺少 session.db：{src}")
        if target_dir.exists():
            raise FileExistsError(f"目标会话已存在：{dst}")
        conn = _connect(staging_db, read_only=True)
        if conn is None:
            raise SessionCloneError(f"staging session.db 不可读：{src}")
        try:
            _validate_or_init_schema(conn, read_only=True)
            row = _select_meta(conn, dst)
            if row is None:
                raise SessionCloneError(
                    f"staging DB 缺少目标 session_meta 行：{dst}")
            fk_rows = conn.execute("PRAGMA foreign_key_check").fetchall()
            if fk_rows:
                raise SessionCloneError(
                    f"staging DB 外键校验失败：{dst}")
            payload = _meta_payload_from_row(row)
        finally:
            conn.close()
        _write_meta_atomic(staging_dir / META_FILENAME, payload)
        _publish_clone_directory(staging_dir, target_dir)
        with self._reserve_lock:
            self._reserved.discard(dst)

    def copy_to(self, session_id: str, target: "Any", *,
                move: bool = False) -> dict:
        """复制/移动会话产物（DB 走一致性快照；目标不覆盖）。"""
        self._raise_if_legacy(str(session_id))
        entries = self.session_entries(session_id)
        if not entries:
            return {"ok": False, "reason": "missing", "copied": [],
                    "moved": False}
        tmpdir: tempfile.TemporaryDirectory | None = None
        try:
            snapshot = self._snapshot_db(session_id)
            copy_entries = entries
            if snapshot is not None:
                snap_path, tmpdir = snapshot
                db_rel = f"{_safe_id(session_id)}/{DB_FILENAME}"
                copy_entries = [
                    (SessionEntry(e.rel, snap_path) if e.rel == db_rel
                     else e)
                    for e in entries]
            result = copy_session_entries(
                copy_entries, target.sessions_dir, move=False)
            if not result.get("ok"):
                return result
            if move:
                remove_session_entries(entries, self.sessions_dir)
                session_dir = self._session_dir(session_id)
                self._remove_sqlite_tail(session_dir)
                try:
                    session_dir.rmdir()
                except OSError:
                    pass
                _prune_empty_parents(self.sessions_dir, [session_dir])
                if any(e.path.exists() for e in entries):
                    # 源不可删（活跃连接/占用）⇒ 目标回滚，保持 move 原子
                    # （不允许“目标已复制但源仍在”的半移动）。
                    copied_rels = [rel for rel, _sha in
                                   (result.get("copied") or [])]
                    remove_session_entries(
                        [SessionEntry(rel, target.sessions_dir / rel)
                         for rel in copied_rels],
                        target.sessions_dir)
                    return {"ok": False, "reason": "io-error",
                            "copied": [], "moved": False}
                result["moved"] = True
            return result
        except (OSError, sqlite3.Error):
            return {"ok": False, "reason": "io-error", "copied": [],
                    "moved": False}
        finally:
            if tmpdir is not None:
                tmpdir.cleanup()

    def delete(self, session_id: str) -> bool:
        """删除会话目录（meta + db + WAL/SHM + attachments/uploads + .state + 声明条目）。

        bool 契约不变：返回是否删掉了**至少一个**产物。失败不再静默：
        - 目录/条目被占用（Windows WinError 32/5）⇒ ``RuntimeWarning``
          理由 ``busy``；目录仍存在 ⇒ ``False``（不谎报成功）；
        - 目标本来就不存在 ⇒ ``RuntimeWarning`` 理由 ``missing``，``False``；
        - 其他 ``OSError`` ⇒ ``RuntimeWarning`` 理由 ``io-error``；
        - 旁路产物枚举/删除未完成 ⇒ 同样告警且 ``False``（不能证明删净）。
        """
        self._raise_if_legacy(str(session_id))
        d = self._session_dir(session_id)
        removed = 0
        dir_existed = d.is_dir()
        if dir_existed:
            try:
                had_any = any(d.iterdir())
                shutil.rmtree(d)
                removed += 1 if had_any else 0
            except OSError as exc:  # 占用/权限/IO：不再静默吞
                warnings.warn(
                    f"[sqlite-session] 会话目录删除未完成（{session_id}）："
                    f"{_delete_oserror_reason(exc)}"
                    f"（{type(exc).__name__}: {exc}）",
                    RuntimeWarning, stacklevel=2)
        extra_left = False
        if self._extra_entries is not None:
            try:
                extra = [SessionEntry(str(rel), Path(path))
                         for rel, path in (self._extra_entries(
                             self.sessions_dir, session_id) or [])]
            except Exception as exc:  # noqa: BLE001 —— 清理路径可见告警
                warnings.warn(
                    f"[sqlite-session] 会话旁路产物枚举失败（{session_id}）："
                    f"{exc}", RuntimeWarning, stacklevel=2)
                extra = []
                extra_left = True   # 无法证明已清干净 ⇒ 不得报成功
            removed += remove_session_entries(extra, self.sessions_dir)
            leftover = [e.rel for e in extra if e.path.exists()]
            if leftover:
                extra_left = True
                warnings.warn(
                    f"[sqlite-session] 会话旁路产物删除未完成（{session_id}）："
                    f"io-error（仍存在 {len(leftover)} 项："
                    f"{leftover[:3]}）", RuntimeWarning, stacklevel=2)
        _prune_empty_parents(self.sessions_dir, [d])
        if d.exists() or extra_left:
            # 目录/产物仍在（活跃连接/占用）⇒ 删除失败 fail-visible，不谎报。
            return False
        if not dir_existed and removed == 0:
            warnings.warn(
                f"[sqlite-session] 删除会话 {session_id}：目标不存在"
                f"（missing；可能已删除或从未创建）",
                RuntimeWarning, stacklevel=2)
            return False
        return removed > 0
