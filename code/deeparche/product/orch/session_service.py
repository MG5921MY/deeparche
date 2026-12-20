"""会话领域服务（**非生命周期**——`/sessions list|show|rename|copy|delete` 业务单源）。

2026-12-07 T2（PLAN-000406 §15.4）：把 `actions/session.py` 里的**目录级**
会话业务抽到本服务——命令 handler 只做 tokenize / grammar 错误 / 调服务 / 渲染。
存储复用既有 `session_store.make_session_store` 与 `ctx.session_mgr`（会话存储
构造单源 / 旁路产物名册），**不新增**第二套 session store / registry。

**不属于本服务**（归 T3/T4，仍由现有生命周期实现单源）：

    open / resume / close      -> Host（重建 runtime/Context/generation/attachment）
    create / fork / revert / branch -> 会改 ProductRuntime / Context / 事件时间线

本服务只回答“会话目录里有什么、改成什么、复制/移动/删除到哪”：

    list(view, limit, tree, ids)  -> 过滤后的会话元数据页
    state(ref)                    -> 轻量最新状态（metadata + 索引/日志坐标）
    get(ref)                      -> metadata + checkpoint（不含历史）
    show(ref, limit, before_cursor) -> 关闭会话只读历史页（记录 + cursor）
    rename(ref, name)             -> 会话名（索引）
    copy/move(ref, target, move)  -> 跨工作区复制/移动（既有 copy_to 单源）
    delete(sid)                   -> 会话及全部产物（存储自管名册）
    save(ctx)                     -> 委托既有统一落盘入口（不复制持久化逻辑）

**`save` 为什么委托而不是重写**：`actions/base.py::save_session` 是统一落盘
单源（pending 物化 / events journal / save_index 三态）；本服务不复制该逻辑，
与 `session_branch.py` 的既有做法一致（同层懒加载，不新增第二实现）。
"""

from __future__ import annotations

import base64
import json
import math
import os
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from deeparche.orch.session import SessionIndexUnsupported, SessionScanResult

__all__ = [
    "SessionService",
    "SessionRefResolution",
    "SessionListPage",
    "SessionDetailView",
    "SessionHistoryView",
    "SessionStateView",
    "SessionReadAccess",
    "SessionRenameResult",
    "SessionCopyResult",
    "SESSION_LIST_DEFAULT_LIMIT",
    "SESSION_LIST_MAX_LIMIT",
    "validate_session_list_limit",
    "cursor_scope",
    "encode_page_cursor",
    "decode_page_cursor",
    "find_session_meta",
    "legacy_migration_message",
    "match_session_ref",
    "session_kind",
    "view_match",
]

SESSION_LIST_DEFAULT_LIMIT = 50
SESSION_LIST_MAX_LIMIT = 500
_SESSION_LIST_VIEWS = ("all", "main", "subagent")


def validate_session_list_limit(limit: Any) -> int:
    """列表页 limit 校验（正整数 + 硬上限；limit=0/负数/非法类型拒绝）。"""
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError(f"limit 必须是正整数：{limit!r}")
    if limit > SESSION_LIST_MAX_LIMIT:
        raise ValueError(
            f"limit 不能超过 {SESSION_LIST_MAX_LIMIT}：{limit}")
    return int(limit)


def cursor_scope(work_dir: str | None) -> str:
    """游标作用域（规范化工作区路径；跨工作区游标拒绝）。"""
    text = str(work_dir or "").strip() or os.getcwd()
    try:
        resolved = os.path.realpath(os.path.abspath(text))
    except (OSError, ValueError):
        resolved = os.path.abspath(text)
    return os.path.normcase(resolved)


