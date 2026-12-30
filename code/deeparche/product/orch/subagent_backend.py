"""产品子代理 backend / 名单服务（阶段2·唯一产品实现）。

职责（边界）：
- 通过内核 `core.state.StateStore` 协议提供**持久化**实现：`ToolStateStore`
  + `session_tool_state` → `<sessions_dir>/<sid>/.state/subagent.json`；
- 包装底座 manager 的 11 工具后端协议 + 中性 add，注入当前会话/子会话的
  持久化 StateStore getter（per-scoped-registry late-bound：解析当前父子
  manager/session，不捕获启动时 manager 或父 backend）；
- 产品语义：`/subagent add` 目标校验（存在且 agent_type=subagent、只读不取
  lease）、`subagent_delete` 安全规则（共享引用扫描/嵌套 cascade/悬空提示/
  物理删除单路）、只读 `roster_entries()`（候选面独立，`mkdir=False` 不物化
  不写盘）；
- schema v1 严格校验、原子写（ToolStateStore）+ 进程内按会话锁串行。

不在此模块实现：底座工具 schema/工具逻辑、core 异步/等待/回收机制、产品
pack/产品 `/subagent` 命令（底座已注册）/产品 resolver。
"""

from __future__ import annotations

import copy
import os
import threading
from pathlib import Path
from typing import Any

from deeparche.orch.subagent import (
    ROSTER_STATE_KEY,
    normalize_subagent_label,
    validate_roster_data,
)
from deeparche.product.tools._state import (
    ToolStateStore,
    session_tool_state,
)

__all__ = ["ProductSubAgentBackend", "build_product_subagent_backend"]

_SESSION_LOCKS: dict[tuple[str, str], threading.RLock] = {}
_SESSION_LOCKS_GUARD = threading.Lock()
_NESTED_MAX_DEPTH = 16


def _session_lock(sessions_dir: str | Path, session_id: str) -> threading.RLock:
    """进程内按 (sessions_dir, session_id) 的 RLock（读改写串行单源）。"""
    sdir_key = os.path.normcase(os.path.abspath(str(sessions_dir)))
    key = (sdir_key, str(session_id))
    with _SESSION_LOCKS_GUARD:
        lock = _SESSION_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _SESSION_LOCKS[key] = lock
        return lock


