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
from typing import Any

from deeparche.product.orch import workspaces as _workspaces
from deeparche.product.orch.paths import sessions_dir
from deeparche.product.orch.session_store import make_session_store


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
class WorkspaceTreeRow:
    """`tree` 行（会话元数据现算；readable=False = 会话目录不可读）。"""

    entry: _workspaces.WorkspaceEntry
    sessions: tuple[Any, ...] = ()
    readable: bool = True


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

    def list(self) -> list[_workspaces.WorkspaceEntry]:
        """登记条目（本地 > 用户合并视图，保持 `entries_for` 的声明语义）。"""
        return _workspaces.entries_for(self.work_dir)

    def path_candidate(self, ref: str) -> str:
        """输入路径按 work_dir 锚定并 realpath 归一（绝对路径不组合）。"""
        text = str(ref or "").strip()
        if text and not os.path.isabs(text):
            text = os.path.join(self.work_dir, text)
        return _workspaces.normalize_path(text or self.work_dir)

    def get(self, ref: str) -> _workspaces.WorkspaceEntry | None:
        """按**精确路径**取条目（相对引用按 work_dir 锚定；不查别名/名称）。"""
        key = _workspaces.path_key(self.path_candidate(ref))
        for entry in self.list():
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

    # ---- 写操作（只写用户级/条目所在层——复用 workspaces 写纪律）----

    def create(self, ref: str) -> WorkspaceCreateResult:
        """登记路径（缺省/空引用 = 当前 work_dir）——去重后写用户级声明。"""
        path = self.path_candidate(ref)
        if not os.path.isdir(path):
            raise WorkspacePathMissing(path)
        key = _workspaces.path_key(path)
        for entry in self.list():
            if _workspaces.path_key(entry.path) == key:
                return WorkspaceCreateResult(path=path, entry=entry,
                                             created=False)
        entry = _workspaces.add_workspace(path)
        return WorkspaceCreateResult(path=entry.path, entry=entry, created=True)

    def update(self, target: str | _workspaces.WorkspaceEntry,
               alias: str) -> _workspaces.WorkspaceEntry | None:
        """设/清别名（唯一性校验；空别名 = 清除；写条目所在层）。"""
        entry = self._entry(target)
        if entry is None:
            return None
        key = _workspaces.alias_key(alias)
        if key:
            conflicts = [
                e.path for e in self.list()
                if e.alias and _workspaces.alias_key(e.alias) == key
                and e.path != entry.path
            ]
            if conflicts:
                raise WorkspaceAliasConflict(alias, conflicts)
        return _workspaces.set_alias(entry.path, alias, work_dir=self.work_dir)

    def delete(self, target: str | _workspaces.WorkspaceEntry) -> dict | None:
        """摘除**用户级**登记（不删会话文件；本地层声明 ⇒ ValueError 可见拒绝）。"""
        entry = self._entry(target)
        if entry is None:
            return None
        return _workspaces.remove_workspace(entry.path)

    # ---- 会话树 ----

    def sessions(self, path: str) -> list[Any]:
        """按工作区读取会话元数据（存储构造单源 `make_session_store`）。"""
        store = make_session_store(sessions_dir(self.path_candidate(path)))
        return store.list_sessions()

    def tree(self) -> list[WorkspaceTreeRow]:
        """按工作区组织会话树（置顶优先，其余按路径——现算、零机写状态）。"""
        rows = sorted(self.list(), key=lambda e: (not e.pinned, str(e.path)))
        out: list[WorkspaceTreeRow] = []
        for entry in rows:
            if not os.path.isdir(entry.path):
                out.append(WorkspaceTreeRow(entry=entry))
                continue
            try:
                sessions = tuple(self.sessions(entry.path))
            except Exception:  # noqa: BLE001 —— 会话目录损坏不阻断其它工作区
                out.append(WorkspaceTreeRow(entry=entry, readable=False))
                continue
            out.append(WorkspaceTreeRow(entry=entry, sessions=sessions))
        return out

    # ---- 内部 ----

    def _entry(self, target: str | _workspaces.WorkspaceEntry
               ) -> _workspaces.WorkspaceEntry | None:
        if isinstance(target, _workspaces.WorkspaceEntry):
            return target
        return self.resolve(target)