def encode_page_cursor(payload: dict) -> str:
    """不透明游标编码（URL-safe base64 JSON；服务端校验版本/范围/键）。"""
    raw = json.dumps(
        payload, ensure_ascii=False, separators=(",", ":"),
        sort_keys=True).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_page_cursor(cursor: Any, *, kind: str, scope: str) -> dict:
    """游标解码 + 版本/类型/作用域校验（非法即 ValueError fail-visible）。"""
    if not isinstance(cursor, str) or not cursor.strip():
        raise ValueError("cursor 必须是非空字符串")
    text = cursor.strip()
    try:
        padded = text + "=" * (-len(text) % 4)
        raw = base64.b64decode(
            padded.encode("ascii"), altchars=b"-_", validate=True)
        data = json.loads(raw.decode("utf-8"))
    except Exception as exc:  # noqa: BLE001 —— 非法游标统一可见拒绝
        raise ValueError("非法 cursor") from exc
    if (not isinstance(data, dict) or data.get("v") != 1
            or data.get("kind") != kind):
        raise ValueError("非法 cursor")
    if str(data.get("scope") or "") != scope:
        raise ValueError("cursor 不属于当前工作区")
    if not isinstance(data.get("k"), list):
        raise ValueError("非法 cursor")
    return data


def _session_sort_key(meta: Any) -> tuple[int, float, str]:
    """稳定排序键：命名优先 + last_active 倒序 + session_id 升序 tie-break。"""
    sid = str(getattr(meta, "session_id", "") or "")
    name = str(getattr(meta, "name", "") or "")
    try:
        last = float(getattr(meta, "last_active", 0.0) or 0.0)
    except (TypeError, ValueError):
        last = 0.0
    if not math.isfinite(last):
        last = 0.0
    return (0 if name else 1, -last, sid)


def _decode_session_cursor(
        cursor: Any, *, view: str,
        scope: str) -> tuple[int, float, str] | None:
    if cursor is None:
        return None
    data = decode_page_cursor(cursor, kind="session_list", scope=scope)
    if str(data.get("view") or "") != view:
        raise ValueError("cursor 与当前视图不匹配")
    key = data.get("k")
    if len(key) != 3:
        raise ValueError("非法 cursor")
    rank, neg_last, sid = key
    if isinstance(rank, bool) or rank not in (0, 1):
        raise ValueError("非法 cursor")
    if (isinstance(neg_last, bool)
            or not isinstance(neg_last, (int, float))
            or not math.isfinite(float(neg_last))):
        raise ValueError("非法 cursor")
    if not isinstance(sid, str) or not sid:
        raise ValueError("非法 cursor")
    return (int(rank), float(neg_last), sid)


def legacy_migration_message(session_ids: Iterable[str],
                             work_dir: str = "") -> str:
    """旧 0.50.10 会话的 fail-visible 迁移提示（含可执行迁移命令）。"""
    ids = sorted({str(sid) for sid in session_ids if str(sid or "")})
    sample = "、".join(ids[:5])
    suffix = f" 等 {len(ids)} 个会话" if len(ids) > 5 else ""
    workspace = str(work_dir or "").strip()
    command = ("deeparche-migrate-sessions --workspace "
               f"{workspace}" if workspace else
               "deeparche-migrate-sessions --workspace <workspace>")
    return (
        f"检测到 0.50.10 旧 File 格式会话（{sample}{suffix}）："
        "当前运行时只支持 session.db 新格式，不读取旧格式；"
        f"请运行迁移脚本（{command}）把旧会话转换为新存储后重试")


# ============================================================
# 元数据判定（与命令视图同源——resume/list 共用一套口径）
# ============================================================

def session_kind(meta: Any) -> str:
    """会话身份：subagent / primary（`agent_kind` 缺省 = primary）。"""
    return ("subagent" if str(getattr(meta, "agent_kind", "")
                             or "primary") == "subagent" else "primary")


def view_match(view: str, meta: Any) -> bool:
    """视图过滤：all / main（primary）/ subagent。"""
    kind = session_kind(meta)
    if view == "all":
        return True
    if view == "main":
        return kind == "primary"
    return kind == "subagent"


def find_session_meta(sessions: list, sid: str):
    """按**完整 id** 取元数据（不存在 = None）。"""
    return next((s for s in sessions
                 if str(getattr(s, "session_id", "") or "") == sid), None)


