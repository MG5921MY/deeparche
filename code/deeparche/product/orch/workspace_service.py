"""工作区领域服务（`/workspace` 业务单源——登记/解析/树/信任状态）。

2026-12-07 T1（PLAN-000406 §15.3）：`/workspace` 的业务从命令层抽出——
命令 handler 只做 tokenize / grammar 错误 / 调用本服务 / 渲染。
本服务复用 `product/orch/workspaces.py`（配置即声明的信任清单）与
`product/orch/session_store.py`（会话元数据），不新增注册表/第二套路径语义。

**`use` 不属于本服务**：切换工作区是 Host 生命周期语义（重装配 + 新会话），
仍由命令适配器调用 `product/orch/reload.py::reload_workspace` 单源序列。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Callable

from deeparche.product.orch import workspaces as _workspaces
from deeparche.product.orch.paths import sessions_dir
from deeparche.product.orch.session_service import (
    SESSION_LIST_DEFAULT_LIMIT,
    SessionListPage,
    SessionService,
    cursor_scope,
    decode_page_cursor,
    encode_page_cursor,
)
from deeparche.product.orch.session_store import make_session_store

WORKSPACE_LIST_DEFAULT_LIMIT = 50
WORKSPACE_LIST_MAX_LIMIT = 500


def validate_workspace_list_limit(limit: Any) -> int:
    """工作区列表 limit 校验（正整数 + 硬上限；<=0/非法类型拒绝）。"""
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError(f"limit 必须是正整数：{limit!r}")
    if limit > WORKSPACE_LIST_MAX_LIMIT:
        raise ValueError(
            f"limit 不能超过 {WORKSPACE_LIST_MAX_LIMIT}：{limit}")
    return int(limit)


def _workspace_sort_key(entry: Any) -> tuple[int, str]:
    """稳定排序键：置顶优先 + 工作区路径（workspace_id）唯一 tie-break。"""
    return (0 if bool(getattr(entry, "pinned", False)) else 1,
            str(getattr(entry, "path", "") or ""))


def _decode_workspace_cursor(
        cursor: Any, *, scope: str) -> tuple[int, str] | None:
    if cursor is None:
        return None
    data = decode_page_cursor(cursor, kind="workspace_list", scope=scope)
    key = data.get("k")
    if len(key) != 2:
        raise ValueError("非法 cursor")
    rank, workspace_id = key
    if isinstance(rank, bool) or rank not in (0, 1):
        raise ValueError("非法 cursor")
    if not isinstance(workspace_id, str) or not workspace_id:
        raise ValueError("非法 cursor")
    return (int(rank), workspace_id)


class WorkspacePathMissing(ValueError):
    """`create` 目标不是目录（fail-visible；handler 映射 not_found）。"""

    def __init__(self, path: str) -> None:
        self.path = path
        super().__init__(f"目录不存在：{path}")


class WorkspaceAliasConflict(ValueError):
    """`update` 别名与其它条目冲突（handler 列冲突项，不静默择一）。"""

    def __init__(self, alias: str, conflicts: list[str]) -> None:
        self.alias = alias
        self.conflicts = tuple(conflicts)
        super().__init__(
            f"别名 {alias!r} 已被占用：{'; '.join(str(x) for x in conflicts)}")


@dataclass(frozen=True)
class WorkspaceCreateResult:
    """`create` 结果（created=False = 已登记去重；path 为归一候选）。"""

    path: str
    entry: _workspaces.WorkspaceEntry
    created: bool


@dataclass(frozen=True)
class WorkspaceListPage:
    """工作区登记分页（置顶优先 + 路径 tie-break；不构造会话树）。"""

    entries: tuple[_workspaces.WorkspaceEntry, ...]
    next_cursor: str | None = None
    has_more: bool = False


@dataclass(frozen=True)
class WorkspaceTrustStatus:
    """路径信任状态（登记 + 当前显式 work_dir 推导——无独立状态字段）。"""

    path: str
    trusted: bool
    exact: bool
    active: bool
    entry: _workspaces.WorkspaceEntry | None = None


class WorkspaceService:
    """工作区领域服务（基准 = `work_dir`，与命令 `ctx.work_dir` 同源）。"""

    def __init__(self, work_dir: str | None = None) -> None:
        self.work_dir = str(work_dir or "").strip() or str(os.getcwd())

    # ---- 查询 ----

    def _all_entries(self) -> list[_workspaces.WorkspaceEntry]:
        """当前 work_dir 生效配置真源的单源条目（不合并层；不暴露无界列表）。"""
        return _workspaces.entries_for(self.work_dir)

    def list(self, *, limit: int = WORKSPACE_LIST_DEFAULT_LIMIT,
             cursor: str | None = None) -> WorkspaceListPage:
        """工作区登记分页（置顶优先 + 路径 tie-break；不扫描会话）。"""
        size = validate_workspace_list_limit(limit)
        scope = cursor_scope(self.work_dir)
        after_key = _decode_workspace_cursor(cursor, scope=scope)
        rows = sorted(self._all_entries(), key=_workspace_sort_key)
        if after_key is not None:
            rows = [e for e in rows if _workspace_sort_key(e) > after_key]
        has_more = len(rows) > size
        page_rows = rows[:size]
        next_cursor = None
        if has_more and page_rows:
            key = _workspace_sort_key(page_rows[-1])
            next_cursor = encode_page_cursor({
                "v": 1,
                "kind": "workspace_list",
                "scope": scope,
                "k": [key[0], key[1]],
            })
        return WorkspaceListPage(
            entries=tuple(page_rows),
            next_cursor=next_cursor,
            has_more=has_more,
        )

    def path_candidate(self, ref: str) -> str:
        """输入路径按 work_dir 锚定并 realpath 归一（绝对路径不组合）。"""
        text = str(ref or "").strip()
        if text and not os.path.isabs(text):
            text = os.path.join(self.work_dir, text)
        return _workspaces.normalize_path(text or self.work_dir)

    def get(self, ref: str) -> _workspaces.WorkspaceEntry | None:
        """按**精确路径**取条目（相对引用按 work_dir 锚定；不查别名/名称）。"""
        key = _workspaces.path_key(self.path_candidate(ref))
        for entry in self._all_entries():
            if _workspaces.path_key(entry.path) == key:
                return entry
        return None

    def resolve(self, ref: str) -> _workspaces.WorkspaceEntry | None:
        """引用解析：**路径精确 > alias（casefold）> name（casefold）**。

        歧义（多条同名/同别名）⇒ ValueError 列候选（可见拒绝）。
        """
        return _workspaces.resolve_workspace_ref(ref, work_dir=self.work_dir)

    def trust_status(self, path: str | None = None) -> WorkspaceTrustStatus:
        """路径信任状态（精确命中登记 = 信任；`active` = 精确当前 work_dir）。

        子目录不继承：`match_workspace` 只认精确路径；不新增独立状态字段。
        """
        target = self.path_candidate(path or self.work_dir)
        entry, exact = _workspaces.match_workspace(target)
        active = (
            entry is not None
            and _workspaces.path_key(target)
            == _workspaces.path_key(_workspaces.normalize_path(self.work_dir))
        )
        return WorkspaceTrustStatus(
            path=target, trusted=entry is not None, exact=exact,
            active=active, entry=entry)

    def startup_trust(
            self, path: str, *,
            interactive: bool,
            allow_flag: bool = False,
            confirm: Callable[[str], bool] | None = None,
    ) -> _workspaces.TrustDecision:
        """启动信任决策（canonical `require_trusted` 单源——不复制写逻辑）。

        路径按服务 `work_dir` 锚定后交给 `workspaces.require_trusted`：
        `y` ⇒ `joined`（写目标自身 `config_write_target` 真源）；
        `--allow-workdir` ⇒ `allow-flag`（一次性放行、不写）；`n`/非交互 ⇒
        `refused`。返回内部 `TrustDecision`，公共 DTO 映射由 Harness
        facade 单源完成。
        """
        target = self.path_candidate(path)
        return _workspaces.require_trusted(
            target, interactive=interactive, allow_flag=allow_flag,
            confirm=confirm)

    # ---- 写操作（写当前 work_dir 的 config_write_target——读写同址）----

    def create(self, ref: str) -> WorkspaceCreateResult:
        """登记路径（缺省/空引用 = 当前 work_dir）——写当前真源并读回。"""
        path = self.path_candidate(ref)
        if not os.path.isdir(path):
            raise WorkspacePathMissing(path)
        key = _workspaces.path_key(path)
        for entry in self._all_entries():
            if _workspaces.path_key(entry.path) == key:
                return WorkspaceCreateResult(path=path, entry=entry,
                                             created=False)
        entry = _workspaces.add_workspace(path, work_dir=self.work_dir)
        return WorkspaceCreateResult(path=entry.path, entry=entry, created=True)

    def update(self, target: str | _workspaces.WorkspaceEntry,
               alias: str) -> _workspaces.WorkspaceEntry | None:
        """设/清别名（唯一性校验；空别名 = 清除；写当前 work_dir 真源）。"""
        entry = self._entry(target)
        if entry is None:
            return None
        key = _workspaces.alias_key(alias)
        if key:
            conflicts = [
                e.path for e in self._all_entries()
                if e.alias and _workspaces.alias_key(e.alias) == key
                and e.path != entry.path
            ]
            if conflicts:
                raise WorkspaceAliasConflict(alias, conflicts)
        return _workspaces.set_alias(entry.path, alias, work_dir=self.work_dir)

    def delete(self, target: str | _workspaces.WorkspaceEntry) -> dict | None:
        """摘除当前真源声明（不删会话文件；写当前 work_dir 的读写目标）。"""
        entry = self._entry(target)
        if entry is None:
            return None
        return _workspaces.remove_workspace(
            entry.path, work_dir=self.work_dir)

    # ---- 会话目录（与 Harness 共用 SessionService 单源） ----

    def catalog(self, path: str) -> SessionService:
        """按工作区构造会话目录服务（`make_session_store` 构造单源）。"""
        root = self.path_candidate(path)
        return SessionService(
            make_session_store(sessions_dir(root)), work_dir=root)

    def sessions(self, path: str, *, view: str = "main",
                 limit: int = SESSION_LIST_DEFAULT_LIMIT,
                 cursor: str | None = None) -> SessionListPage:
        """按工作区读取会话元数据页（与 `session.list` 同一 SessionService 单源）。"""
        return self.catalog(path).list(view=view, limit=limit, cursor=cursor)

    # ---- 内部 ----

    def _entry(self, target: str | _workspaces.WorkspaceEntry
               ) -> _workspaces.WorkspaceEntry | None:
        if isinstance(target, _workspaces.WorkspaceEntry):
            return target
        return self.resolve(target)