class ProductSubAgentBackend:
    """产品 backend 适配器（duck-typed 11 工具 + add_roster_entry + roster_entries）。"""

    def __init__(self, manager: Any, *, sessions_dir: str | Path | None = None,
                 work_dir: str | Path | None = None) -> None:
        self._manager = manager
        self._sessions_dir_arg = (Path(sessions_dir) if sessions_dir else None)
        self._work_dir_arg = str(work_dir) if work_dir else None
        self._base_state_getter = None

    # ---- 装配/动态解析 ------------------------------------------------
    def _resolve_manager(self) -> Any:
        mgr = self._manager
        bound = None
        try:
            bound = getattr(mgr, "_bound", None)
        except Exception:                                       # noqa: BLE001
            bound = None
        if callable(bound):
            return bound()
        return mgr

    #: 注册期元数据（可从未绑定 ref 的 policy 读取；不触发 late-bound 解析）
    _REGISTRATION_META = frozenset({
        "list_types", "allow_model_change", "inject_messages", "resolve",
        "creation_denial", "_policy",
    })

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_") and name != "_policy":
            raise AttributeError(name)
        if name in self._REGISTRATION_META:
            return getattr(self._manager, name)
        return getattr(self._resolve_manager(), name)

    def bind_state_getter(self, getter: Any) -> None:
        """接收底座注册 API 的 state_getter 回调；产品持久化 getter 由
        `state_getter` 显式提供，不接受 base 默认内存回落。"""
        self._base_state_getter = getter

    def _sessions_dir(self) -> Path | None:
        if self._sessions_dir_arg is not None:
            return self._sessions_dir_arg
        mgr = self._resolve_manager()
        deps = getattr(mgr, "_deps", None)
        sm = getattr(deps, "session_mgr", None) if deps is not None else None
        sdir = getattr(sm, "sessions_dir", None) if sm is not None else None
        if sdir:
            return Path(sdir)
        wd = (getattr(deps, "work_dir", None) if deps is not None else None) \
            or self._work_dir_arg
        if wd:
            from deeparche.product.orch.paths import sessions_dir
            return sessions_dir(str(wd))
        return None

    def _work_dir(self) -> str:
        if self._work_dir_arg:
            return self._work_dir_arg
        mgr = self._resolve_manager()
        deps = getattr(mgr, "_deps", None)
        wd = getattr(deps, "work_dir", None) if deps is not None else None
        if wd:
            return str(wd)
        return ""

    def _session_mgr(self) -> Any:
        mgr = self._resolve_manager()
        deps = getattr(mgr, "_deps", None)
        return getattr(deps, "session_mgr", None) if deps is not None else None

    def _current_session_id(self) -> str:
        mgr = self._resolve_manager()
        fn = getattr(mgr, "_parent_session_id", None)
        if callable(fn):
            try:
                sid = fn()
            except Exception:                                   # noqa: BLE001
                sid = ""
            if sid:
                return str(sid)
        deps = getattr(mgr, "_deps", None)
        if deps is not None:
            return str(getattr(deps, "session_id", "")
                       or getattr(deps, "parent_session_id", "") or "")
        return ""

    def _store(self, session_id: str, *, mkdir: bool = True) -> ToolStateStore:
        sdir = self._sessions_dir()
        if sdir is None:
            raise ValueError(
                "子代理名单状态不可用：sessions_dir 未配置（无法定位 "
                ".state/subagent.json）")
        return session_tool_state(sdir, session_id, tool="subagent",
                                  mkdir=mkdir)

    def state_getter(self) -> ToolStateStore:
        """持久化 StateStore getter（注入 base 注册函数 + manager）。"""
        sid = self._current_session_id()
        if not sid:
            raise ValueError(
                "当前会话 id 不可用（无法定位子代理名单 "
                ".state/subagent.json）")
        return self._store(sid, mkdir=True)

    def _bind_manager_state(self, mgr: Any) -> Any:
        binder = getattr(mgr, "bind_state_getter", None)
        if callable(binder):
            binder(self.state_getter)
        return mgr

    def _delegate(self, method: str, *args: Any, **kwargs: Any) -> Any:
        mgr = self._bind_manager_state(self._resolve_manager())
        fn = getattr(mgr, method, None)
        if not callable(fn):
            raise RuntimeError(f"子代理 manager 缺少方法: {method}")
        return fn(*args, **kwargs)

    def _lock(self) -> threading.RLock:
        sdir = self._sessions_dir()
        sid = self._current_session_id()
        if sdir is None or not sid:
            return threading.RLock()
        return _session_lock(sdir, sid)

    # ---- 只读候选面（不物化/不写盘） ---------------------------------
    def roster_entries(self, session_id: str | None = None) -> list[dict]:
        sid = str(session_id or "").strip() or self._current_session_id()
        if not sid:
            raise ValueError("会话 id 不可用，无法读取子代理名单")
        sdir = self._sessions_dir()
        if sdir is None:
            raise ValueError("sessions_dir 不可用，无法读取子代理名单")
        # mkdir=False：候选只读，不创建 .state，不写盘（缺失文件 → 空候选）
        store = session_tool_state(sdir, sid, tool="subagent", mkdir=False)
        raw = store.read(ROSTER_STATE_KEY)
        if raw is None:
            return []
        data = validate_roster_data(copy.deepcopy(raw))
        entries = list(data["entries"].values())
        entries.sort(key=lambda e: (-float(e.get("updated_at") or 0),
                                    str(e.get("subagent_id") or "")))
        return [copy.deepcopy(e) for e in entries]

    # ---- 中性 add（产品校验 + 底座写入） ----------------------------
    def add_roster_entry(self, session_id: str, label: str | None = None) -> dict:
        sid_target = str(session_id or "").strip()
        if not sid_target:
            raise ValueError("session_id 参数为空")
        if label is not None:
            normalize_subagent_label(label, allow_none=False)
        mgr = self._bind_manager_state(self._resolve_manager())
        parent_sid = self._current_session_id()
        if not parent_sid:
            raise ValueError("当前父会话 id 不可用，无法写入名单")
        sm = self._session_mgr()
        if sm is None:
            raise ValueError("会话存储不可用，无法校验目标会话")
        loader = getattr(sm, "load_detail", None)
        if not callable(loader):
            raise ValueError("会话存储不支持只读详情读取，无法校验目标会话")
        try:
            detail = loader(sid_target)
        except Exception as exc:                                # noqa: BLE001
            raise ValueError(f"读取目标会话 {sid_target} 失败: {exc}")
        if detail is None:
            raise ValueError(
                f"目标会话不存在: {sid_target}——目标须已存在且为 subagent；"
                f"请先创建会话并 /sessions tag {sid_target} subagent")
        cp = detail.get("checkpoint") or {}
        agent_type = cp.get("agent_type")
        if agent_type != "subagent":
            raise ValueError(
                f"目标会话 {sid_target} 不是子代理"
                f"（agent_type={agent_type or 'primary'}）——"
                f"请先运行 /sessions tag {sid_target} subagent")
        if sid_target == parent_sid:
            raise ValueError(
                f"不能将当前会话自身加入当前子代理名单: {sid_target}"
                f"（目标 id 不能等于当前会话自身 id）")
        with self._lock():
            return mgr.add_roster_entry(sid_target, label)

    # ---- 11 工具后端（委托底座 + 产品安全/锁语义） ------------------
    def subagent_create(self, task: str, subagent_type: str | None = None,
                        **kwargs: Any) -> Any:
        return self._delegate("subagent_create", task, subagent_type, **kwargs)

    def subagent_resume(self, subagent_id: str, task: str,
                        subagent_type: str | None = None,
                        **kwargs: Any) -> Any:
        return self._delegate("subagent_resume", subagent_id, task,
                              subagent_type, **kwargs)

    def subagent_background(self, task: str, subagent_type: str | None = None,
                            depends_on: str | None = None,
                            **kwargs: Any) -> dict:
        return self._delegate("subagent_background", task, subagent_type,
                              depends_on=depends_on, **kwargs)

    def subagent_list(self, status: str | None = None,
                      subagent_type: str = "",
                      limit: int | None = None,
                      offset: int = 0) -> dict:
        return self._delegate("subagent_list", status, subagent_type,
                              limit, offset)

    def subagent_status(self, subagent_id: str) -> dict:
        return self._delegate("subagent_status", subagent_id)

    def subagent_session(self, subagent_id: str, query: str = "",
                         limit: int = 200, offset: int = 0, *,
                         before: str | None = None, max_chars: int = 300,
                         include_tool_outputs: bool = False) -> dict:
        return self._delegate(
            "subagent_session", subagent_id, query, limit, offset,
            before=before, max_chars=max_chars,
            include_tool_outputs=include_tool_outputs)

    def subagent_wait(self, subagent_id: str,
                      timeout_ms: int | None = None) -> str:
        return self._delegate("subagent_wait", subagent_id, timeout_ms)

    def subagent_steer(self, subagent_id: str, message: str) -> str:
        return self._delegate("subagent_steer", subagent_id, message)

    def subagent_cancel(self, subagent_id: str, flush: bool = False) -> dict:
        with self._lock():
            return self._delegate("subagent_cancel", subagent_id, flush=flush)

    def subagent_cancel_all(self, scope: str = "background") -> dict:
        with self._lock():
            return self._delegate("subagent_cancel_all", scope)

    def subagent_update(self, subagent_id: str, label: str) -> dict:
        with self._lock():
            return self._delegate("subagent_update", subagent_id, label)

    def subagent_remove(self, subagent_id: str) -> dict:
        with self._lock():
            return self._delegate("subagent_remove", subagent_id)

    # ---- subagent_delete：产品完整安全规则 --------------------------
    def _scan_referrers(self, sdir: Path, target_sid: str, *,
                        exclude_sid: str) -> list[str]:
        """扫描当前 sessions 目录内所有 `.state/subagent.json` 名单引用者。"""
        refs: list[str] = []
        if not sdir.is_dir():
            return refs
        for entry in sorted(sdir.iterdir(), key=lambda p: p.name):
            if not entry.is_dir():
                continue
            ref_sid = entry.name
            if ref_sid.startswith(".") or ref_sid == exclude_sid:
                continue
            state_dir = entry / ".state"
            if not (state_dir / "subagent.json").is_file():
                continue
            store = ToolStateStore(state_dir, tool="subagent", mkdir=False)
            try:
                raw = store.read(ROSTER_STATE_KEY)
            except Exception as exc:                            # noqa: BLE001
                raise ValueError(
                    f"扫描名单状态损坏（会话 {ref_sid}）: {exc}")
            if raw is None:
                continue
            try:
                data = validate_roster_data(copy.deepcopy(raw))
            except ValueError as exc:
                raise ValueError(
                    f"扫描名单状态非法（会话 {ref_sid}）: {exc}")
            if target_sid in data["entries"]:
                refs.append(ref_sid)
        return refs

    def _child_roster_entries(self, sdir: Path, sid: str) -> list[dict]:
        state_dir = sdir / sid / ".state"
        if not (state_dir / "subagent.json").is_file():
            return []
        store = ToolStateStore(state_dir, tool="subagent", mkdir=False)
        try:
            raw = store.read(ROSTER_STATE_KEY)
        except Exception as exc:                                # noqa: BLE001
            raise ValueError(f"子会话 {sid} 的名单状态损坏: {exc}")
        if raw is None:
            return []
        try:
            data = validate_roster_data(copy.deepcopy(raw))
        except ValueError as exc:
            raise ValueError(f"子会话 {sid} 的名单状态非法: {exc}")
        return list(data["entries"].values())

    def _plan_descendants(self, sdir: Path, root_sid: str) -> tuple[list[str], dict[str, str]]:
        """cascade 后代规划（BFS/递归；深度上限 + 环检测 fail-visible）。"""
        descendants: list[str] = []
        parents: dict[str, str] = {}
        visited: set[str] = {root_sid}

        def walk(parent: str, chain: list[str], depth: int) -> None:
            entries = self._child_roster_entries(sdir, parent)
            for e in entries:
                child = str(e.get("subagent_id") or "").strip()
                if not child:
                    raise ValueError(f"子会话 {parent} 的名单条目缺少 subagent_id")
                if child in chain:
                    raise ValueError(
                        "嵌套子名单存在环: " + " -> ".join(chain + [child]))
                if child in visited:
                    continue
                if depth + 1 > _NESTED_MAX_DEPTH:
                    raise ValueError(
                        f"嵌套子名单超过深度上限 {_NESTED_MAX_DEPTH}: "
                        f"{' -> '.join(chain + [child])}")
                visited.add(child)
                descendants.append(child)
                parents[child] = parent
                walk(child, chain + [child], depth + 1)

        walk(root_sid, [root_sid], 0)
        return descendants, parents

    def subagent_delete(self, subagent_id: str, *, force: bool = False,
                        cascade: bool = False) -> dict:
        sid = str(subagent_id or "").strip()
        if not sid:
            raise ValueError("subagent_id 参数为空")
        mgr = self._bind_manager_state(self._resolve_manager())
        sm = self._session_mgr()
        if sm is None:
            raise ValueError("会话存储不可用，无法删除会话")
        sdir = self._sessions_dir()
        if sdir is None:
            raise ValueError("sessions_dir 不可用，无法扫描名单引用")
        # 当前名单成员 + 运行中/后台/租约拒绝（display_status 反映 live）
        disp = mgr.subagent_status(sid)
        dstatus = str(disp.get("display_status") or disp.get("status") or "")
        if dstatus == "running":
            raise ValueError(f"子代理运行中，拒绝 delete: {sid}")
        if dstatus == "background":
            raise ValueError(f"子代理后台任务运行中，拒绝 delete: {sid}")
        lease_fn = getattr(mgr, "_session_lease_held", None)
        if callable(lease_fn):
            try:
                lease_held = bool(lease_fn(sid))
            except Exception:                                   # noqa: BLE001
                lease_held = False
            if lease_held:
                raise ValueError(f"子代理会话持写租约，拒绝 delete: {sid}")
        elif getattr(sm, "writer_lease", lambda _sid: None)(sid) is not None:
            raise ValueError(f"子代理会话持写租约，拒绝 delete: {sid}")
        # 目标会话存在（悬空 → fail-visible 提示 remove）
        loader = getattr(sm, "load_detail", None)
        if callable(loader):
            try:
                detail = loader(sid)
            except Exception as exc:                            # noqa: BLE001
                raise ValueError(f"读取子会话 {sid} 失败: {exc}")
        else:
            detail = True
        if detail is None:
            raise ValueError(
                f"子会话不存在: {sid}（悬空名单条目——请用 subagent_remove "
                f"清理名单，不使用 delete）")
        parent_sid = self._current_session_id()
        with self._lock():
            # 共享引用：当前 sessions 目录内所有 .state 名单（排除当前父名单）
            refs = self._scan_referrers(sdir, sid, exclude_sid=parent_sid)
            if refs and not force:
                raise ValueError(
                    f"子代理 {sid} 被其他名单引用: {', '.join(refs)}——"
                    f"默认拒绝删除（需 force=true；force 后其他名单保留 "
                    f"missing 条目且不自动修改）")
            # 嵌套子名单
            child_entries = self._child_roster_entries(sdir, sid)
            descendants: list[str] = []
            if child_entries and not cascade:
                ids = [str(e.get("subagent_id") or "") for e in child_entries]
                raise ValueError(
                    f"子会话 {sid} 自身名单非空（{', '.join(ids)}）——"
                    f"默认拒绝删除；请 cascade=true 先列后代清单并按深度/环"
                    f"保护递归，或先清理其子名单")
            if child_entries and cascade:
                descendants, parents = self._plan_descendants(sdir, sid)
                # 后代共享引用（排除其遍历父名单）
                for desc in descendants:
                    desc_refs = self._scan_referrers(
                        sdir, desc, exclude_sid=parents.get(desc, ""))
                    if desc_refs and not force:
                        raise ValueError(
                            f"后代会话 {desc} 被其他名单引用: "
                            f"{', '.join(desc_refs)}——默认拒绝（需 force=true）")
                # 删除前校验全部后代存在且无租约（不提前局部删除）
                for desc in descendants:
                    if callable(lease_fn):
                        try:
                            held = bool(lease_fn(desc))
                        except Exception:                       # noqa: BLE001
                            held = False
                        if held:
                            raise ValueError(
                                f"后代会话 {desc} 持写租约，拒绝 delete")
                    if callable(loader):
                        try:
                            desc_detail = loader(desc)
                        except Exception as exc:                # noqa: BLE001
                            raise ValueError(
                                f"读取后代会话 {desc} 失败: {exc}")
                        if desc_detail is None:
                            raise ValueError(
                                f"后代会话不存在: {desc}（悬空条目——"
                                f"请从其父名单 remove 清理）")
            # 物理删除单路：session_mgr.delete（SessionService.delete 同源委托）
            deleter = getattr(sm, "delete", None)
            if not callable(deleter):
                raise ValueError("会话存储不支持 delete，无法物理删除")
            # 深度优先：先删后代（按规划逆序保证子先于父），再删目标
            for desc in reversed(descendants):
                try:
                    ok = bool(deleter(desc))
                except Exception as exc:                        # noqa: BLE001
                    raise ValueError(f"删除后代会话 {desc} 失败: {exc}")
                if not ok:
                    raise ValueError(f"删除后代会话 {desc} 失败（不谎报已删）")
            try:
                ok = bool(deleter(sid))
            except Exception as exc:                            # noqa: BLE001
                raise ValueError(f"删除子会话 {sid} 失败: {exc}")
            if not ok:
                raise ValueError(f"删除子会话 {sid} 失败（不谎报已删）")
            # 成功后移除当前名单条目
            try:
                mgr.subagent_remove(sid)
            except Exception as exc:                            # noqa: BLE001
                raise ValueError(
                    f"会话 {sid} 已删除，但移除当前名单条目失败: {exc}")
            return {
                "subagent_id": sid,
                "deleted": True,
                "descendants": descendants,
                "force": bool(force),
                "cascade": bool(cascade),
            }


def build_product_subagent_backend(manager: Any, *,
                                   sessions_dir: str | Path | None = None,
                                   work_dir: str | Path | None = None,
                                   ) -> ProductSubAgentBackend:
    """构造产品 backend（唯一工厂；装配/补全共用同一实例）。"""
    return ProductSubAgentBackend(
        manager, sessions_dir=sessions_dir, work_dir=work_dir)