@dataclass(frozen=True)
class SessionRefResolution:
    """会话引用解析（**只接受完整 id**；前缀/歧义不自动选择）。"""

    ref: str = ""
    session_id: str = ""
    error: str = ""
    matches: tuple[Any, ...] = ()
    detail: str = ""


def match_session_ref(sessions: list, ref: str, *,
                      allow_missing: bool = False) -> SessionRefResolution:
    """解析会话引用：完整 id 精确命中；前缀即使唯一也返回候选错误。

    `allow_missing=True` 只放行“完全未命中”（由后续原语自行校验存在性，
    resume/copy/show 的读取路径）；有前缀候选时仍拒绝（不静默择一）。
    """
    ref = str(ref or "").strip()
    exact = next(
        (s for s in sessions
         if str(getattr(s, "session_id", "") or "") == ref),
        None,
    )
    if exact is not None:
        return SessionRefResolution(ref=ref, session_id=ref)
    matches = tuple(
        s for s in sessions
        if ref and str(getattr(s, "session_id", "") or "").startswith(ref)
    )
    if not matches:
        if allow_missing:
            return SessionRefResolution(ref=ref, session_id=ref)
        return SessionRefResolution(ref=ref, error="not_found")
    return SessionRefResolution(
        ref=ref,
        error=("ambiguous" if len(matches) > 1 else "incomplete_id"),
        matches=matches,
    )


# ============================================================
# 结果类型（数据 + 状态；渲染留在命令层）
# ============================================================

@dataclass(frozen=True)
class SessionListPage:
    """`list` 结果：过滤 + keyset 游标页 + 扫描诊断。"""

    view: str
    sessions: tuple[Any, ...]
    total_known: int
    ids_only: bool = False
    tree: bool = False
    skipped: tuple[Any, ...] = ()
    legacy_ids: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()
    next_cursor: str | None = None
    has_more: bool = False

    @property
    def skipped_count(self) -> int:
        return len(self.skipped)


@dataclass(frozen=True)
class SessionDetailView:
    """`get` 结果：仅 metadata + checkpoint（不加载历史）。"""

    session_id: str = ""
    error: str = ""
    detail: str = ""
    resolution: SessionRefResolution = field(
        default_factory=SessionRefResolution)
    meta: Any = None
    checkpoint: dict = field(default_factory=dict)


@dataclass(frozen=True)
class SessionHistoryView:
    """`show` 结果：关闭会话只读历史页（与 HistoryPage 同形；完整字段）。

    `records` 是完整展示记录：正常语义字段不裁切；大 media_base64 以
    `media_ref`（`retrieval="event.detail"`）表示。
    `cursor`/`before_cursor`/`after_cursor`/`has_more` 与 HistoryPage 同源：
    records 只含当前页完整 unit（页预算 `DISPLAY_PAGE_MAX_BYTES`=8 MiB；
    至少 1 个；预算内最多；候选超预算整对留在下一页），cursor 只落
    完整 unit 边界。`limit` 只控制内部事件扫描页大小，不是返回 unit 数。
    """

    session_id: str = ""
    error: str = ""
    detail: str = ""
    resolution: SessionRefResolution = field(
        default_factory=SessionRefResolution)
    meta: Any = None
    checkpoint: dict = field(default_factory=dict)
    cursor: int = 0
    before_cursor: int | None = None
    after_cursor: int | None = None
    has_more: bool = False
    records: tuple[dict, ...] = ()
    tool_timings: tuple[dict, ...] = ()
    view_epoch: int = 0


@dataclass(frozen=True)
class SessionStateView:
    """`state` 结果：持久状态轻量投影（不含 runtime）。"""

    session_id: str = ""
    error: str = ""
    detail: str = ""
    resolution: SessionRefResolution = field(
        default_factory=SessionRefResolution)
    meta: Any = None
    latest_seq: int = 0
    latest_compaction_seq: int | None = None
    view_epoch: int = 0
    count_state: str = "unknown"
    count_is_estimate: bool = False
    count_stale: bool = False
    last_event_at: str | None = None
    updated_at: float | None = None


