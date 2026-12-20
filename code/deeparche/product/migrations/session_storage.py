"""0.50.10 File 会话 → per-session SQLite 迁移（产品层核心与 CLI）。

定位（DEC-000140 / PLAN-000446 / OUT-000705 / OUT-000708）：

- **只作为显式迁移工具**：读取 0.50.10 File 后端的物理格式
  （``<sid>/events.jsonl`` / ``events.jsonl.N`` / ``events.jsonl.index`` /
  ``session.json`` / ``attachments/`` / sibling ``<sid>.state`` /
  workspace ``uploads/<sid>``），写入新 SQLite 存储
  （``session.meta.json`` + ``session.db`` + ``attachments/`` +
  会话内 ``.state/`` + ``attachments/uploads/``）；
- **不进入新运行时主路径**：新运行时（``SqliteSessionStore``）遇到旧目录
  fail-visible 并提示运行本工具；本工具不在启动路径自动执行、不双写；
- **不伪造字段**：旧索引有的字段原值迁移；能从旧 events/checkpoint/fork
  推导的新字段按旧历史自动填充；无法推导的字段显式 ``unknown`` / 失败；
- **逐会话原子迁移**：先写 staging → 校验 → 原子替换目标；失败不替换目标，
  不留下半迁移会话；旧文件默认移动到 ``.migration-backup/<run>/<sid>/``
  （``--delete-old`` 可显式删除）；
- **可重复执行**：目标已有 ``session.db`` ⇒ ``already_migrated``（跳过），
  残留旧文件按 ``--keep-old/--delete-old`` 收尾；
- **不建 workspace session-index / 不刷新索引 / 不改 WebUI**。

归属：``deeparche.product.migrations`` 产品迁移管理面（完整核心 + 产品 CLI
入口）；平台 ``orch`` 不保留 0.50.10 旧格式/版本迁移模块。``--workspace``
由产品层直接解析为 ``<workspace>/.deeparche/sessions``，不依赖全局 resolver。
静态迁移清单/元数据见 ``deeparche.product.migrations.registry``（只登记，
不自动执行；本模块不在导入时启动迁移）。

随发行包分发：``deeparche-migrate-sessions`` 控制台入口（product wheel）
或 ``python -m deeparche.product.migrations.session_storage``。

用法示例::

    deeparche-migrate-sessions --workspace <workspace> --dry-run --json
    deeparche-migrate-sessions --workspace <workspace> --keep-old
    deeparche-migrate-sessions --workspace <workspace> \\
        --output-dir <workspace>/.deeparche/sessions-migrated --json
    python -m deeparche.product.migrations.session_storage --sessions-dir <.../sessions> \\
        --uploads-dir <.../uploads> --session 96e971563930 \\
        --output-dir <isolated-target> --json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Mapping

from deeparche.core.atomic import replace_with_retry
from deeparche.llm.pricing import is_current_cost_schema
from deeparche.orch.session import (
    EventWrite,
    FileSessionStore,
    SessionDerivedWrite,
    SessionEntry,
    SessionIndexUnsupported,
    SessionMetaWrite,
    SessionSnapshot,
    SessionStateWrite,
    copy_session_entries,
    derive_session_fork,
    derive_session_identity,
    rebuild_cost_data,
    validate_session_id,
)
from deeparche.orch.sqlite_session import SqliteSessionStore
from deeparche.product.orch.paths import (
    ATTACHMENTS_DIRNAME,
    UPLOADS_DIRNAME,
    local_path,
    sessions_dir as _product_sessions_dir,
)
from deeparche.product.orch.session_store import make_legacy_file_store

#: 报告格式/版本（机器可读报告，不是会话 schema）。
MIGRATION_FORMAT = "session-storage-migration"
MIGRATION_VERSION = 2

#: 本工具读取的旧格式版本（与 0.50.10 File 后端物理格式绑定）。
LEGACY_FORMAT_VERSION = "0.50.10"

LEGACY_INDEX_FILENAME = "session.json"
LEGACY_EVENTS_FILENAME = "events.jsonl"
LEGACY_EVENTS_PREFIX = "events.jsonl."
BACKUP_DIRNAME = ".migration-backup"
STAGING_DIRNAME = ".migration-staging"
STATE_DIRNAME = ".state"
UPLOADS_META_FILENAME = ".input-attachment.json"
ASSET_STATE_REL = STATE_DIRNAME
ASSET_UPLOADS_REL = f"{ATTACHMENTS_DIRNAME}/{UPLOADS_DIRNAME}"

#: 迁移事件分批写入大小（单事务行数；避免整会话驻留内存）。
_EVENT_BATCH = 512

#: 0.50.10 session.json / meta 的已知字段（超出即 fail-visible，不猜测）。
_INDEX_TOP_KEYS = frozenset({
    "format", "meta", "system_prompt", "system_spec", "cost_data",
    "checkpoint", "fork",
})
_INDEX_META_KEYS = frozenset({
    "session_id", "role", "created_at", "last_active", "message_count",
    "count_is_estimate", "name",
})
_INDEX_FORK_KEYS = frozenset({
    "parent_session_id", "root_session_id", "from_event_id", "from_seq",
    "name",
})

#: 目标报告状态（dry-run 与实迁共用；dry-run 用 will_migrate）。
STATUS_WILL_MIGRATE = "will_migrate"
STATUS_MIGRATED = "migrated"
STATUS_ALREADY = "already_migrated"
STATUS_CONFLICT = "conflict"
STATUS_FAILED = "failed"


class MigrationError(RuntimeError):
    """迁移工具显式失败（不静默、不猜测、不替换目标）。"""


class MigrationConflict(MigrationError):
    """目标已存在/旧资产不可关联（报告 conflict，不覆盖、不伪造）。"""


# ============================================================
# 基础工具：校验 / 时间 / 哈希
# ============================================================

def _require_str(value: Any, what: str, *, default: str | None = None) -> str:
    if value is None and default is not None:
        return default
    if not isinstance(value, str):
        raise MigrationError(
            f"{what} 必须是字符串（实际 {type(value).__name__}）")
    return value


def _require_int(value: Any, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise MigrationError(f"{what} 必须是整数（实际 {type(value).__name__}）")
    return int(value)


def _require_float(value: Any, what: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise MigrationError(
            f"{what} 必须是数字（实际 {type(value).__name__}）")
    return float(value)


def _optional_float(value: Any, what: str) -> float | None:
    if value is None:
        return None
    return _require_float(value, what)


def _require_bool(value: Any, what: str) -> bool:
    if not isinstance(value, bool):
        raise MigrationError(
            f"{what} 必须是布尔值（实际 {type(value).__name__}）")
    return value


def _require_dict(value: Any, what: str, *,
                  allow_none: bool = False) -> dict:
    if value is None and allow_none:
        return {}
    if not isinstance(value, dict):
        raise MigrationError(
            f"{what} 必须是对象（实际 {type(value).__name__}）")
    return value


def _parse_iso_ts(value: Any) -> float | None:
    """旧事件 ``ts`` → epoch 秒；无法解析返回 None（调用方显式 unknown）。"""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _event_payload_ok(payload: Any) -> bool:
    return isinstance(payload, Mapping)


# ============================================================
# 旧格式扫描
# ============================================================

def _is_legacy_file_name(name: str) -> bool:
    return (name == LEGACY_INDEX_FILENAME
            or name == LEGACY_EVENTS_FILENAME
            or name.startswith(LEGACY_EVENTS_PREFIX))


def _legacy_files(directory: Path) -> list[Path]:
    """旧 File 会话的**内容/索引**文件（分段、稀疏索引、索引备份）。"""
    out: list[Path] = []
    for path in sorted(directory.iterdir()):
        if path.is_file() and _is_legacy_file_name(path.name):
            out.append(path)
    return out


def _unknown_entries(directory: Path) -> tuple[list[str], list[str]]:
    """返回 (未知文件, 未知目录)；``attachments/`` 是允许的 E 类目录。"""
    files: list[str] = []
    dirs: list[str] = []
    for path in sorted(directory.iterdir()):
        if path.is_file():
            if not _is_legacy_file_name(path.name) \
                    and not path.name.startswith("."):
                files.append(path.name)
            continue
        if path.is_dir() and path.name != ATTACHMENTS_DIRNAME:
            dirs.append(path.name)
    return files, dirs


def _has_legacy_events(directory: Path) -> bool:
    """是否存在事件段（``events.jsonl`` 或数字后缀 ``events.jsonl.N``）。

    ``events.jsonl.index`` / ``events.jsonl.index.corrupt.bak`` 是派生索引，
    不算事件内容；只有索引没有事件时不得伪造为空事件会话。
    """
    for path in directory.iterdir():
        if not path.is_file():
            continue
        if path.name == LEGACY_EVENTS_FILENAME:
            return True
        if path.name.startswith(LEGACY_EVENTS_PREFIX):
            suffix = path.name[len(LEGACY_EVENTS_PREFIX):]
            if suffix.isdigit():
                return True
    return False


@dataclass
class LegacyIndex:
    """旧 ``session.json`` 的已校验字段（原值，不做默认猜测）。"""

    name: str = ""
    role: str = "default"
    created_at: float | None = None
    last_active: float | None = None
    message_count: int | None = None
    count_is_estimate: bool = False
    system_prompt: str = ""
    system_spec: dict | None = None
    cost_data: dict = field(default_factory=dict)
    checkpoint: dict = field(default_factory=dict)
    fork: dict = field(default_factory=dict)
    derived: list[str] = field(default_factory=list)


def _read_legacy_index(path: Path, session_id: str) -> LegacyIndex:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise MigrationError(f"session.json 不可读/非法 JSON：{exc}") from exc
    if not isinstance(data, dict):
        raise MigrationError("session.json 顶层必须是对象")
    extra = sorted(set(data) - _INDEX_TOP_KEYS)
    if extra:
        raise MigrationError(f"session.json 存在未知顶层字段：{extra}")
    fmt = data.get("format")
    if fmt != "session-index":
        raise MigrationError(
            f"session.json 格式不受支持：{fmt!r}（只接受 'session-index'）")
    meta = data.get("meta")
    if not isinstance(meta, dict):
        raise MigrationError("session.json meta 必须是对象")
    extra_meta = sorted(set(meta) - _INDEX_META_KEYS)
    if extra_meta:
        raise MigrationError(f"session.json meta 存在未知字段：{extra_meta}")
    if meta.get("session_id") != session_id:
        raise MigrationError(
            f"session.json session_id={meta.get('session_id')!r} 与目录名 "
            f"{session_id!r} 不一致")
    if "count_is_estimate" not in meta:
        raise MigrationError(
            "session.json meta 缺少 count_is_estimate（旧索引不受支持）")

    index = LegacyIndex()
    index.name = _require_str(meta.get("name"), "meta.name", default="")
    index.role = _require_str(meta.get("role"), "meta.role",
                              default="default")
    index.created_at = _optional_float(meta.get("created_at"),
                                       "meta.created_at")
    index.last_active = _optional_float(meta.get("last_active"),
                                        "meta.last_active")
    count = meta.get("message_count")
    if count is not None:
        count = _require_int(count, "meta.message_count")
        if count < 0:
            raise MigrationError("meta.message_count 不能为负数")
    index.message_count = count
    index.count_is_estimate = _require_bool(
        meta.get("count_is_estimate"), "meta.count_is_estimate")

    system_prompt = data.get("system_prompt")
    if system_prompt is None:
        system_prompt = ""
        index.derived.append("system_prompt")
    index.system_prompt = _require_str(system_prompt, "system_prompt")

    system_spec = data.get("system_spec")
    index.system_spec = (None if system_spec is None
                         else _require_dict(system_spec, "system_spec"))

    cost_data = data.get("cost_data")
    if cost_data is None:
        index.derived.append("cost_data")
        index.cost_data = {}
    else:
        index.cost_data = _require_dict(cost_data, "cost_data")

    checkpoint = data.get("checkpoint")
    if checkpoint is None:
        index.derived.append("checkpoint")
        index.checkpoint = {}
    else:
        index.checkpoint = _require_dict(checkpoint, "checkpoint")

    fork = data.get("fork")
    if fork is None:
        index.fork = {}
    else:
        fork = _require_dict(fork, "fork")
        extra_fork = sorted(set(fork) - _INDEX_FORK_KEYS)
        if extra_fork:
            raise MigrationError(f"session.json fork 存在未知字段：{extra_fork}")
        normalized_fork = dict(fork)
        for key in ("parent_session_id", "root_session_id", "from_event_id",
                    "name"):
            value = fork.get(key)
            if value is None:
                normalized_fork[key] = ""
                index.derived.append("fork")
            else:
                normalized_fork[key] = _require_str(value, f"fork.{key}")
        from_seq = fork.get("from_seq")
        if from_seq is None:
            normalized_fork["from_seq"] = 0
            index.derived.append("fork")
        else:
            normalized_fork["from_seq"] = _require_int(from_seq,
                                                       "fork.from_seq")
        index.fork = normalized_fork

    if index.created_at is None:
        index.derived.append("created_at")
    if index.last_active is None:
        index.derived.append("last_active")
    if index.message_count is None:
        if not index.count_is_estimate:
            raise MigrationError(
                "meta.message_count 缺失且 count_is_estimate=false"
                "（无法推导精确计数）")
        index.message_count = -1
        index.derived.append("message_count")
    return index


@dataclass
class LegacyPlan:
    """单个旧会话目录的迁移计划（扫描阶段产物，不含 events 全量）。"""

    session_id: str
    directory: Path
    has_index: bool
    has_events: bool
    index: LegacyIndex | None
    legacy_files: list[Path]
    attachments: Path | None
    sidecar: Path | None
    uploads: Path | None
    unknown_files: list[str]
    unknown_dirs: list[str]


@dataclass
class EventScan:
    """流式扫描统计（写入 staging 与 dry-run 校验共用）。"""

    count: int = 0
    first_seq: int = 0
    last_seq: int = 0
    first_ts: str = ""
    last_ts: str = ""
    torn: int = 0
    seq_gaps: int = 0
    first_gap: int = 0
    latest_epoch_system: str = ""
    turn_events: list[dict] = field(default_factory=list)


def _iter_legacy_events(store: FileSessionStore, session_id: str,
                        torn: list[int]) -> Iterator[dict]:
    journal = store.open_journal(session_id, read_only=True)
    try:
        for event in journal.iter_events(torn=torn):
            yield event
    finally:
        journal.close()


def _scan_events(sessions_dir: Path, session_id: str, *,
                 sink: Any = None, collect_turns: bool = False,
                 batch_size: int = _EVENT_BATCH) -> EventScan:
    """流式读取旧 events；可选写入 staging journal（同一批数据）。"""
    store = make_legacy_file_store(sessions_dir)
    scan = EventScan()
    torn: list[int] = [0]
    batch: list[dict] = []
    previous = 0
    seen_ids: set[str] = set()

    def flush() -> None:
        nonlocal batch
        if sink is not None and batch:
            sink(batch)
            batch = []

    for event in _iter_legacy_events(store, session_id, torn):
        if not isinstance(event, dict):
            raise MigrationError("事件必须是 JSON 对象")
        event_id = event.get("event_id")
        kind = event.get("kind")
        seq = event.get("seq")
        if not isinstance(event_id, str) or not event_id:
            raise MigrationError("事件缺少 event_id")
        if event_id in seen_ids:
            raise MigrationError(f"事件 event_id 重复：{event_id!r}")
        seen_ids.add(event_id)
        if not isinstance(kind, str) or not kind:
            raise MigrationError(f"事件缺少 kind（seq={seq!r}）")
        if isinstance(seq, bool) or not isinstance(seq, int) or seq <= 0:
            raise MigrationError(f"事件 seq 非法：{seq!r}")
        if not _event_payload_ok(event.get("payload")):
            raise MigrationError(f"事件 payload 非对象（seq={seq}）")
        if previous and seq <= previous:
            raise MigrationError(
                f"事件 seq 非递增：{previous} -> {seq}（拒绝迁移损坏顺序）")
        if previous and seq != previous + 1:
            scan.seq_gaps += 1
            if not scan.first_gap:
                scan.first_gap = previous
        previous = seq
        scan.count += 1
        if not scan.first_seq:
            scan.first_seq = seq
        scan.last_seq = seq
        ts = event.get("ts")
        if isinstance(ts, str) and ts:
            if not scan.first_ts:
                scan.first_ts = ts
            scan.last_ts = ts
        if kind == "epoch":
            system = (event.get("payload") or {}).get("system")
            if isinstance(system, str) and system:
                scan.latest_epoch_system = system
        if collect_turns and kind == "turn":
            scan.turn_events.append(event)
        if sink is not None:
            batch.append(event)
            if len(batch) >= batch_size:
                flush()
    flush()
    scan.torn = int(torn[0])
    return scan


def _sidecar_for(sessions_dir: Path, session_id: str) -> Path | None:
    path = sessions_dir / f"{session_id}.state"
    return path if path.is_dir() else None


def _uploads_for(uploads_dir: Path | None, session_id: str) -> Path | None:
    if uploads_dir is None:
        return None
    path = uploads_dir / session_id
    return path if path.is_dir() else None


def _build_plan(sessions_dir: Path, directory: Path,
                uploads_dir: Path | None = None) -> LegacyPlan | None:
    """扫描一个目录；非会话目录返回 None（不静默丢任何旧会话）。"""
    session_id = directory.name
    legacy_files = _legacy_files(directory)
    has_events = _has_legacy_events(directory)
    index_path = directory / LEGACY_INDEX_FILENAME
    has_index = index_path.is_file()
    if not legacy_files and not has_events and not has_index:
        return None
    unknown_files, unknown_dirs = _unknown_entries(directory)
    index = (_read_legacy_index(index_path, session_id)
             if has_index else None)
    attachments = directory / ATTACHMENTS_DIRNAME
    return LegacyPlan(
        session_id=session_id,
        directory=directory,
        has_index=has_index,
        has_events=has_events,
        index=index,
        legacy_files=legacy_files,
        attachments=attachments if attachments.is_dir() else None,
        sidecar=_sidecar_for(sessions_dir, session_id),
        uploads=_uploads_for(uploads_dir, session_id),
        unknown_files=unknown_files,
        unknown_dirs=unknown_dirs,
    )


# ============================================================
# staging 写入 / 校验 / 安装
# ============================================================

def _derive_times(plan: LegacyPlan,
                  scan: EventScan) -> tuple[float, float, list[str]]:
    """created_at / last_active：旧索引原值优先，否则事件时间，最后文件 mtime。"""
    derived: list[str] = []
    files = [p for p in plan.legacy_files
             if p.name == LEGACY_EVENTS_FILENAME
             or p.name.startswith(LEGACY_EVENTS_PREFIX)]
    mtimes: list[float] = []
    for path in files:
        try:
            mtimes.append(path.stat().st_mtime)
        except OSError:
            pass
    try:
        dir_mtime = plan.directory.stat().st_mtime
    except OSError:
        dir_mtime = 0.0
    fallback = (min(mtimes) if mtimes else dir_mtime,
                max(mtimes) if mtimes else dir_mtime)
    created = (plan.index.created_at if plan.index is not None
               and plan.index.created_at is not None else None)
    last = (plan.index.last_active if plan.index is not None
            and plan.index.last_active is not None else None)
    if created is None:
        created = _parse_iso_ts(scan.first_ts)
        if created is None:
            created = fallback[0]
        derived.append("created_at")
    if last is None:
        last = _parse_iso_ts(scan.last_ts)
        if last is None:
            last = fallback[1]
        derived.append("last_active")
    return float(created), float(last), derived


def _expected_meta(*, session_id: str, name: str, role: str,
                   created: float, last_active: float,
                   message_count: int, estimate: bool,
                   checkpoint: dict, fork: dict) -> SessionMetaWrite:
    """旧索引/事件 → 平台 A 类写入 DTO（身份/fork 由平台公开派生函数给出）。"""
    identity = derive_session_identity(checkpoint)
    fork_values = derive_session_fork(fork)
    return SessionMetaWrite(
        session_id=session_id,
        name=name,
        role=role,
        agent_kind=identity.agent_kind,
        parent_session_id=identity.parent_session_id,
        root_session_id=identity.root_session_id,
        depth=int(identity.depth),
        agent=identity.agent,
        fork_parent_session_id=fork_values.fork_parent_session_id,
        fork_root_session_id=fork_values.fork_root_session_id,
        forked_from_event_id=fork_values.forked_from_event_id,
        forked_at_seq=int(fork_values.forked_at_seq),
        fork_name=fork_values.fork_name,
        created_at=float(created),
        last_active=float(last_active),
        message_count=int(message_count),
        count_is_estimate=bool(estimate),
    )


def _import_staging_id() -> str:
    """平台 import staging 的隐藏 id（与目标 id 解耦；`.migration-import-`）。"""
    return f".migration-import-{uuid.uuid4().hex}"


def _verify_staged(store: SqliteSessionStore, staging_id: str,
                   session_id: str, snapshot: SessionSnapshot) -> None:
    """用平台只读快照回读 staging，并逐字段与期望比较（fail-visible）。"""
    stored = store.read_staged_snapshot(staging_id, source_id=session_id)
    expected_values = snapshot.meta.to_dict()
    stored_meta = stored.meta.to_dict()
    if stored_meta != expected_values:
        diff = {key: (expected_values.get(key), stored_meta.get(key))
                for key in expected_values
                if expected_values.get(key) != stored_meta.get(key)}
        raise MigrationError(f"staging meta 校验失败：{diff}")
    if stored.state.system_prompt != snapshot.state.system_prompt:
        raise MigrationError("staging system_prompt 校验失败")
    if stored.state.system_spec != snapshot.state.system_spec:
        raise MigrationError("staging system_spec 校验失败")
    if stored.state.checkpoint != snapshot.state.checkpoint:
        raise MigrationError("staging checkpoint 校验失败")
    if stored.derived.cost_data != snapshot.derived.cost_data:
        raise MigrationError("staging cost_data 校验失败")


_SQLITE_HEADER = b"SQLite format 3\x00"


def _staging_artifacts(store: SqliteSessionStore,
                       staging_id: str) -> tuple[Path, Path]:
    """staging 目录顶层平台产物：DB 按 SQLite 文件头识别（不复制物理文件名）。"""
    session_dir = store.session_layout(staging_id).session_dir
    db_path: Path | None = None
    meta_path: Path | None = None
    for path in store.session_files(staging_id):
        if path.parent != session_dir or not path.is_file():
            continue
        try:
            with path.open("rb") as fh:
                header = fh.read(len(_SQLITE_HEADER))
        except OSError as exc:
            raise MigrationError(f"staging 产物不可读：{path}: {exc}") from exc
        if header == _SQLITE_HEADER:
            db_path = path
        else:
            meta_path = path
    if db_path is None or meta_path is None:
        raise MigrationError("staging 平台产物缺失（session.db/meta cache）")
    return db_path, meta_path


def _cleanup_staging(store: SqliteSessionStore, staging_id: str,
                     asset_stage_dir: Path | None) -> None:
    """失败/冲突后清理平台 staging 会话目录与产品资产 staging 目录。"""
    try:
        layout = store.session_layout(staging_id)
    except ValueError:
        return
    if layout.exists:
        shutil.rmtree(layout.session_dir, ignore_errors=True)
    if asset_stage_dir is not None:
        shutil.rmtree(asset_stage_dir, ignore_errors=True)


def _ensure_native_meta(store: SqliteSessionStore, session_id: str) -> bool:
    """幂等修复上次中断残留：DB 已是新格式但 meta cache 缺失/过期。

    返回 True 表示本次修复了 cache；False 表示原本一致。DB 损坏/缺失时
    抛异常（由调用方记为 failed，不静默当作已迁移）。
    """
    inspection = store.inspect_session_storage(session_id)
    if inspection.meta_cache == "ok":
        return False
    store.repair_meta_cache(session_id)
    inspection = store.inspect_session_storage(session_id)
    if inspection.meta_cache != "ok":
        raise MigrationError(
            f"session.meta.json 校验失败：cache={inspection.meta_cache!r}")
    return True


def _cost_needs_rebuild(index: LegacyIndex | None) -> bool:
    """旧 cost_data 缺失或非当前 schema ⇒ 需要从 events 重建（D 类派生）。"""
    if index is None:
        return True
    cost = index.cost_data
    return not (cost and is_current_cost_schema(cost.get("schema")))


def _repair_native_meta(store: SqliteSessionStore, session_id: str) -> str:
    """修复中断残留的 meta cache；返回 warning（无需修复时为空串）。"""
    if _ensure_native_meta(store, session_id):
        return "已从 session.db 修复 session.meta.json（上次中断残留）"
    return ""


def _event_write(event: Mapping) -> EventWrite:
    """旧 JSON 事件 → 平台事件写入 DTO（字段与 0.50.10 事件同形）。"""
    payload = event.get("payload")
    if not isinstance(payload, Mapping):
        raise MigrationError("事件 payload 必须是对象")
    return EventWrite(
        seq=int(event.get("seq")),
        event_id=str(event.get("event_id") or ""),
        kind=str(event.get("kind") or ""),
        payload=dict(payload),
        ts=str(event.get("ts") or ""),
    )


def _compare_events(sessions_dir: Path, plan: LegacyPlan,
                    stage_store: SqliteSessionStore,
                    staging_id: str) -> tuple[int, int]:
    """逐事件比较 source（可见语义）与 staging DB；返回 (count, torn)。"""
    source_store = make_legacy_file_store(sessions_dir)
    torn: list[int] = [0]
    stage_journal = stage_store.open_journal(staging_id, read_only=True)
    count = 0
    source_iter = _iter_legacy_events(source_store, plan.session_id, torn)
    stage_iter = stage_journal.iter_events()
    try:
        while True:
            try:
                expected = next(source_iter)
            except StopIteration:
                expected = None
            try:
                actual = next(stage_iter)
            except StopIteration:
                actual = None
            if expected is None and actual is None:
                break
            if expected is None or actual is None:
                raise MigrationError(
                    "事件数量不一致：source 与 staging 不能同时结束")
            expected_ts = str(expected.get("ts") or "")
            actual_ts = str(actual.get("ts") or "")
            for key, want, got in (
                    ("seq", expected.get("seq"), actual.get("seq")),
                    ("event_id", expected.get("event_id"),
                     actual.get("event_id")),
                    ("kind", expected.get("kind"), actual.get("kind")),
                    ("ts", expected_ts, actual_ts)):
                if want != got:
                    raise MigrationError(
                        f"事件字段不一致（seq={expected.get('seq')}，"
                        f"{key}）：{want!r} != {got!r}")
            if expected.get("payload") != actual.get("payload"):
                raise MigrationError(
                    f"事件 payload 不一致（seq={expected.get('seq')}）")
            count += 1
    finally:
        source_iter.close()
        stage_iter.close()
        stage_journal.close()
    return count, int(torn[0])


def _copy_attachments_to_stage(plan: LegacyPlan, stage_dir: Path,
                               attachments_name: str) -> dict:
    if plan.attachments is None:
        return {"files": 0, "bytes": 0, "copied": []}
    entries = []
    files = 0
    size = 0
    for path in sorted(plan.attachments.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(plan.attachments).as_posix()
        entries.append(SessionEntry(f"{attachments_name}/{rel}", path))
        files += 1
        size += path.stat().st_size
    result = copy_session_entries(entries, stage_dir)
    if not result.get("ok"):
        raise MigrationError(
            f"attachments 复制失败：{result.get('reason')}")
    return {"files": files, "bytes": size,
            "copied": list(result.get("copied") or [])}


def _iter_plain_files(source: Path) -> Iterator[tuple[Path, Path]]:
    """递归列出文件 (rel, path)；symlink/特殊文件显式拒绝（不跟随、不复制）。"""
    if source.is_symlink():
        raise MigrationConflict(f"旧状态目录是 symlink（拒绝迁移）：{source}")
    for path in sorted(source.rglob("*")):
        rel = path.relative_to(source)
        if path.is_symlink():
            raise MigrationConflict(f"旧状态目录含 symlink（拒绝迁移）：{path}")
        if path.is_dir():
            continue
        if not path.is_file():
            raise MigrationConflict(f"旧状态目录含特殊文件（拒绝迁移）：{path}")
        yield rel, path


def _state_scan(source: Path) -> dict:
    files = 0
    size = 0
    for _rel, path in _iter_plain_files(source):
        files += 1
        size += path.stat().st_size
    return {"files": files, "bytes": size}


def _copy_state_to_stage(source: Path, target: Path) -> dict:
    """复制旧 sibling ``<sid>.state`` 到 staging 的会话内 ``.state/``。"""
    if source.is_symlink() or not source.is_dir():
        raise MigrationConflict(f"旧 .state 不是普通目录：{source}")
    target.mkdir(parents=True, exist_ok=True)
    files = 0
    size = 0
    for rel, path in _iter_plain_files(source):
        dst = target / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, dst)
        if dst.stat().st_size != path.stat().st_size:
            raise MigrationError(f".state 复制大小不一致：{path} -> {dst}")
        files += 1
        size += path.stat().st_size
    return {"files": files, "bytes": size, "target": str(target)}


def _canonical_upload_relative(session_id: str, attachment_id: str,
                               safe_name: str) -> str:
    """新运行时 InputAttachmentRef 的 workspace 相对路径（产品当前布局）。"""
    sessions_rel = _product_sessions_dir("").as_posix()
    return (f"{sessions_rel}/{session_id}/{ATTACHMENTS_DIRNAME}/"
            f"{UPLOADS_DIRNAME}/{attachment_id}/{safe_name}")


def _validate_uploads_meta(meta_path: Path, adir: Path, session_id: str,
                           *, verify_sha256: bool) -> tuple[dict, Path]:
    try:
        raw = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise MigrationConflict(
            f"uploads 附件元数据不可读/非法 JSON：{meta_path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise MigrationConflict(f"uploads 附件元数据顶层必须是对象：{meta_path}")
    schema = raw.get("schema")
    if schema != 1:
        raise MigrationConflict(
            f"uploads 附件元数据 schema 不支持：{meta_path}"
            f"（schema={schema!r}，只接受 1）")
    attachment_id = str(raw.get("attachment_id") or "")
    if attachment_id != adir.name:
        raise MigrationConflict(
            f"uploads 附件 id 与目录不一致：{meta_path}"
            f"（attachment_id={attachment_id!r}）")
    if str(raw.get("session_id") or "") != session_id:
        raise MigrationConflict(
            f"uploads 附件不属于会话 {session_id}：{meta_path}"
            f"（session_id={raw.get('session_id')!r}）")
    safe_name = str(raw.get("safe_name") or "")
    if (not safe_name or safe_name in (".", "..")
            or "/" in safe_name or "\\" in safe_name
            or Path(safe_name).name != safe_name):
        raise MigrationConflict(
            f"uploads 附件 safe_name 非法：{meta_path}（{safe_name!r}）")
    if not isinstance(raw.get("relative_path"), str) \
            or not isinstance(raw.get("work_dir"), str):
        raise MigrationConflict(
            f"uploads 附件缺少 relative_path/work_dir：{meta_path}")
    payload = adir / safe_name
    if payload.is_symlink() or not payload.is_file():
        raise MigrationConflict(
            f"uploads 附件载荷缺失/非普通文件：{payload}")
    size = raw.get("size_bytes")
    if isinstance(size, bool) or not isinstance(size, int) or size < 0:
        raise MigrationConflict(
            f"uploads 附件 size_bytes 非法：{meta_path}（{size!r}）")
    actual_size = payload.stat().st_size
    if actual_size != size:
        raise MigrationConflict(
            f"uploads 附件大小不一致：{payload}（meta={size} actual={actual_size}）")
    digest = raw.get("sha256")
    if not isinstance(digest, str) or not digest:
        raise MigrationConflict(f"uploads 附件缺少 sha256：{meta_path}")
    if verify_sha256 and _sha256_file(payload) != digest:
        raise MigrationConflict(f"uploads 附件 sha256 不一致：{payload}")
    if str(raw.get("status") or "") not in ("ready", "bound"):
        raise MigrationConflict(
            f"uploads 附件状态不支持：{meta_path}（status={raw.get('status')!r}）")
    return raw, payload


def _prepare_uploads(source: Path, session_id: str,
                     target: Path | None, *, work_dir_hint: Path | None,
                     verify_sha256: bool) -> dict:
    """校验旧 workspace uploads 并可复制到 staging（``target=None`` 只扫描）。

    目录结构按当前 InputAttachment：``<uploads>/<sid>/<att-id>/`` 内含
    ``.input-attachment.json`` + 载荷。元数据 ``relative_path`` 改写为新
    session-local 路径；``work_dir`` 在已知工作区时同步改写。未知/冲突显式
    失败（``MigrationConflict``），不猜测、不合并。
    """
    if source.is_symlink() or not source.is_dir():
        raise MigrationConflict(f"旧 uploads 会话目录不是普通目录：{source}")
    if target is not None:
        target.mkdir(parents=True, exist_ok=True)
    files = 0
    size = 0
    attachments = 0
    refs_rewritten = 0
    unsupported: list[dict] = []
    for entry in sorted(source.iterdir(), key=lambda p: p.name):
        if entry.is_symlink():
            raise MigrationConflict(f"旧 uploads 含 symlink（拒绝迁移）：{entry}")
        if entry.is_dir():
            meta_path = entry / UPLOADS_META_FILENAME
            if meta_path.is_symlink() or not meta_path.is_file():
                # 旧版本可能留下无元数据的附件目录：原样搬运（不伪造
                # schema/status/ref），报告中显式 unsupported。
                unsupported.append({
                    "attachment_id": entry.name,
                    "reason": "missing_metadata",
                })
                for rel, path in _iter_plain_files(entry):
                    files += 1
                    size += path.stat().st_size
                    if target is None:
                        continue
                    dst = target / entry.name / rel
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(path, dst)
                    if dst.stat().st_size != path.stat().st_size:
                        raise MigrationError(
                            f"uploads 复制大小不一致：{path} -> {dst}")
                continue
            meta, _payload = _validate_uploads_meta(
                meta_path, entry, session_id,
                verify_sha256=verify_sha256)
            patched = dict(meta)
            patched["relative_path"] = _canonical_upload_relative(
                session_id, entry.name, str(meta["safe_name"]))
            if work_dir_hint is not None:
                patched["work_dir"] = str(work_dir_hint)
            for rel, path in _iter_plain_files(entry):
                files += 1
                size += path.stat().st_size
                if target is None:
                    continue
                dst = target / entry.name / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                if path == meta_path:
                    dst.write_text(
                        json.dumps(patched, ensure_ascii=False, indent=2,
                                   sort_keys=True),
                        encoding="utf-8")
                else:
                    shutil.copy2(path, dst)
                    if dst.stat().st_size != path.stat().st_size:
                        raise MigrationError(
                            f"uploads 复制大小不一致：{path} -> {dst}")
            attachments += 1
            refs_rewritten += 1
            continue
        if entry.is_file():
            files += 1
            size += entry.stat().st_size
            if target is not None:
                shutil.copy2(entry, target / entry.name)
            continue
        raise MigrationConflict(f"旧 uploads 含特殊文件（拒绝迁移）：{entry}")
    return {"files": files, "bytes": size, "attachments": attachments,
            "refs_rewritten": refs_rewritten, "unsupported": unsupported,
            "target": str(target) if target is not None else ""}



def _stage_session(store: SqliteSessionStore, sessions_dir: Path,
                   plan: LegacyPlan, staging_id: str, *,
                   copy_attachments: bool, asset_stage_dir: Path | None,
                   want_sha256: bool,
                   work_dir_hint: Path | None) -> dict:
    """经平台公开 import API 写 staging 并校验；返回安装所需上下文。

    新目标格式的 snapshot/事件写入、schema/user_version/WAL/meta cache 校验
    全部由 ``SqliteSessionStore`` 公开 API 完成（本工具不接触连接/物理表 SQL）。
    资产（``.state``/``attachments/uploads``）是产品 E 类内容：输出模式随
    staging 目录一并发布；原地模式由产品 staging 目录单独安装。
    """
    sid = plan.session_id
    store.create_import_staging(staging_id)
    layout = store.session_layout(staging_id)
    stage_dir = layout.session_dir
    asset_base = stage_dir if copy_attachments else asset_stage_dir
    if asset_base is None:
        raise MigrationError("原地迁移缺少产品资产 staging 目录")

    index = plan.index
    base_cost = index.cost_data if index is not None else {}
    cost_is_current = not _cost_needs_rebuild(index)
    collect_turns = not cost_is_current

    def sink(batch: list[dict]) -> None:
        store.append_import_events(
            staging_id, [_event_write(event) for event in batch])

    scan = _scan_events(sessions_dir, sid, sink=sink,
                        collect_turns=collect_turns)

    created, last_active, time_derived = (_derive_times(plan, scan))
    derived: list[str] = list(dict.fromkeys(time_derived))
    unknown: list[str] = []

    if index is not None:
        name = index.name
        role = index.role
        message_count = int(index.message_count)
        estimate = index.count_is_estimate
        system_prompt = index.system_prompt
        if "system_prompt" in index.derived and scan.latest_epoch_system:
            system_prompt = scan.latest_epoch_system
        system_spec = index.system_spec
        checkpoint = index.checkpoint
        fork = index.fork
        cost_data = base_cost
        if not cost_is_current:
            cost_data = rebuild_cost_data({}, scan.turn_events)
            derived.append("cost_data")
        derived.extend(index.derived)
    else:
        name = ""
        role = "default"
        message_count = -1
        estimate = True
        system_prompt = scan.latest_epoch_system
        system_spec = None
        checkpoint = {}
        fork = {}
        cost_data = rebuild_cost_data({}, scan.turn_events)
        derived.extend(["session_id", "role", "name", "message_count",
                        "count_is_estimate", "cost_data"])
        if scan.latest_epoch_system:
            derived.append("system_prompt")
        else:
            unknown.append("system_prompt")
        unknown.extend(["name", "message_count", "system_spec", "checkpoint",
                        "identity", "fork"])

    snapshot = SessionSnapshot(
        meta=_expected_meta(
            session_id=sid, name=name, role=role, created=created,
            last_active=last_active, message_count=message_count,
            estimate=estimate, checkpoint=checkpoint, fork=fork),
        state=SessionStateWrite(
            system_prompt=system_prompt, system_spec=system_spec,
            checkpoint=checkpoint),
        derived=SessionDerivedWrite(cost_data=cost_data),
    )
    store.write_import_snapshot(staging_id, snapshot)
    _verify_staged(store, staging_id, sid, snapshot)

    compared, torn = _compare_events(sessions_dir, plan, store, staging_id)
    if compared != scan.count:
        raise MigrationError(
            f"staging 事件数不一致：source={scan.count} db={compared}")
    if torn != scan.torn:
        raise MigrationError(
            f"torn 行统计不一致：source={scan.torn} verify={torn}")

    store.validate_import_staging(staging_id, target_id=sid)
    stage_db, stage_meta = _staging_artifacts(store, staging_id)

    attachments = _copy_attachments_to_stage(
        plan, stage_dir, layout.attachments_dir.name) if copy_attachments else {
        "files": 0, "bytes": 0, "copied": []}
    if not copy_attachments and plan.attachments is not None:
        for path in plan.attachments.rglob("*"):
            if path.is_file():
                attachments["files"] += 1
                attachments["bytes"] += path.stat().st_size

    if copy_attachments and plan.uploads is not None \
            and plan.attachments is not None \
            and (plan.attachments / UPLOADS_DIRNAME).exists():
        raise MigrationConflict(
            "旧会话 attachments/uploads 与 workspace uploads 同时存在"
            "（无法判定唯一来源，拒绝合并）")

    state_info = {"files": 0, "bytes": 0, "target": ""}
    if plan.sidecar is not None:
        state_target = asset_base / STATE_DIRNAME
        if state_target.exists():
            raise MigrationConflict(f"staging .state 已存在：{state_target}")
        state_info = _copy_state_to_stage(plan.sidecar, state_target)

    uploads_info = {"files": 0, "bytes": 0, "attachments": 0,
                    "refs_rewritten": 0, "target": "",
                    "unsupported": []}
    if plan.uploads is not None:
        uploads_target = asset_base / ASSET_UPLOADS_REL
        if uploads_target.exists():
            raise MigrationConflict(
                f"staging uploads 已存在：{uploads_target}")
        uploads_info = _prepare_uploads(
            plan.uploads, sid, uploads_target,
            work_dir_hint=work_dir_hint, verify_sha256=want_sha256)

    record: dict[str, Any] = {
        "session_id": sid,
        "source": "session_index" if plan.has_index else "events_only",
        "events": {
            "count": scan.count,
            "first_seq": scan.first_seq,
            "last_seq": scan.last_seq,
            "seq_gaps": scan.seq_gaps,
            "first_gap_seq": scan.first_gap,
            "torn_dropped": scan.torn,
        },
        "fields": {
            "migrated": (["name", "role", "created_at", "last_active",
                          "message_count", "count_is_estimate",
                          "system_prompt", "system_spec", "checkpoint",
                          "fork", "events", "attachments"]
                         if index is not None else
                         ["events", "attachments"]),
            "derived": sorted(set(derived)),
            "unknown": sorted(set(unknown)),
        },
        "attachments": {"files": attachments["files"],
                        "bytes": attachments["bytes"]},
        "state": state_info,
        "uploads": uploads_info,
        "stage": {
            "dir": str(stage_dir),
            "db": str(stage_db),
            "meta": str(stage_meta),
            "event_count": compared,
        },
    }
    if want_sha256:
        record["sha256"] = {
            "session_json": (
                _sha256_file(plan.directory / LEGACY_INDEX_FILENAME)
                if plan.has_index else ""),
            "events": {p.name: _sha256_file(p) for p in plan.legacy_files
                       if p.name == LEGACY_EVENTS_FILENAME
                       or p.name.startswith(LEGACY_EVENTS_PREFIX)},
            "staging_db": _sha256_file(stage_db),
            "staging_meta": _sha256_file(stage_meta),
        }
    return record


def _install_asset_dirs(stage_dir: Path, target_dir: Path,
                        asset_rels: tuple[str, ...],
                        installed_dirs: list[Path],
                        created_dirs: list[Path]) -> None:
    for rel in asset_rels:
        source = stage_dir / rel
        if not source.exists():
            continue
        target = target_dir / rel
        if target.exists() or target.is_symlink():
            raise MigrationConflict(
                f"目标会话资产已存在（拒绝覆盖/合并）：{target}")
        missing: list[Path] = []
        current = target.parent
        while not current.exists() and current != current.parent:
            missing.append(current)
            current = current.parent
        for directory in reversed(missing):
            directory.mkdir()
            created_dirs.append(directory)
        replace_with_retry(source, target)
        installed_dirs.append(target)


def _rollback_asset_dirs(installed_dirs: list[Path],
                         created_dirs: list[Path]) -> None:
    """资产安装失败时回滚本次已安装目录（平台 DB/meta 尚未 finalize）。"""
    for path in reversed(installed_dirs):
        shutil.rmtree(path, ignore_errors=True)
    for path in reversed(created_dirs):
        try:
            path.rmdir()
        except OSError:
            pass


def _cleanup_asset_source(source: Path | None, session_id: str,
                          sessions_dir: Path, run_id: str, *,
                          keep_old: bool, backup_name: str) -> dict:
    """迁移成功后处理旧 sibling ``.state`` / workspace uploads 源目录。

    keep-old（默认）把旧目录移动到 ``.migration-backup/<run>/<sid>/<name>``；
    delete-old 显式删除。失败只告警（新目标已安装，不回滚）。
    """
    if source is None or not source.exists():
        return {"mode": "none", "backup_dir": "", "warnings": []}
    warnings: list[str] = []
    if keep_old:
        backup_dir = (sessions_dir / BACKUP_DIRNAME / run_id
                      / validate_session_id(session_id) / backup_name)
        try:
            backup_dir.parent.mkdir(parents=True, exist_ok=True)
            if backup_dir.exists():
                raise OSError(f"备份目标已存在：{backup_dir}")
            replace_with_retry(source, backup_dir)
        except OSError as exc:
            warnings.append(f"旧 {backup_name} 备份失败：{exc}")
            return {"mode": "keep", "backup_dir": "", "warnings": warnings}
        return {"mode": "backup", "backup_dir": str(backup_dir),
                "warnings": warnings}
    try:
        shutil.rmtree(source)
    except OSError as exc:
        warnings.append(f"旧 {backup_name} 删除失败：{exc}")
        return {"mode": "delete", "backup_dir": "",
                "warnings": warnings}
    return {"mode": "delete", "backup_dir": "", "warnings": warnings}


def _legacy_cleanup(files: list[Path], session_id: str,
                    sessions_dir: Path, run_id: str, *,
                    keep_old: bool) -> dict:
    """迁移成功后的旧文件收尾：默认移动到 .migration-backup（可回滚）。"""
    if not files:
        return {"mode": "none", "files": [], "backup_dir": "",
                "removed": [], "warnings": []}
    warnings: list[str] = []
    if keep_old:
        backup_dir = (sessions_dir / BACKUP_DIRNAME / run_id
                      / validate_session_id(session_id))
        try:
            backup_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return {"mode": "keep", "files": [], "backup_dir": "",
                    "removed": [],
                    "warnings": [f"旧文件备份目录创建失败：{exc}"]}
        moved: list[str] = []
        for path in files:
            try:
                replace_with_retry(path, backup_dir / path.name)
                moved.append(path.name)
            except OSError as exc:
                warnings.append(f"旧文件备份失败（{path.name}）：{exc}")
        return {"mode": "backup", "files": moved,
                "backup_dir": str(backup_dir), "removed": [],
                "warnings": warnings}
    removed: list[str] = []
    for path in files:
        try:
            path.unlink()
            removed.append(path.name)
        except OSError as exc:
            warnings.append(f"旧文件删除失败（{path.name}）：{exc}")
    return {"mode": "delete", "files": [], "backup_dir": "",
            "removed": removed, "warnings": warnings}


# ============================================================
# 单会话迁移 / 批量
# ============================================================

def _base_record(plan: LegacyPlan, status: str) -> dict:
    return {
        "session_id": plan.session_id,
        "status": status,
        "source": "session_index" if plan.has_index else "events_only",
        "directory": str(plan.directory),
        "events": {},
        "fields": {"migrated": [], "derived": [], "unknown": []},
        "attachments": {"files": 0, "bytes": 0},
        "state": {"files": 0, "bytes": 0, "target": "",
                  "status": "none"},
        "uploads": {"files": 0, "bytes": 0, "attachments": 0,
                    "refs_rewritten": 0, "target": "",
                    "status": "none", "unsupported": []},
        "legacy": {"files": [p.name for p in plan.legacy_files]},
        "error": "",
        "warnings": [],
        "elapsed_ms": 0.0,
    }


def _dry_run_record(plan: LegacyPlan, scan: EventScan,
                    state_info: dict, uploads_info: dict) -> dict:
    record = _base_record(plan, STATUS_WILL_MIGRATE)
    record["events"] = {
        "count": scan.count,
        "first_seq": scan.first_seq,
        "last_seq": scan.last_seq,
        "seq_gaps": scan.seq_gaps,
        "first_gap_seq": scan.first_gap,
        "torn_dropped": scan.torn,
    }
    record["fields"]["migrated"] = (
        ["name", "role", "created_at", "last_active", "message_count",
         "count_is_estimate", "system_prompt", "system_spec", "checkpoint",
         "fork", "events", "attachments"]
        if plan.has_index else ["events", "attachments"])
    _, _, time_derived = _derive_times(plan, scan)
    derived = list(time_derived)
    if plan.index is not None:
        derived.extend(plan.index.derived)
        if _cost_needs_rebuild(plan.index):
            derived.append("cost_data")
    else:
        derived.extend(["session_id", "role", "name", "message_count",
                        "count_is_estimate", "cost_data"])
        if scan.latest_epoch_system:
            derived.append("system_prompt")
    if plan.index is None:
        record["fields"]["unknown"] = [
            "name", "message_count", "system_spec", "checkpoint",
            "identity", "fork"]
        if not scan.latest_epoch_system:
            record["fields"]["unknown"].append("system_prompt")
    record["fields"]["derived"] = sorted(set(derived))
    record["state"] = state_info
    record["uploads"] = uploads_info
    return record


def _migrate_one(plan: LegacyPlan, *, sessions_dir: Path,
                 output_sessions_dir: Path | None,
                 target_store: SqliteSessionStore,
                 output_store: SqliteSessionStore | None,
                 stage_root: Path, keep_old: bool, run_id: str,
                 want_sha256: bool, work_dir_hint: Path | None) -> dict:
    start = time.perf_counter()
    record = _base_record(plan, STATUS_MIGRATED)
    staging_id = _import_staging_id()
    store = output_store if output_sessions_dir is not None else target_store
    assert store is not None
    asset_stage_dir = (
        stage_root / f"{validate_session_id(plan.session_id)}.assets"
        if output_sessions_dir is None else None)
    try:
        if plan.unknown_files or plan.unknown_dirs:
            raise MigrationError(
                "会话目录含未知文件/目录（拒绝静默丢弃）："
                f"files={plan.unknown_files} dirs={plan.unknown_dirs}")
        if not plan.has_events and not plan.has_index:
            raise MigrationError("既无 events.jsonl 也无 session.json")
        if output_sessions_dir is None:
            if plan.sidecar is not None \
                    and (plan.directory / STATE_DIRNAME).exists():
                raise MigrationConflict(
                    "目标 .state 已存在（拒绝覆盖/合并）："
                    f"{plan.directory / STATE_DIRNAME}")
            if plan.uploads is not None \
                    and (plan.directory / ASSET_UPLOADS_REL).exists():
                raise MigrationConflict(
                    "目标 attachments/uploads 已存在（拒绝覆盖/合并）："
                    f"{plan.directory / ASSET_UPLOADS_REL}")
        stage_record = _stage_session(
            store, sessions_dir, plan, staging_id,
            copy_attachments=output_sessions_dir is not None,
            asset_stage_dir=asset_stage_dir,
            want_sha256=want_sha256, work_dir_hint=work_dir_hint)
        record.update({
            "events": stage_record["events"],
            "fields": stage_record["fields"],
            "attachments": stage_record["attachments"],
            "state": dict(stage_record["state"]),
            "uploads": dict(stage_record["uploads"]),
        })
        record["state"]["status"] = (
            "migrated" if plan.sidecar is not None else "none")
        if plan.uploads is not None:
            record["uploads"]["status"] = (
                "migrated" if not record["uploads"].get("unsupported")
                else "partial")
        else:
            record["uploads"]["status"] = "none"
        asset_rels = tuple(
            rel for rel, source in (
                (ASSET_STATE_REL, plan.sidecar),
                (ASSET_UPLOADS_REL, plan.uploads))
            if source is not None)
        if output_sessions_dir is None:
            assert asset_stage_dir is not None
            installed_dirs: list[Path] = []
            created_dirs: list[Path] = []
            try:
                _install_asset_dirs(
                    asset_stage_dir, plan.directory, asset_rels,
                    installed_dirs, created_dirs)
                store.finalize_import(staging_id, plan.session_id)
            except BaseException:
                _rollback_asset_dirs(installed_dirs, created_dirs)
                raise
            record["target_dir"] = str(plan.directory)
            cleanup = _legacy_cleanup(
                plan.legacy_files, plan.session_id, sessions_dir, run_id,
                keep_old=keep_old)
            record["legacy"].update(cleanup)
            record["warnings"].extend(cleanup["warnings"])
            state_cleanup = _cleanup_asset_source(
                plan.sidecar, plan.session_id, sessions_dir, run_id,
                keep_old=keep_old, backup_name="state")
            uploads_cleanup = _cleanup_asset_source(
                plan.uploads, plan.session_id, sessions_dir, run_id,
                keep_old=keep_old, backup_name="uploads")
            record["state"]["cleanup"] = state_cleanup
            record["uploads"]["cleanup"] = uploads_cleanup
            record["warnings"].extend(state_cleanup["warnings"])
            record["warnings"].extend(uploads_cleanup["warnings"])
        else:
            store.finalize_import(staging_id, plan.session_id)
            record["target_dir"] = str(
                store.session_layout(plan.session_id).session_dir)
            record["state"]["cleanup"] = {
                "mode": "source_preserved", "backup_dir": "",
                "warnings": []}
            record["uploads"]["cleanup"] = {
                "mode": "source_preserved", "backup_dir": "",
                "warnings": []}
            record["legacy"].update({
                "mode": "source_preserved",
                "files": [p.name for p in plan.legacy_files],
                "backup_dir": "", "removed": [], "warnings": []})
        if want_sha256:
            stage_sha = stage_record.get("sha256") or {}
            record["sha256"] = {
                "source_session_json": stage_sha.get("session_json", ""),
                "source_events": stage_sha.get("events", {}),
                "target_db": stage_sha.get("staging_db", ""),
                "target_meta": stage_sha.get("staging_meta", ""),
            }
        record["elapsed_ms"] = round(
            (time.perf_counter() - start) * 1000, 2)
        return record
    except MigrationConflict as exc:
        _cleanup_staging(store, staging_id, asset_stage_dir)
        record["status"] = STATUS_CONFLICT
        record["error"] = f"{type(exc).__name__}: {exc}"
        record["elapsed_ms"] = round(
            (time.perf_counter() - start) * 1000, 2)
        return record
    except Exception as exc:  # noqa: BLE001 —— 单会话失败不影响其它会话
        _cleanup_staging(store, staging_id, asset_stage_dir)
        record["status"] = STATUS_FAILED
        record["error"] = f"{type(exc).__name__}: {exc}"
        record["elapsed_ms"] = round(
            (time.perf_counter() - start) * 1000, 2)
        return record


def _native_record(directory: Path, status: str,
                   output_sessions_dir: Path | None) -> dict:
    record = {
        "session_id": directory.name,
        "status": status,
        "source": "sqlite",
        "directory": str(directory),
        "events": {},
        "fields": {"migrated": [], "derived": [], "unknown": []},
        "attachments": {"files": 0, "bytes": 0},
        "state": {"files": 0, "bytes": 0, "target": "",
                  "status": "none"},
        "uploads": {"files": 0, "bytes": 0, "attachments": 0,
                    "refs_rewritten": 0, "target": "",
                    "status": "none", "unsupported": []},
        "legacy": {"files": [p.name for p in _legacy_files(directory)]},
        "error": "",
        "warnings": [],
        "elapsed_ms": 0.0,
    }
    if output_sessions_dir is not None:
        record["warnings"].append("源已是新格式；输出模式不复制原生会话")
    return record


def _native_assets(session_id: str, directory: Path, *,
                   state_source: Path | None,
                   uploads_source: Path | None,
                   sessions_dir: Path, stage_root: Path, dry_run: bool,
                   keep_old: bool, run_id: str,
                   work_dir_hint: Path | None,
                   want_sha256: bool) -> tuple[dict, dict, list[str], str]:
    """已迁移（native DB）会话的旧 sibling .state / workspace uploads 收尾。

    返回 (state_info, uploads_info, warnings, conflict_error)；conflict_error
    非空表示资产未迁移（目标已存在/旧 uploads 不支持），会话 DB 不受影响。
    """
    state_info = {"files": 0, "bytes": 0, "target": "",
                  "status": "none", "cleanup": {"mode": "none",
                                                "backup_dir": "",
                                                "warnings": []}}
    uploads_info = {"files": 0, "bytes": 0, "attachments": 0,
                    "refs_rewritten": 0, "target": "",
                    "status": "none", "unsupported": [],
                    "cleanup": {"mode": "none", "backup_dir": "",
                                "warnings": []}}
    warnings: list[str] = []
    if state_source is None and uploads_source is None:
        return state_info, uploads_info, warnings, ""
    if state_source is not None and (directory / STATE_DIRNAME).exists():
        return state_info, uploads_info, warnings, (
            "MigrationConflict: 目标 .state 已存在（拒绝覆盖/合并）："
            f"{directory / STATE_DIRNAME}")
    if uploads_source is not None \
            and (directory / ASSET_UPLOADS_REL).exists():
        return state_info, uploads_info, warnings, (
            "MigrationConflict: 目标 attachments/uploads 已存在"
            f"（拒绝覆盖/合并）：{directory / ASSET_UPLOADS_REL}")
    try:
        if dry_run:
            if state_source is not None:
                state_info.update(_state_scan(state_source))
                state_info["status"] = "will_move"
            if uploads_source is not None:
                uploads_info.update(_prepare_uploads(
                    uploads_source, session_id, None,
                    work_dir_hint=work_dir_hint,
                    verify_sha256=want_sha256))
                uploads_info["status"] = (
                    "will_move" if not uploads_info["unsupported"]
                    else "partial")
            return state_info, uploads_info, warnings, ""
        stage_dir = stage_root / f"{validate_session_id(session_id)}.assets"
        try:
            if state_source is not None:
                state_info.update(_copy_state_to_stage(
                    state_source, stage_dir / STATE_DIRNAME))
                state_info["status"] = "migrated"
            if uploads_source is not None:
                uploads_info.update(_prepare_uploads(
                    uploads_source, session_id,
                    stage_dir / ASSET_UPLOADS_REL,
                    work_dir_hint=work_dir_hint,
                    verify_sha256=want_sha256))
                uploads_info["status"] = (
                    "migrated" if not uploads_info["unsupported"]
                    else "partial")
            asset_rels = tuple(
                rel for rel, source in (
                    (ASSET_STATE_REL, state_source),
                    (ASSET_UPLOADS_REL, uploads_source))
                if source is not None)
            installed_dirs: list[Path] = []
            created_dirs: list[Path] = []
            try:
                _install_asset_dirs(
                    stage_dir, directory, asset_rels,
                    installed_dirs, created_dirs)
            except BaseException:
                for path in reversed(installed_dirs):
                    shutil.rmtree(path, ignore_errors=True)
                for path in reversed(created_dirs):
                    try:
                        path.rmdir()
                    except OSError:
                        pass
                raise
            state_info["cleanup"] = _cleanup_asset_source(
                state_source, session_id, sessions_dir, run_id,
                keep_old=keep_old, backup_name="state")
            uploads_info["cleanup"] = _cleanup_asset_source(
                uploads_source, session_id, sessions_dir, run_id,
                keep_old=keep_old, backup_name="uploads")
            warnings.extend(state_info["cleanup"]["warnings"])
            warnings.extend(uploads_info["cleanup"]["warnings"])
            return state_info, uploads_info, warnings, ""
        finally:
            shutil.rmtree(stage_dir, ignore_errors=True)
    except MigrationConflict as exc:
        return state_info, uploads_info, warnings, (
            f"{type(exc).__name__}: {exc}")
    except MigrationError as exc:
        return state_info, uploads_info, warnings, (
            f"{type(exc).__name__}: {exc}")


def _failed_record(session_id: str, directory: Path, error: str) -> dict:
    return {
        "session_id": session_id,
        "status": STATUS_FAILED,
        "source": "unknown",
        "directory": str(directory),
        "events": {},
        "fields": {"migrated": [], "derived": [], "unknown": []},
        "attachments": {"files": 0, "bytes": 0},
        "state": {"files": 0, "bytes": 0, "target": "",
                  "status": "none"},
        "uploads": {"files": 0, "bytes": 0, "attachments": 0,
                    "refs_rewritten": 0, "target": "",
                    "status": "none", "unsupported": []},
        "legacy": ({"files": [p.name for p in _legacy_files(directory)]}
                   if directory.is_dir() else {"files": []}),
        "error": error,
        "warnings": [],
        "elapsed_ms": 0.0,
    }


def _reject_output_path(source: Path, output: Path) -> None:
    """拒绝 output 与 source 相同或互相包含（sibling/源外任意路径允许）。"""
    source_resolved = source.resolve()
    output_resolved = output.resolve()
    sibling_example = (
        source_resolved.parent / f"{source_resolved.name}-migrated")
    if output_resolved == source_resolved:
        raise MigrationError(
            "输出目录不能与源 sessions 目录相同："
            f"source={source_resolved} output={output_resolved}；"
            f"合法 sibling 示例（同父目录不同子目录）：{sibling_example}")
    if output_resolved.is_relative_to(source_resolved):
        raise MigrationError(
            "输出目录不能与源 sessions 目录嵌套（输出位于源目录内）："
            f"source={source_resolved} output={output_resolved}；"
            f"合法 sibling 示例（同父目录不同子目录）：{sibling_example}")
    if source_resolved.is_relative_to(output_resolved):
        raise MigrationError(
            "输出目录不能与源 sessions 目录嵌套（源目录位于输出目录内）："
            f"source={source_resolved} output={output_resolved}；"
            f"合法 sibling 示例（同父目录不同子目录）：{sibling_example}")


def _scan_assets_index(source: Path, uploads_root: Path | None, *,
                       uploads_mode: str,
                       processed_ids: set[str],
                       selected_ids: set[str]) -> dict:
    """汇总 uploads/.state 与会话的关联；不移动/不猜测/不读取载荷。"""
    result: dict[str, Any] = {
        "mode": uploads_mode,
        "root": str(uploads_root) if uploads_root is not None else "",
        "processed": [],
        "orphans": [],
        "skipped": [],
        "unsupported": [],
        "state_orphans": [],
        "state_skipped": [],
    }
    if uploads_root is None:
        uploads_index_done = True
    elif not uploads_root.exists():
        result["mode"] = "missing"
        uploads_index_done = True
    elif uploads_root.is_symlink() or not uploads_root.is_dir():
        raise MigrationError(f"uploads 根路径不是普通目录：{uploads_root}")
    else:
        uploads_index_done = False
    source_ids = {d.name for d in source.iterdir() if d.is_dir()}
    if not uploads_index_done:
        for entry in sorted(uploads_root.iterdir(), key=lambda p: p.name):
            if entry.name.startswith("."):
                result["skipped"].append(
                    {"session_id": entry.name, "directory": str(entry),
                     "reason": "hidden"})
                continue
            if not entry.is_dir() or entry.is_symlink():
                result["unsupported"].append(
                    {"session_id": entry.name, "directory": str(entry),
                     "reason": "not_directory"})
                continue
            if entry.name in processed_ids:
                result["processed"].append(entry.name)
            elif entry.name in source_ids and selected_ids \
                    and entry.name not in selected_ids:
                result["skipped"].append(
                    {"session_id": entry.name, "directory": str(entry),
                     "reason": "not_selected"})
            elif entry.name in source_ids:
                result["unsupported"].append(
                    {"session_id": entry.name, "directory": str(entry),
                     "reason": "session_not_migratable"})
            else:
                result["orphans"].append(
                    {"session_id": entry.name, "directory": str(entry),
                     "reason": "no_session"})
    for entry in sorted(source.iterdir(), key=lambda p: p.name):
        if not entry.is_dir() or entry.is_symlink():
            continue
        if not entry.name.endswith(".state"):
            continue
        sid = entry.name[:-len(".state")]
        if sid in processed_ids:
            continue
        if sid in source_ids and selected_ids and sid not in selected_ids:
            result["state_skipped"].append(
                {"session_id": sid, "directory": str(entry),
                 "reason": "not_selected"})
        elif sid not in source_ids:
            result["state_orphans"].append(
                {"session_id": sid, "directory": str(entry),
                 "reason": "no_session"})
    return result


def migrate_sessions(sessions_dir: str | os.PathLike[str], *,
                     session_ids: list[str] | None = None,
                     output_sessions_dir: str | os.PathLike[str] | None = None,
                     uploads_dir: str | os.PathLike[str] | None = None,
                     uploads_mode: str = "not_provided",
                     workspace: str | os.PathLike[str] | None = None,
                     dry_run: bool = False, keep_old: bool = True,
                     want_sha256: bool = False) -> dict:
    """扫描/迁移一个 sessions 目录；返回机器可读报告（不抛单会话错误）。

    ``uploads_dir`` 显式指认旧 0.50.10 workspace uploads root；``--workspace``
    产品入口自动传入 ``<workspace>/.deeparche/uploads``，``--sessions-dir``
    高级入口不猜布局（缺省报告 not_provided）。``workspace`` 仅用于把
    InputAttachment 的 ``relative_path/work_dir`` 改写为当前产品布局。
    """
    source = Path(sessions_dir)
    if not source.is_dir():
        raise MigrationError(f"sessions 目录不存在：{source}")
    output = (Path(output_sessions_dir)
              if output_sessions_dir is not None else None)
    uploads_root = Path(uploads_dir) if uploads_dir is not None else None
    if uploads_root is not None and uploads_mode == "not_provided":
        uploads_mode = "explicit"
    if output is not None:
        _reject_output_path(source, output)
        if not dry_run:
            output.mkdir(parents=True, exist_ok=True)

    workspace_path = Path(workspace) if workspace is not None else None
    if workspace_path is None and source.parent.name == ".deeparche":
        workspace_path = source.parent.parent
    work_dir_hint = workspace_path
    if output is not None:
        work_dir_hint = (output.parent.parent
                         if output.parent.name == ".deeparche" else None)

    started = time.perf_counter()
    run_id = (f"{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}"
              f"-{uuid.uuid4().hex[:8]}")
    stage_root: Path | None = None
    if not dry_run:
        stage_base = output if output is not None else source
        stage_root = stage_base / STAGING_DIRNAME / run_id
        stage_root.mkdir(parents=True, exist_ok=True)
    target_store = SqliteSessionStore(source)
    output_store = (SqliteSessionStore(output)
                    if output is not None and output.is_dir() else None)

    wanted = [str(sid) for sid in (session_ids or []) if str(sid)]
    wanted_set = set(wanted)
    records: list[dict] = []
    ignored = 0
    seen: set[str] = set()
    processed_ids: set[str] = set()
    dirs = sorted((d for d in source.iterdir() if d.is_dir()),
                  key=lambda p: p.name)
    try:
        for directory in dirs:
            name = directory.name
            if not directory.is_dir():
                ignored += 1
                continue
            if name in (".locks", STAGING_DIRNAME, BACKUP_DIRNAME) \
                    or name.startswith("."):
                ignored += 1
                continue
            if wanted_set and name not in wanted_set:
                continue
            try:
                validate_session_id(name)
            except ValueError as exc:
                records.append(_failed_record(
                    name, directory, f"{type(exc).__name__}: {exc}"))
                seen.add(name)
                continue
            if name.endswith(".state") \
                    and not target_store.session_layout(name).native \
                    and not (directory / LEGACY_INDEX_FILENAME).is_file() \
                    and not _has_legacy_events(directory):
                ignored += 1
                continue
            native = target_store.session_layout(name).native
            if native:
                record = _native_record(directory, STATUS_ALREADY, output)
                if output is None:
                    state_info, uploads_info, warnings, asset_error = \
                        _native_assets(
                            name, directory,
                            state_source=_sidecar_for(source, name),
                            uploads_source=_uploads_for(uploads_root, name),
                            sessions_dir=source, stage_root=stage_root,
                            dry_run=dry_run, keep_old=keep_old,
                            run_id=run_id, work_dir_hint=work_dir_hint,
                            want_sha256=want_sha256)
                    record["state"] = state_info
                    record["uploads"] = uploads_info
                    record["warnings"].extend(warnings)
                    if asset_error:
                        record["status"] = STATUS_CONFLICT
                        record["error"] = asset_error
                else:
                    record["warnings"].append(
                        "输出模式不复制原生会话的 .state/uploads")
                if output is None and not dry_run:
                    try:
                        warning = _repair_native_meta(target_store, name)
                    except Exception as exc:  # noqa: BLE001
                        records.append(_failed_record(
                            name, directory,
                            "修复 session.meta.json 失败："
                            f"{type(exc).__name__}: {exc}"))
                        seen.add(name)
                        continue
                    if warning:
                        record["warnings"].append(warning)
                    cleanup = _legacy_cleanup(
                        _legacy_files(directory), name, source, run_id,
                        keep_old=keep_old)
                    record["legacy"].update(cleanup)
                    record["warnings"].extend(cleanup["warnings"])
                records.append(record)
                seen.add(name)
                if record["status"] != STATUS_CONFLICT:
                    processed_ids.add(name)
                continue
            try:
                plan = _build_plan(source, directory, uploads_root)
            except (MigrationError, OSError, SessionIndexUnsupported) as exc:
                records.append(_failed_record(
                    name, directory, f"{type(exc).__name__}: {exc}"))
                seen.add(name)
                continue
            if plan is None:
                ignored += 1
                continue
            target_native = (
                native if output is None
                else (output_store is not None
                      and output_store.session_layout(name).native))
            if target_native:
                if output is None:
                    record = _native_record(
                        directory, STATUS_ALREADY, output)
                    if not dry_run:
                        try:
                            warning = _repair_native_meta(target_store, name)
                        except Exception as exc:  # noqa: BLE001
                            records.append(_failed_record(
                                name, directory,
                                "修复 session.meta.json 失败："
                                f"{type(exc).__name__}: {exc}"))
                            seen.add(name)
                            continue
                        if warning:
                            record["warnings"].append(warning)
                        cleanup = _legacy_cleanup(
                            plan.legacy_files, name, source, run_id,
                            keep_old=keep_old)
                        record["legacy"].update(cleanup)
                        record["warnings"].extend(cleanup["warnings"])
                    records.append(record)
                else:
                    record = _base_record(plan, STATUS_ALREADY)
                    record["warnings"].append(
                        "目标已存在 session.db（跳过；不覆盖）")
                    records.append(record)
                seen.add(name)
                continue
            if output is not None:
                target_dir = (output_store.session_layout(name).session_dir
                              if output_store is not None
                              else output / validate_session_id(name))
                if target_dir.exists():
                    record = _base_record(plan, STATUS_CONFLICT)
                    record["error"] = f"目标目录已存在：{target_dir}"
                    records.append(record)
                    seen.add(name)
                    continue
            if dry_run:
                try:
                    if plan.unknown_files or plan.unknown_dirs:
                        raise MigrationError(
                            "会话目录含未知文件/目录（拒绝静默丢弃）："
                            f"files={plan.unknown_files} "
                            f"dirs={plan.unknown_dirs}")
                    if output is None:
                        for source_path, rel in (
                                (plan.sidecar, STATE_DIRNAME),
                                (plan.uploads, ASSET_UPLOADS_REL)):
                            if source_path is not None \
                                    and (plan.directory / rel).exists():
                                raise MigrationConflict(
                                    f"目标会话资产已存在（拒绝覆盖/合并）："
                                    f"{plan.directory / rel}")
                    scan = _scan_events(source, name)
                    state_info = {"files": 0, "bytes": 0, "target": "",
                                  "status": "none"}
                    if plan.sidecar is not None:
                        state_info.update(_state_scan(plan.sidecar))
                        state_info["status"] = "will_move"
                    uploads_info = {"files": 0, "bytes": 0,
                                    "attachments": 0,
                                    "refs_rewritten": 0, "target": "",
                                    "status": "none", "unsupported": []}
                    if plan.uploads is not None:
                        uploads_info.update(_prepare_uploads(
                            plan.uploads, name, None,
                            work_dir_hint=work_dir_hint,
                            verify_sha256=want_sha256))
                        uploads_info["status"] = (
                            "will_move" if not uploads_info["unsupported"]
                            else "partial")
                    records.append(_dry_run_record(
                        plan, scan, state_info, uploads_info))
                    processed_ids.add(name)
                except MigrationConflict as exc:
                    record = _base_record(plan, STATUS_CONFLICT)
                    record["error"] = f"{type(exc).__name__}: {exc}"
                    records.append(record)
                except Exception as exc:  # noqa: BLE001
                    records.append(_failed_record(
                        name, directory, f"{type(exc).__name__}: {exc}"))
                seen.add(name)
                continue
            assert stage_root is not None
            record = _migrate_one(
                plan, sessions_dir=source, output_sessions_dir=output,
                target_store=target_store, output_store=output_store,
                stage_root=stage_root, keep_old=keep_old, run_id=run_id,
                want_sha256=want_sha256, work_dir_hint=work_dir_hint)
            records.append(record)
            seen.add(name)
            if record["status"] in (STATUS_MIGRATED, STATUS_ALREADY):
                processed_ids.add(name)
        for sid in wanted:
            if sid not in seen:
                records.append({
                    "session_id": sid,
                    "status": STATUS_FAILED,
                    "source": "unknown",
                    "directory": "",
                    "events": {},
                    "fields": {"migrated": [], "derived": [],
                               "unknown": []},
                    "attachments": {"files": 0, "bytes": 0},
                    "state": {"files": 0, "bytes": 0, "target": "",
                              "status": "none"},
                    "uploads": {"files": 0, "bytes": 0, "attachments": 0,
                                "refs_rewritten": 0, "target": "",
                                "status": "none", "unsupported": []},
                    "legacy": {"files": []},
                    "error": "指定的 session 不存在或不是会话目录",
                    "warnings": [],
                    "elapsed_ms": 0.0,
                })
    finally:
        if stage_root is not None:
            shutil.rmtree(stage_root, ignore_errors=True)
            try:
                stage_root.parent.rmdir()
            except OSError:
                pass
        target_store.close()
        if output_store is not None:
            output_store.close()

    asset_index = _scan_assets_index(
        source, uploads_root, uploads_mode=uploads_mode,
        processed_ids=processed_ids, selected_ids=wanted_set)
    processed_uploads = sorted({
        r["session_id"] for r in records
        if (r.get("uploads") or {}).get("status") in
        ("migrated", "will_move", "partial")})
    if processed_uploads:
        asset_index["processed"] = processed_uploads
    summary = {
        "total": len(records),
        "will_migrate": sum(1 for r in records
                            if r["status"] == STATUS_WILL_MIGRATE),
        "migrated": sum(1 for r in records
                        if r["status"] == STATUS_MIGRATED),
        "already_migrated": sum(1 for r in records
                                if r["status"] == STATUS_ALREADY),
        "conflict": sum(1 for r in records
                        if r["status"] == STATUS_CONFLICT),
        "failed": sum(1 for r in records
                      if r["status"] == STATUS_FAILED),
        "ignored_dirs": ignored,
        "uploads_processed": len(asset_index["processed"]),
        "uploads_orphans": len(asset_index["orphans"]),
        "uploads_skipped": len(asset_index["skipped"]),
        "uploads_unsupported": len(asset_index["unsupported"]),
        "uploads_unsupported_attachments": sum(
            len((r.get("uploads") or {}).get("unsupported") or [])
            for r in records),
        "state_orphans": len(asset_index["state_orphans"]),
        "state_skipped": len(asset_index["state_skipped"]),
    }
    return {
        "format": MIGRATION_FORMAT,
        "version": MIGRATION_VERSION,
        "legacy_format": LEGACY_FORMAT_VERSION,
        "generated_at": _utc_now_iso(),
        "dry_run": bool(dry_run),
        "in_place": output is None,
        "keep_old": bool(keep_old),
        "source_sessions_dir": str(source),
        "target_sessions_dir": (str(output) if output is not None
                                else str(source)),
        "uploads": asset_index,
        "run_id": run_id,
        "elapsed_ms": round((time.perf_counter() - started) * 1000, 2),
        "summary": summary,
        "sessions": records,
    }


# ============================================================
# CLI
# ============================================================

def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="deeparche-migrate-sessions",
        description=("0.50.10 File 会话 → per-session SQLite 迁移工具"
                     "（显式运行；不自动迁移、不双写、不改 WebUI）"))
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument(
        "--workspace", metavar="PATH",
        help="工作区根目录（产品直接解析 <workspace>/.deeparche/sessions）")
    source.add_argument(
        "--sessions-dir", metavar="PATH",
        help="直接指定 sessions 目录（高级入口；0.50.10 File 格式）")
    parser.add_argument(
        "--session", action="append", default=[], dest="sessions",
        metavar="ID", help="只迁移指定会话（可重复）")
    parser.add_argument(
        "--uploads-dir", metavar="PATH", default="", dest="uploads_dir",
        help=("显式指定旧 <workspace>/.deeparche/uploads 根目录"
              "（仅与 --sessions-dir 搭配；--workspace 自动解析）"))
    parser.add_argument(
        "--output-dir", metavar="PATH", default="", dest="output_dir",
        help=("隔离输出 sessions 根目录（默认原地迁移；允许源外任意路径/"
              "同父兄弟目录；与源相同或嵌套拒绝）"))
    parser.add_argument(
        "--dry-run", action="store_true",
        help="只扫描/校验并输出计划，不写任何文件")
    keep = parser.add_mutually_exclusive_group()
    keep.add_argument(
        "--keep-old", dest="keep_old", action="store_true", default=True,
        help="迁移成功后把旧文件移动到 .migration-backup（默认）")
    keep.add_argument(
        "--delete-old", dest="keep_old", action="store_false",
        help="迁移成功后删除旧文件（不保留备份；仅原地模式）")
    parser.add_argument(
        "--json", action="store_true", help="stdout 输出 JSON 报告")
    parser.add_argument(
        "--report", metavar="PATH", default="",
        help="额外写入 JSON 报告文件")
    parser.add_argument(
        "--sha256", action="store_true",
        help="报告包含源/目标文件 SHA-256（基准/审计用）")
    return parser


def _write_report(path: str, report: dict) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(
        f".{target.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_text(json.dumps(report, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    replace_with_retry(tmp, target)


def _print_text_report(report: dict) -> None:
    summary = report["summary"]
    print(f"源 sessions: {report['source_sessions_dir']}")
    print(f"目标: {report['target_sessions_dir']}"
          f"（{'原地' if report['in_place'] else '隔离输出'}）")
    if report["in_place"]:
        old_mode = "备份" if report["keep_old"] else "删除"
    else:
        old_mode = "保留源目录"
    print(f"模式: {'dry-run' if report['dry_run'] else '迁移'}"
          f"；旧文件: {old_mode}")
    print("汇总: "
          f"will_migrate={summary['will_migrate']} "
          f"migrated={summary['migrated']} "
          f"already={summary['already_migrated']} "
          f"conflict={summary['conflict']} "
          f"failed={summary['failed']} "
          f"ignored_dirs={summary['ignored_dirs']} "
          f"uploads_processed={summary['uploads_processed']} "
          f"uploads_orphans={summary['uploads_orphans']} "
          f"uploads_unsupported={summary['uploads_unsupported']} "
          f"uploads_unsupported_attachments="
          f"{summary['uploads_unsupported_attachments']}")
    if report.get("uploads"):
        uploads = report["uploads"]
        print(f"uploads: mode={uploads['mode']} root={uploads['root'] or '-'}")
        for item in uploads.get("orphans") or []:
            print(f"  [orphan_uploads] {item['session_id']}："
                  f"{item['reason']}")
        for item in uploads.get("unsupported") or []:
            print(f"  [unsupported_uploads] {item['session_id']}："
                  f"{item['reason']}")
        for item in uploads.get("state_orphans") or []:
            print(f"  [orphan_state] {item['session_id']}："
                  f"{item['reason']}")
    for record in report["sessions"]:
        if record["status"] in (STATUS_WILL_MIGRATE, STATUS_MIGRATED):
            events = record.get("events") or {}
            print(f"  [{record['status']}] {record['session_id']}"
                  f" ({record['source']}, events={events.get('count', 0)},"
                  f" torn={events.get('torn_dropped', 0)},"
                  f" state={record['state'].get('files', 0)},"
                  f" uploads={record['uploads'].get('files', 0)},"
                  f" uploads_unsupported="
                  f"{len(record['uploads'].get('unsupported') or [])})")
        elif record["status"] in (STATUS_FAILED, STATUS_CONFLICT):
            print(f"  [{record['status']}] {record['session_id']}"
                  f"：{record['error']}")
        elif record["status"] == STATUS_ALREADY:
            print(f"  [already_migrated] {record['session_id']}"
                  f"（state={record['state'].get('files', 0)},"
                  f" uploads={record['uploads'].get('files', 0)}）")
    print(f"耗时: {report['elapsed_ms']} ms")


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    workspace: Path | None = None
    if args.workspace:
        if args.uploads_dir:
            parser.error("--uploads-dir 只与 --sessions-dir 搭配"
                         "（--workspace 自动解析 <workspace>/.deeparche/uploads）")
        workspace = Path(args.workspace)
        sessions_dir = _product_sessions_dir(workspace)
        uploads_dir: Path | None = local_path(workspace, "uploads")
        uploads_mode = "workspace"
    else:
        sessions_dir = Path(args.sessions_dir)
        uploads_dir = (Path(args.uploads_dir) if args.uploads_dir else None)
        uploads_mode = "explicit" if uploads_dir is not None else "not_provided"
    if args.output_dir and not args.keep_old:
        parser.error("--delete-old 只能用于原地迁移（隔离输出源目录始终保留）")
    try:
        report = migrate_sessions(
            sessions_dir,
            session_ids=args.sessions,
            output_sessions_dir=(args.output_dir or None),
            uploads_dir=uploads_dir,
            uploads_mode=uploads_mode,
            workspace=workspace,
            dry_run=bool(args.dry_run),
            keep_old=bool(args.keep_old),
            want_sha256=bool(args.sha256),
        )
    except MigrationError as exc:
        if args.json:
            print(json.dumps({"format": MIGRATION_FORMAT,
                              "version": MIGRATION_VERSION,
                              "error": str(exc)},
                             ensure_ascii=False, indent=2))
        else:
            print(f"错误：{exc}", file=sys.stderr)
        return 2
    if args.report:
        _write_report(args.report, report)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        _print_text_report(report)
        if args.report:
            print(f"报告: {args.report}")
    summary = report["summary"]
    return 1 if (summary["failed"] or summary["conflict"]) else 0


if __name__ == "__main__":
    raise SystemExit(main())
