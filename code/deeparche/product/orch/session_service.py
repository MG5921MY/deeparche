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
    get/show(ref[, limit])        -> 索引 + checkpoint + 历史 turn（只读）
    rename(ref, name)             -> 会话名（索引）
    copy/move(ref, target, move)  -> 跨工作区复制/移动（既有 copy_to 单源）
    delete(sid)                   -> 会话及全部产物（存储自管名册）
    save(ctx)                     -> 委托既有统一落盘入口（不复制持久化逻辑）

**`save` 为什么委托而不是重写**：`actions/base.py::save_session` 是统一落盘
单源（pending 物化 / events journal / save_index 三态）；本服务不复制该逻辑，
与 `session_branch.py` 的既有做法一致（同层懒加载，不新增第二实现）。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any

__all__ = [
    "SessionService",
    "SessionRefResolution",
    "SessionListPage",
    "SessionView",
    "SessionRenameResult",
    "SessionCopyResult",
    "find_session_meta",
    "match_session_ref",
    "session_kind",
    "view_match",
]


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
    """`list` 结果：过滤 + limit 后的元数据页（渲染仍由 handler 完成）。"""

    view: str
    sessions: tuple[Any, ...]
    total_known: int
    ids_only: bool = False
    tree: bool = False


@dataclass(frozen=True)
class SessionView:
    """`get/show` 结果：索引 + checkpoint + 历史 turn（只读视图）。"""

    session_id: str = ""
    error: str = ""
    detail: str = ""
    resolution: SessionRefResolution = field(
        default_factory=SessionRefResolution)
    meta: Any = None
    checkpoint: dict = field(default_factory=dict)
    messages: tuple[dict, ...] = ()
    page: tuple[dict, ...] = ()
    limit: int = 0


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

    def sessions(self) -> list[Any]:
        """全部会话元数据（存储单源——不另建索引）。"""
        return list(self.session_mgr.list_sessions())

    def resolve(self, ref: str, *,
                allow_missing: bool = False) -> SessionRefResolution:
        """引用解析（完整 id 精确；前缀/歧义返回候选，不自动择一）。"""
        return match_session_ref(
            self.sessions(), ref, allow_missing=allow_missing)

    def list(self, *, view: str = "main", limit: int = 0,
             tree: bool = False, ids: bool = False) -> SessionListPage:
        """会话列表页：视图过滤 + limit（tree/ids 只影响渲染，不改变集合）。"""
        all_sessions = self.sessions()
        sessions = [s for s in all_sessions if view_match(view, s)]
        if limit:
            sessions = sessions[:limit]
        return SessionListPage(
            view=view,
            sessions=tuple(sessions),
            total_known=len(all_sessions),
            ids_only=ids,
            tree=tree,
        )

    def get(self, ref: str) -> SessionView:
        """只读会话视图（不限历史条数）。"""
        return self._load(ref, limit=0)

    def show(self, ref: str, *, limit: int = 20) -> SessionView:
        """只读会话视图 + 历史页（limit=0 = 全部；与列表同一消息口径）。"""
        return self._load(ref, limit=limit)

    # ---- 写操作（索引/产物——不触碰 runtime/Context）----

    def rename(self, ref: str, name: str) -> SessionRenameResult:
        """设置会话名（完整 id 精确解析；写失败 = renamed False）。"""
        resolution = self.resolve(ref)
        if resolution.error:
            return SessionRenameResult(resolution=resolution)
        sid = resolution.session_id
        renamed = bool(self.session_mgr.set_name(sid, name))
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
        result = self.session_mgr.copy_to(sid, target_store, move=move)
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

    def delete(self, session_id: str) -> bool:
        """删除会话及**全部产物**（存储 `session_entries` 单源；不含工作区）。"""
        return bool(self.session_mgr.delete(str(session_id)))

    # ---- 既有落盘入口（单源委托）----

    def save(self, ctx: Any) -> None:
        """按既有统一落盘入口保存当前会话（`/save`）。

        不复制 `save_session` 的 pending 物化 / events journal / save_index
        逻辑——该入口是落盘单源；本方法只做领域服务转发。
        """
        from deeparche.product.orch.actions.base import save_session
        save_session(ctx)

    # ---- 内部 ----

    def _load(self, ref: str, *, limit: int) -> SessionView:
        resolution = self.resolve(ref, allow_missing=True)
        if resolution.error:
            return SessionView(
                session_id=resolution.session_id,
                error=resolution.error,
                resolution=resolution,
            )
        sid = resolution.session_id
        loader = getattr(self.session_mgr, "load_window", None)
        if not callable(loader):
            return SessionView(
                session_id=sid, error="unavailable", resolution=resolution)
        try:
            loaded = loader(sid)
        except Exception as exc:  # noqa: BLE001 —— 只读路径 fail-visible
            return SessionView(
                session_id=sid,
                error="corrupt_session",
                detail=f"{type(exc).__name__}: {exc}",
                resolution=resolution,
            )
        if not loaded:
            return SessionView(
                session_id=sid, error="not_found", resolution=resolution)
        from deeparche.orch.transcript import turn_dicts

        messages = tuple(turn_dicts(loaded.get("transcript") or []))
        page = messages[-limit:] if limit else messages
        return SessionView(
            session_id=sid,
            resolution=resolution,
            meta=loaded.get("meta"),
            checkpoint=dict(loaded.get("checkpoint") or {}),
            messages=messages,
            page=tuple(page),
            limit=limit,
        )