@dataclass(frozen=True)
class SessionReadAccess:
    """只读会话访问（解析 + metadata + read_only journal；调用方 close）。"""

    session_id: str = ""
    error: str = ""
    detail: str = ""
    resolution: SessionRefResolution = field(
        default_factory=SessionRefResolution)
    meta: Any = None
    checkpoint: dict = field(default_factory=dict)
    journal: Any = None

    def close(self) -> None:
        _close_journal(self.journal)


@dataclass(frozen=True)
class SessionRenameResult:
    """`rename` 结果：解析状态与写入结果分开（错误码由 handler 映射）。"""

    session_id: str = ""
    name: str = ""
    renamed: bool = False
    resolution: SessionRefResolution = field(
        default_factory=SessionRefResolution)


@dataclass(frozen=True)
class SessionCopyResult:
    """`copy/move` 结果：目标解析 / 源解析 / 存储搬运三态各自可见。"""

    status: str
    session_id: str = ""
    resolution: SessionRefResolution = field(
        default_factory=SessionRefResolution)
    target_display: str = ""
    target_path: str = ""
    moved: bool = False
    copied: int = 0
    reason: str = ""
    detail: str = ""


# ============================================================
# 服务
# ============================================================

class SessionService:
    """会话目录服务（基准会话存储 = 调用方注入的 `session_mgr`）。"""

    def __init__(self, session_mgr: Any, *,
                 work_dir: str | None = None) -> None:
        self.session_mgr = session_mgr
        self.work_dir = str(work_dir or "").strip() or str(os.getcwd())

    # ---- 查询 ----

    def scan(self) -> SessionScanResult:
        """扫描会话目录（有效会话 + skipped/legacy_ids/errors 诊断）。"""
        scanner = getattr(self.session_mgr, "scan_sessions", None)
        if callable(scanner):
            result = scanner()
            if isinstance(result, SessionScanResult):
                return result
        return SessionScanResult(
            sessions=tuple(self.session_mgr.list_sessions()))

    def sessions(self) -> list[Any]:
        """全部有效会话元数据（存储扫描单源；legacy/不可识别目录跳过）。"""
        return list(self.scan().sessions)

    def resolve(self, ref: str, *,
                allow_missing: bool = False) -> SessionRefResolution:
        """引用解析（完整 id 精确；前缀/歧义返回候选，不自动择一）。

        精确命中旧格式会话 ⇒ `migration_required`（不伪造成 not_found）。
        """
        text = str(ref or "").strip()
        scan = self.scan()
        if text and text in scan.legacy_ids:
            return SessionRefResolution(
                ref=text,
                session_id=text,
                error="migration_required",
                detail=legacy_migration_message([text], self.work_dir),
            )
        return match_session_ref(
            list(scan.sessions), ref, allow_missing=allow_missing)

    def list(self, *, view: str = "main",
             limit: int = SESSION_LIST_DEFAULT_LIMIT,
             cursor: str | None = None,
             tree: bool = False, ids: bool = False) -> SessionListPage:
        """会话列表页：视图过滤 + keyset 游标分页（稳定排序 + 诊断）。

        排序键：`(命名优先, last_active 倒序, session_id 升序)`；
        cursor 不透明且绑定工作区/view，非法或不匹配拒绝（fail-visible）；
        `limit` 默认 50、上限 500，拒绝 <=0。tree/ids 只影响渲染。
        """
        if not isinstance(view, str) or view not in _SESSION_LIST_VIEWS:
            raise ValueError(
                f"view 只允许 {'/'.join(_SESSION_LIST_VIEWS)}：{view!r}")
        size = validate_session_list_limit(limit)
        scope = cursor_scope(self.work_dir)
        after_key = _decode_session_cursor(
            cursor, view=view, scope=scope)
        scan = self.scan()
        all_sessions = list(scan.sessions)
        sessions = [s for s in all_sessions if view_match(view, s)]
        sessions.sort(key=_session_sort_key)
        if after_key is not None:
            sessions = [
                s for s in sessions if _session_sort_key(s) > after_key]
        has_more = len(sessions) > size
        page_rows = sessions[:size]
        next_cursor = None
        if has_more and page_rows:
            key = _session_sort_key(page_rows[-1])
            next_cursor = encode_page_cursor({
                "v": 1,
                "kind": "session_list",
                "scope": scope,
                "view": view,
                "k": [key[0], key[1], key[2]],
            })
        return SessionListPage(
            view=view,
            sessions=tuple(page_rows),
            total_known=len(all_sessions),
            ids_only=ids,
            tree=tree,
            skipped=tuple(scan.skipped),
            legacy_ids=tuple(scan.legacy_ids),
            errors=tuple(scan.errors),
            next_cursor=next_cursor,
            has_more=has_more,
        )

    def get(self, ref: str) -> SessionDetailView:
        """只读会话 metadata + checkpoint（不加载历史、不打开 runtime）。"""
        resolution = self.resolve(ref, allow_missing=True)
        if resolution.error:
            return SessionDetailView(
                session_id=resolution.session_id,
                error=resolution.error,
                detail=resolution.detail,
                resolution=resolution,
            )
        return self._load_detail(resolution)

    def show(self, ref: str, *, limit: int = 20,
             before_cursor: int | None = None) -> SessionHistoryView:
        """关闭会话只读历史页（与 event.history 同源；不打开 runtime）。"""
        size = _validate_history_limit(limit)
        cursor = _validate_before_cursor(before_cursor)
        resolution = self.resolve(ref, allow_missing=True)
        if resolution.error:
            return SessionHistoryView(
                session_id=resolution.session_id,
                error=resolution.error,
                detail=resolution.detail,
                resolution=resolution,
            )
        policy = _display_visibility_policy(self.work_dir)
        detail = self._load_detail(resolution)
        if detail.error:
            return SessionHistoryView(
                session_id=detail.session_id,
                error=detail.error,
                detail=detail.detail,
                resolution=detail.resolution,
            )
        sid = detail.session_id
        journal, error, error_detail = self._open_read_journal(sid)
        if error:
            return SessionHistoryView(
                session_id=sid, error=error, detail=error_detail,
                resolution=detail.resolution)
        try:
            from deeparche.product.orch.transcript_view import (
                TranscriptWindow, display_record,
                filter_display_records)
            window = TranscriptWindow(
                journal, page_events=size, max_cached_pages=1)
            page = (window.tail(size) if cursor is None
                    else window.before(cursor, size))
            if page is None:
                return SessionHistoryView(
                    session_id=sid,
                    resolution=detail.resolution,
                    meta=detail.meta,
                    checkpoint=detail.checkpoint,
                    cursor=int(cursor or 0),
                    view_epoch=int(window.base.view_epoch),
                )
            records = tuple(
                display_record(rec)
                for rec in filter_display_records(page.records, policy))
            return SessionHistoryView(
                session_id=sid,
                resolution=detail.resolution,
                meta=detail.meta,
                checkpoint=detail.checkpoint,
                cursor=int(page.end_seq),
                before_cursor=page.before_cursor,
                after_cursor=page.after_cursor,
                has_more=bool(page.has_more),
                records=records,
                tool_timings=tuple(dict(t) for t in page.tool_timings),
                view_epoch=int(page.view_epoch),
            )
        except SessionIndexUnsupported as exc:
            return SessionHistoryView(
                session_id=sid, error="migration_required",
                detail=str(exc), resolution=detail.resolution)
        except Exception as exc:  # noqa: BLE001 —— 只读路径 fail-visible
            return SessionHistoryView(
                session_id=sid, error="corrupt_session",
                detail=f"{type(exc).__name__}: {exc}",
                resolution=detail.resolution)
        finally:
            _close_journal(journal)

    def state(self, ref: str) -> SessionStateView:
        """轻量最新状态：metadata + 日志索引坐标（不打开 runtime）。"""
        resolution = self.resolve(ref, allow_missing=True)
        if resolution.error:
            return SessionStateView(
                session_id=resolution.session_id,
                error=resolution.error,
                detail=resolution.detail,
                resolution=resolution,
            )
        detail = self._load_detail(resolution)
        if detail.error:
            return SessionStateView(
                session_id=detail.session_id,
                error=detail.error,
                detail=detail.detail,
                resolution=detail.resolution,
            )
        sid = detail.session_id
        journal, error, error_detail = self._open_read_journal(sid)
        if error:
            return SessionStateView(
                session_id=sid, error=error, detail=error_detail,
                resolution=detail.resolution)
        try:
            from deeparche.core.event_window import DEFAULT_PAGE_LIMIT
            from deeparche.product.orch.transcript_view import TranscriptWindow
            latest_seq = int(journal.latest_seq() or 0)
            compaction_seq = journal.latest_seq_of_kind("sys_compaction")
            window = TranscriptWindow(
                journal, page_events=DEFAULT_PAGE_LIMIT,
                max_cached_pages=1)
            view_epoch = int(window.base.view_epoch)
            last_event_at = journal.latest_event_ts()
            meta = detail.meta
            last_active = float(getattr(meta, "last_active", 0.0) or 0.0)
            return SessionStateView(
                session_id=sid,
                resolution=detail.resolution,
                meta=meta,
                latest_seq=latest_seq,
                latest_compaction_seq=(
                    int(compaction_seq)
                    if compaction_seq is not None else None),
                view_epoch=view_epoch,
                count_state=_count_state(meta),
                count_is_estimate=bool(
                    getattr(meta, "count_is_estimate", False)),
                count_stale=bool(getattr(meta, "count_stale", False)),
                last_event_at=last_event_at,
                updated_at=(last_active if last_active > 0 else None),
            )
        except SessionIndexUnsupported as exc:
            return SessionStateView(
                session_id=sid, error="migration_required",
                detail=str(exc), resolution=detail.resolution)
        except Exception as exc:  # noqa: BLE001 —— 只读路径 fail-visible
            return SessionStateView(
                session_id=sid, error="corrupt_session",
                detail=f"{type(exc).__name__}: {exc}",
                resolution=detail.resolution)
        finally:
            _close_journal(journal)

    def display_config(self) -> Any:
        """当前工作区展示配置（与 show/runtime 同一 `resolve_session_config`）。"""
        return _display_config(self.work_dir)

    def open_read_access(self, ref: str) -> SessionReadAccess:
        """只读事件视图访问：解析会话 + 只读打开 journal（不写/不建 runtime）。"""
        resolution = self.resolve(ref, allow_missing=True)
        if resolution.error:
            return SessionReadAccess(
                session_id=resolution.session_id,
                error=resolution.error,
                detail=resolution.detail,
                resolution=resolution,
            )
        detail = self._load_detail(resolution)
        if detail.error:
            return SessionReadAccess(
                session_id=detail.session_id,
                error=detail.error,
                detail=detail.detail,
                resolution=detail.resolution,
            )
        sid = detail.session_id
        journal, error, error_detail = self._open_read_journal(sid)
        if error:
            return SessionReadAccess(
                session_id=sid, error=error, detail=error_detail,
                resolution=detail.resolution, meta=detail.meta,
                checkpoint=detail.checkpoint)
        return SessionReadAccess(
            session_id=sid, resolution=detail.resolution,
            meta=detail.meta, checkpoint=detail.checkpoint,
            journal=journal)

    # ---- 写操作（索引/产物——不触碰 runtime/Context）----

    def rename(self, ref: str, name: str) -> SessionRenameResult:
        """设置会话名（完整 id 精确解析；写失败 = renamed False）。"""
        resolution = self.resolve(ref)
        if resolution.error:
            return SessionRenameResult(resolution=resolution)
        sid = resolution.session_id
        try:
            renamed = bool(self.session_mgr.set_name(sid, name))
        except SessionIndexUnsupported as exc:
            _resolution = SessionRefResolution(
                ref=str(ref or "").strip(), session_id=sid,
                error="migration_required", detail=str(exc))
            return SessionRenameResult(
                session_id=sid, name=name, renamed=False,
                resolution=_resolution)
        return SessionRenameResult(
            session_id=sid, name=name, renamed=renamed,
            resolution=resolution)

    def copy(self, ref: str, target_ref: str, *, move: bool = False,
             current_session_id: str = "") -> SessionCopyResult:
        """复制（缺省）/移动（`--move`）会话到已登记目标工作区。

        语义保持既有 handler：目标工作区必须已登记且目录存在；源缺省 =
        当前会话；源引用只接受完整 id；目标同名不覆盖（存储返回 exists）。
        """
        from deeparche.product.orch.paths import local_path
        from deeparche.product.orch.session_store import make_session_store
        from deeparche.product.orch.workspaces import resolve_workspace_ref

        source_ref = str(ref or "").strip() or str(current_session_id or "")
        if source_ref and source_ref in self.scan().legacy_ids:
            return SessionCopyResult(
                status="ref_error",
                resolution=SessionRefResolution(
                    ref=source_ref, session_id=source_ref,
                    error="migration_required",
                    detail=legacy_migration_message(
                        [source_ref], self.work_dir)))

        try:
            ws = resolve_workspace_ref(target_ref, work_dir=self.work_dir)
        except ValueError as exc:
            return SessionCopyResult(status="target_invalid", detail=str(exc))
        if ws is None:
            return SessionCopyResult(status="target_unregistered")
        ws_path = str(ws.path or "")
        if not os.path.isdir(ws_path):
            return SessionCopyResult(
                status="target_missing", target_path=ws_path)

        if ref:
            resolution = self.resolve(ref, allow_missing=True)
            if resolution.error:
                return SessionCopyResult(
                    status="ref_error", resolution=resolution)
            sid = resolution.session_id
        else:
            sid = str(current_session_id or "")
            resolution = SessionRefResolution(session_id=sid)
            if not sid:
                return SessionCopyResult(
                    status="no_current", resolution=resolution)

        target_store = make_session_store(local_path(ws_path, "sessions"))
        try:
            result = self.session_mgr.copy_to(sid, target_store, move=move)
        except SessionIndexUnsupported as exc:
            resolution = SessionRefResolution(
                ref=sid, session_id=sid, error="migration_required",
                detail=str(exc))
            return SessionCopyResult(
                status="ref_error", resolution=resolution)
        if result.get("ok"):
            return SessionCopyResult(
                status="ok",
                session_id=sid,
                resolution=resolution,
                target_display=str(getattr(ws, "display", "") or ""),
                target_path=ws_path,
                moved=bool(result.get("moved")),
                copied=len(result.get("copied") or []),
            )
        reason = str(result.get("reason") or "")
        return SessionCopyResult(
            status=(reason if reason in ("exists", "missing") else "failed"),
            session_id=sid,
            resolution=resolution,
            target_display=str(getattr(ws, "display", "") or ""),
            target_path=ws_path,
            reason=reason,
        )

    def move(self, ref: str, target_ref: str, *,
             current_session_id: str = "") -> SessionCopyResult:
        """显式移动（= copy(move=True)；存储层校验全过后才删源）。"""
        return self.copy(ref, target_ref, move=True,
                         current_session_id=current_session_id)

    def clone_session_storage(
            self, source_id: str, target_id: str, *,
            through_seq: int | None = None) -> Any:
        """平台存储克隆公开代理（head/prefix；不暴露私有 store 实现）。

        直接委托存储端 `SessionStore.clone_session_storage` 并原样返回
        `CloneStorageResult`；后端不支持时 fail-visible（不做私有 fallback）。
        """
        clone = getattr(self.session_mgr, "clone_session_storage", None)
        if not callable(clone):
            raise SessionIndexUnsupported(
                "会话存储缺少 clone_session_storage（SessionStore 契约）")
        return clone(source_id, target_id, through_seq=through_seq)

    def finalize_cloned_session(self, staging_id: str,
                                target_id: str) -> None:
        """平台 staging → 最终会话原子发布公开代理。"""
        finalize = getattr(self.session_mgr, "finalize_cloned_session", None)
        if not callable(finalize):
            raise SessionIndexUnsupported(
                "会话存储缺少 finalize_cloned_session（SessionStore 契约）")
        finalize(staging_id, target_id)

    def delete(self, session_id: str) -> bool:
        """删除会话及**全部产物**（存储 `session_entries` 单源；不含工作区）。"""
        sid = str(session_id)
        if sid in self.scan().legacy_ids:
            raise SessionIndexUnsupported(
                legacy_migration_message([sid], self.work_dir))
        return bool(self.session_mgr.delete(sid))

    # ---- 既有落盘入口（单源委托）----

    def save(self, ctx: Any) -> None:
        """按既有统一落盘入口保存当前会话（`/save`）。

        不复制 `save_session` 的 pending 物化 / events journal / save_index
        逻辑——该入口是落盘单源；本方法只做领域服务转发。
        """
        from deeparche.product.orch.actions.base import save_session
        save_session(ctx)

    # ---- 内部 ----

    def _load_detail(self, resolution: SessionRefResolution) -> SessionDetailView:
        sid = resolution.session_id
        loader = getattr(self.session_mgr, "load_detail", None)
        if not callable(loader):
            return SessionDetailView(
                session_id=sid, error="unavailable", resolution=resolution)
        try:
            loaded = loader(sid)
        except SessionIndexUnsupported as exc:
            return SessionDetailView(
                session_id=sid,
                error="migration_required",
                detail=str(exc),
                resolution=SessionRefResolution(
                    ref=resolution.ref or sid, session_id=sid,
                    error="migration_required", detail=str(exc)),
            )
        except Exception as exc:  # noqa: BLE001 —— 只读路径 fail-visible
            return SessionDetailView(
                session_id=sid,
                error="corrupt_session",
                detail=f"{type(exc).__name__}: {exc}",
                resolution=resolution,
            )
        if not loaded:
            return SessionDetailView(
                session_id=sid, error="not_found", resolution=resolution)
        return SessionDetailView(
            session_id=sid,
            resolution=resolution,
            meta=loaded.get("meta"),
            checkpoint=dict(loaded.get("checkpoint") or {}),
        )

    def _open_read_journal(
            self, sid: str) -> tuple[Any, str, str]:
        opener = getattr(self.session_mgr, "open_journal", None)
        if not callable(opener):
            return None, "unavailable", ""
        try:
            return opener(sid, read_only=True), "", ""
        except SessionIndexUnsupported as exc:
            return None, "migration_required", str(exc)
        except Exception as exc:  # noqa: BLE001 —— 只读路径 fail-visible
            return None, "corrupt_session", f"{type(exc).__name__}: {exc}"


def _close_journal(journal: Any) -> None:
    if journal is None:
        return
    try:
        journal.close()
    except Exception:  # noqa: BLE001 —— 关闭不掩盖主异常
        pass


def _validate_history_limit(limit: Any) -> int:
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError(f"limit 必须是正整数：{limit!r}")
    from deeparche.core.event_window import validate_page_limit
    return validate_page_limit(limit)


def _validate_before_cursor(before_cursor: Any) -> int | None:
    if before_cursor is None:
        return None
    if (isinstance(before_cursor, bool)
            or not isinstance(before_cursor, int)
            or before_cursor < 0):
        raise ValueError(
            f"before_cursor 必须是非负整数：{before_cursor!r}")
    return int(before_cursor)


def _display_config(work_dir: str | None) -> Any:
    from deeparche.product.orch.config import load_config, resolve_session_config
    return resolve_session_config(load_config(work_dir or "."))


def _display_visibility_policy(work_dir: str | None) -> Any:
    return _display_config(work_dir).command_visibility


def _count_state(meta: Any) -> str:
    if meta is None:
        return "unknown"
    count = int(getattr(meta, "message_count", 0) or 0)
    estimate = bool(getattr(meta, "count_is_estimate", False))
    stale = bool(getattr(meta, "count_stale", False))
    if count < 0 or stale:
        return "unknown"
    if estimate:
        return "estimate"
    return "known"
