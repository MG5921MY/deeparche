"""会话存储装配（**构造单源**）+ 会话旁路产物名册（**生命周期单源**）。

本模块解决两件事（它们同一根因：会话产物的"集合"没有单一权威）
--------------------------------------------------------------------

**① 构造单源**：`make_session_store(sessions_dir)`

此前 `FileSessionStore(...)` 在 4 处各自构造（CLI 主入口 / 服务面 + 其 work_dir
重绑 / `/sessions copy` 目标 / 工作区列举）。其中 CLI 那处传的是**相对常量**
`SESSIONS_DIR`（`Path(".deeparche")/"sessions"`）⇒ 锚 **cwd**，而服务面与工具状态
锚 **work_dir** ⇒ `--work-dir X`（X≠cwd）时**会话落 cwd、工具状态落 X**：
`/fork` 复制的源目录与状态真实落点不是同一个目录（**路径锚分叉**）。
收敛成工厂后，新增构造点自动继承全部会话级能力（**"新需求只改很少代码"**）。

**② 旁路产物名册**：`register_sidecar` / `fork_sidecars`（+ 删除经
`FileSessionStore.delete` 的 `session_entries`——**不再**另设 `drop_sidecars`，
F5 2026-10-13：同一批产物只能有一条清理路径）

会话在 `sessions_dir` 下的产物不止平台自有格式（manifest / 段 / WAL）——产品与工具
还会放自己的会话级产物（如目录形态的 `<sid>/.state/`）。这些"谁参与会话生命周期"
此前**没有名册**：`/fork` 里硬编码调一个函数、`/sessions copy` 完全不带（目录产物
被 `is_file()` 漏掉）、删除只删一半 ⇒ 每加一个家族都要改多处。
现改为**登记制**：家族实现 `Sidecar` 并登记一次；三个生命周期入口只遍历名册。

分工（谁改多少）
----------------

============================  ==========================================
新需求                         改动量
============================  ==========================================
新工具要会话级状态             **0**（写 `<sid>/.state/<工具>.json` 即被携带——
                              名册按**目录**枚举，不按工具名清单）
新家族（非工具）               `register_sidecar(...)` **1 行**（装配期）
新生命周期动作                 `scan_sidecars` / 底座原语 —— 既有代码 0 改动
`/fork` `/sessions copy` 删除  **永不改**（只依赖名册）
============================  ==========================================

分层（为什么在这里，而不是底座 orch 或 core）
---------------------------------------------

- **名册与生命周期**属产品编排（会话生命周期是编排职责）⇒ `product/orch/`；
- **通用能力在底座 orch**（平台零约定——ROADMAP §零）：
  `FileSessionStore(extra_entries=…)`（**依赖倒置**：平台不知道条目是什么）、
  `copy_session_entries` / `remove_session_entries`（唯一搬运/清理语义）、
  `SessionEntry`（相对路径条目）。非当前产品的调用方经同一参数使用该能力。
- 本模块只提供**契约**：哪些条目属于会话、新会话的条目怎么改名、会话存储锚哪里。
  产品**调用**底座通用实现，**不重造**搬运逻辑（单源原则闸门）。

**物理 fork 产物复制（PLAN-000449）**：`fork_session_state` 复制
attachments/uploads + sidecar 名册，统一 rebase attachment metadata，
排除 `.locks`/supervisor 与 `.input-attachment.lock`/`.part-*` 临时文件。

命名：用 `Sidecar`（会话**旁路产物**）而非 `artifacts` —— 后者已被
`core/subagent_result.py` 占用为"子代理产出物"，语义不同，避免混淆。
"""

from __future__ import annotations

import json
import os
import sys
import time
import uuid
import warnings
from pathlib import Path
from typing import Any, Callable, Protocol, runtime_checkable

from deeparche.orch.session import (
    FileSessionStore,
    SessionEntry,
    copy_session_entries,
    remove_session_entries,
)
from deeparche.orch.sqlite_session import SqliteSessionStore

__all__ = [
    "Sidecar", "register_sidecar", "sidecars", "clear_sidecars",
    "install_default_sidecars", "sidecar_entries", "make_session_store",
    "fork_sidecars", "fork_session_state", "session_active",
]

#: supervisor 心跳的判定窗口（秒）。心跳默认 1s 级；窗口只用于排除陈旧文件。
_SESSION_ACTIVE_MAX_AGE_S = 600.0

#: 会话产物集合绝不包含的工作区运行期路径（第一层目录名）。
_EXCLUDED_SESSION_REL_ROOTS = frozenset({".locks", "supervisor"})


def _excluded_rel(rel: str) -> bool:
    """工作区运行期路径（`.locks` / supervisor）不属于会话产物。"""
    return str(rel).split("/", 1)[0] in _EXCLUDED_SESSION_REL_ROOTS


def _pid_alive(pid: int) -> bool:
    """pid 是否存活（只查询，不向目标进程发信号）。"""
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes
        from deeparche.product.orch.checkpoint import windows_pid_alive
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        return windows_pid_alive(pid, kernel32, ctypes.get_last_error)
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def session_active(work_dir: str | Path, session_id: str, *,
                   max_age_s: float = _SESSION_ACTIVE_MAX_AGE_S) -> bool:
    """会话是否由活跃进程持有（**优先查询 OS 写租约**；心跳仅诊断）。

    RES-089：writable 会话由 ``sessions/.locks/<sid>/writer.lock`` 的 OS 锁持有，
    这里做只读非阻塞探测；锁被持有 ⇒ 活跃。没有租约时回退 supervisor
    heartbeat（`<work_dir>/.deeparche/supervisor/heartbeat-*.json`：session_id
    相同、pid 存活且 ts 未超窗）——心跳不再作为唯一活跃判定。
    """
    sid = str(session_id or "")
    if not sid:
        return False
    from deeparche.orch.session_lock import lease_is_held
    from deeparche.product.orch.paths import sessions_dir
    try:
        if lease_is_held(sessions_dir(work_dir), sid):
            return True
    except OSError:
        pass                        # 探测失败回退心跳（只读诊断）
    state_dir = Path(work_dir) / ".deeparche" / "supervisor"
    if not state_dir.is_dir():
        return False
    now = time.time()
    for path in state_dir.glob("heartbeat-*.json"):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 —— 读不到的心跳不构成活跃证据
            continue
        if not isinstance(record, dict) or str(record.get("session_id") or "") != sid:
            continue
        try:
            ts = float(record.get("ts") or 0)
            pid = int(record.get("pid") or 0)
        except (TypeError, ValueError):
            continue
        if now - ts > max_age_s:
            continue
        if _pid_alive(pid):
            return True
    return False


# ============================================================
# 契约：会话旁路产物家族
# ============================================================

@runtime_checkable
class Sidecar(Protocol):
    """会话旁路产物**家族**（结构协议——家族自持命名，通用层只搬运）。

    实现者只需回答两个问题：**"该会话下我有哪些条目"** 与 **"换会话后我叫什么"**。
    搬运/校验/回滚/清理全部由底座原语负责（不要在家族里重写这些）。
    """

    kind: str
    """家族名（小写、唯一——登记键；同名覆盖 ⇒ 装配幂等）。"""

    def entries(self, sessions_dir: Path,
                session_id: str) -> list[tuple[str, Path]]:
        """该会话在本家族下的**全部条目**：`(rel, path)`。

        - `rel` = **相对 `sessions_dir` 的路径**（含层级，如 `<sid>/.state/todo.json`）
          ——决定跨目录搬运时的落点（扁平化会让不同会话的同名产物互撞）；
        - 不存在 ⇒ `[]`（**不要造空目录/空文件**："没有"就是没有）；
        - 枚举失败应抛异常（由名册**可见告警 + 跳过**该家族——见 `sidecar_entries`）。
        """
        ...

    def fork_rel(self, rel: str, old_sid: str, new_sid: str) -> str:
        """`/fork` 用：把 `rel` 里的旧会话标识换成新会话的（返回新 `rel`）。

        **只有家族知道自己的命名**（`<old>/.state/x.json` → `<new>/.state/x.json`）；
        通用层不做字符串猜测。非本家族前缀 ⇒ 原样返回（不擅自改写别的家族）。
        """
        ...


# ============================================================
# 名册（登记制——三个生命周期入口只遍历它）
# ============================================================

_SIDECARS: dict[str, Sidecar] = {}


def register_sidecar(sidecar: Sidecar) -> None:
    """登记一个旁路产物家族（装配期调用；同名覆盖 ⇒ 幂等）。"""
    kind = str(getattr(sidecar, "kind", "") or "").strip().lower()
    if not kind:
        raise ValueError("Sidecar 需要 kind（家族名——登记键）")
    _SIDECARS[kind] = sidecar


def sidecars() -> list[Sidecar]:
    """已登记的家族（按 `kind` 排序——**确定性**：遍历顺序不依赖登记顺序）。"""
    return [_SIDECARS[k] for k in sorted(_SIDECARS)]


def clear_sidecars() -> None:
    """清空名册（**测试隔离用**——生产路径不调用）。"""
    _SIDECARS.clear()


# ============================================================
# 产品自带的家族（新增 ⇒ 只改 `install_default_sidecars` 一处）
# ============================================================

def install_default_sidecars() -> None:
    """登记**产品自带**的会话旁路产物家族（幂等；`make_session_store` 调用）。

    为什么由工厂调用而不是各装配点各调一次：**接线漂移**是本项目反复踩过的坑
    （`.tasks/EXPERIENCE/接线漂移根治与单源修复-20260914.md`）——新增一个装配入口
    忘了登记 ⇒ 该入口静默丢失"会话产物携带"能力。挂在**唯一构造点**上，
    构造会话存储 = 会话产物管理就位，结构上无法漏。
    """
    register_sidecar(_ToolStateSidecar())


class _ToolStateSidecar:
    """`<sid>/.state/` 目录（会话内工具状态）——**按目录枚举**。

    为什么按目录而不是按工具名清单：这样**新增工具零登记**——任何工具写
    `<sid>/.state/<工具>.json`（落点由 `product/tools/_state.py` 单源决定）
    都自动被 fork / 跨工作区复制 / 删除携带。

    跳过点开头的文件：原子写的临时文件（`.<name>.xxxx.tmp`）不是产物。
    目录不存在 ⇒ `[]`（**不造空目录**——否则 `/sessions copy` 会凭空多出一个条目，
    破坏"目标文件集合 == 源文件集合"的既有验收语义）。
    """

    kind = "tool_state"

    def entries(self, sessions_dir: Path,
                session_id: str) -> list[tuple[str, Path]]:
        root = Path(sessions_dir) / _session_rel_name(session_id) / ".state"
        if not root.is_dir():
            return []
        prefix = _state_rel_dir(session_id) + "/"
        out: list[tuple[str, Path]] = []
        # **递归**枚举（F6 2026-10-13）：此前只 `iterdir()` 一层 ⇒ 嵌套产物
        # （`<sid>/.state/sub/x.json`）在 fork / 复制 / 删除时被静默漏掉
        # （"按目录枚举 ⇒ 新增工具零登记"的承诺只对**扁平**条目成立）。
        # `rel` 用相对路径（POSIX 分隔符——跨平台 `rel` 语义单一）。
        for p in sorted(root.rglob("*")):
            rel = p.relative_to(root)
            # 跳过点开头的**任一层**（原子写的临时文件 `.x.tmp` 不是产物）
            if not p.is_file() or any(part.startswith(".") for part in rel.parts):
                continue
            out.append((prefix + rel.as_posix(), p))
        return out

    def fork_rel(self, rel: str, old_sid: str, new_sid: str) -> str:
        old, new = _state_rel_dir(old_sid), _state_rel_dir(new_sid)
        if rel == old or rel.startswith(old + "/"):
            return new + rel[len(old):]
        return rel


def _session_rel_name(session_id: str) -> str:
    """会话目录名（正常 id 走落点单源；隐藏 staging id 允许 `.` 开头）。"""
    sid = str(session_id or "")
    if sid.startswith("."):
        if (not sid or sid in (".", "..") or ".." in sid
                or "/" in sid or "\\" in sid or "\x00" in sid):
            raise ValueError(f"非法 staging 会话 id：{session_id!r}")
        return sid
    from deeparche.product.tools._state import session_state_dir
    return session_state_dir(Path(), sid).parent.as_posix()


def _state_rel_dir(session_id: str) -> str:
    """状态目录相对 `sessions_dir` 的路径（正常 id 走落点单源）。"""
    return f"{_session_rel_name(session_id)}/.state"


def _atomic_json_write(path: Path, payload: dict) -> None:
    from deeparche.core.atomic import replace_with_retry
    tmp = path.with_name(
        f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_text(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2),
        encoding="utf-8")
    try:
        replace_with_retry(tmp, path)
    except BaseException:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise


def _rebase_attachment_meta(path: Path, old_sid: str,
                            new_sid: str) -> bool:
    """把附件元数据 session_id / relative_path 改写到新会话（返回是否改动）。"""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"附件元数据损坏（{path}）：{exc}") from exc
    if not isinstance(data, dict):
        raise RuntimeError(f"附件元数据非对象（{path}）")
    meta = dict(data)
    changed = False
    if str(meta.get("session_id") or "") != new_sid:
        meta["session_id"] = new_sid
        changed = True
    rel = meta.get("relative_path")
    if isinstance(rel, str) and rel:
        parts = rel.replace("\\", "/").split("/")
        new_parts = list(parts)
        for idx in range(len(new_parts) - 1):
            if new_parts[idx] == old_sid and new_parts[idx + 1] == "attachments":
                new_parts[idx] = new_sid
                break
        new_rel = "/".join(new_parts)
        if new_rel != rel:
            meta["relative_path"] = new_rel
            changed = True
    if changed:
        _atomic_json_write(path, meta)
    return changed


# ============================================================
# 枚举（平台侧扫描器——唯一入口）
# ============================================================

def sidecar_entries() -> Callable[[Path, str], list[tuple[str, Path]]]:
    """给 `FileSessionStore(extra_entries=…)` 用的**扫描器**（唯一枚举入口）。

    单个家族失败 ⇒ **可见告警 + 跳过**：名册是扩展点（产品/第三方各自实现），
    一个坏家族不该让 `/fork`、`/sessions copy` 整体失效；但失败必须看得见
    （不静默吞错——项目纪律）。
    """
    def _scan(sessions_dir: Path, session_id: str) -> list[tuple[str, Path]]:
        out: list[tuple[str, Path]] = []
        seen: set[str] = set()
        for sidecar in sidecars():
            try:
                entries = sidecar.entries(sessions_dir, session_id) or []
            except Exception as exc:                                # noqa: BLE001
                warnings.warn(
                    f"会话旁路产物家族 {sidecar.kind!r} 枚举失败（已跳过）：{exc}",
                    RuntimeWarning, stacklevel=2)
                continue
            for rel, path in entries:
                rel_text = str(rel)
                if _excluded_rel(rel_text) or rel_text in seen:
                    continue
                seen.add(rel_text)
                out.append((rel_text, Path(path)))
        return out

    return _scan


# ============================================================
# 构造单源
# ============================================================

def make_session_store(sessions_dir: str | Path) -> SqliteSessionStore:
    """**会话存储的构造单源**（全部构造点走这里——路径锚 + 旁路产物一次到位）。

    - **产品默认后端 = SQLite**（PLAN-000446 Phase 2）：每会话
      `session.meta.json` + `session.db` + `attachments/`；`session.list`
      只读 meta cache，`load_window` 走 DB 索引/窗口。
    - **锚**：`sessions_dir` 由调用方**显式**给出（本层不发现路径——与平台
      "零约定"同纪律）；调用方按会话工作区构造（`local_path(work_dir, "sessions")`）。
    - **旁路产物**：装上 `sidecar_entries()` ⇒ 该存储的复制/移动/删除**自动**
      覆盖全部已登记家族（新增家族无需改任何构造点）。
    - **零兼容**：不探测/回退 0.50.10 File 旧目录；旧格式由迁移脚本处理，
      运行时遇到旧目录 fail-visible（提示运行迁移脚本）。
    """
    install_default_sidecars()
    return SqliteSessionStore(
        Path(sessions_dir), extra_entries=sidecar_entries())


def make_legacy_file_store(sessions_dir: str | Path) -> FileSessionStore:
    """0.50.10 File 格式迁移读取器（仅显式迁移工具使用；不进运行时路径）。

    ``FileSessionStore`` 构造集中在本文件（落点单源守卫）；迁移工具要读取
    旧 File 物理格式而非产品默认 SQLite，因此经此显式入口取得 File 后端。
    """
    return FileSessionStore(Path(sessions_dir))


# ============================================================
# 生命周期入口（三个动作 × 名册遍历——新增家族零改动）
# ============================================================

def _entries_of(sidecar: Sidecar, sessions_dir: Path,
                session_id: str, *, strict: bool = False
                ) -> list[tuple[str, Path]]:
    """取某家族在某会话下的条目；失败 ⇒ 可见告警 + 返回空（不阻断其余家族）。"""
    try:
        entries = list(sidecar.entries(sessions_dir, session_id) or [])
    except Exception as exc:                                        # noqa: BLE001
        msg = (f"会话旁路产物家族 {sidecar.kind!r} 枚举失败（已跳过）：{exc}")
        if strict:
            raise RuntimeError(msg) from exc
        warnings.warn(msg, RuntimeWarning, stacklevel=2)
        return []
    return [(str(rel), Path(path)) for rel, path in entries
            if not _excluded_rel(str(rel))]


def fork_sidecars(sessions_dir: str | Path, old_sid: str, new_sid: str,
                  *, strict: bool = False) -> int:
    """`/fork`：把旧会话的旁路产物**复制**到新会话（返回复制的文件数）。

    **复制而非移动**：fork 语义 = "分叉出新会话，**原会话保留**" ⇒ 两边都要有状态。
    搬运走底座通用原语（**同一套** sha256 校验与失败回滚）；`rel` 的换名由家族
    自持（`Sidecar.fork_rel`）。单个家族复制失败 ⇒ 默认可见告警（不阻断分叉本身）；
    `strict=True`（fork 核心事务）⇒ 抛出 `RuntimeError`，由调用方 cleanup 新会话，
    不留下缺旁路产物的半成品。

    注（F5 2026-10-13）：**没有**对称的 `drop_sidecars`——删除会话由
    `FileSessionStore.delete` 经 `session_entries`（含名册家族）**一次**收口。
    此前两者都清同一批 ⇒ 破坏单源（且后者恒返回 0，"旁路产物 N 份"成死分支）。
    """
    root = Path(sessions_dir)
    total = 0
    copied_targets: list[SessionEntry] = []
    try:
        for sidecar in sidecars():
            entries = _entries_of(sidecar, root, old_sid, strict=strict)
            if not entries:
                continue
            remapped = [
                SessionEntry(sidecar.fork_rel(rel, old_sid, new_sid), path)
                for rel, path in entries]
            result = copy_session_entries(remapped, root)
            if result.get("ok"):
                total += len(result.get("copied") or [])
                copied_targets.extend(
                    SessionEntry(e.rel, root / e.rel) for e in remapped)
            else:
                msg = (f"会话旁路产物家族 {sidecar.kind!r} 复制失败"
                       f"（{result.get('reason')}）——新会话 {new_sid} 该家族状态缺失")
                if strict:
                    raise RuntimeError(msg)
                warnings.warn(msg, RuntimeWarning, stacklevel=2)
    except BaseException:
        if strict and copied_targets:
            remove_session_entries(copied_targets, root)
        raise
    return total


def fork_session_state(sessions_dir: str | Path, old_sid: str, new_sid: str,
                       *, strict: bool = False,
                       metadata_session_id: str | None = None) -> int:
    """`/fork`：复制会话目录内状态（attachments/uploads + sidecars/.state）。

    - **不复制** meta/db 本体（fork 事件 prefix 重建新 DB）；
    - **不触碰** `sessions/.locks` 与工作区 `supervisor`；附件锁
      `.input-attachment.lock` 与未完成 `.part-*` 临时文件也不复制；
    - 附件元数据 `.input-attachment.json` 统一 rebase：`session_id` 与
      `relative_path` 归属新会话（`metadata_session_id` 缺省 = `new_sid`；
      staging 目录发布前用该参数指向最终 sid）；
    - 失败时 `strict=True` 抛出 `RuntimeError`（由调用方清理新会话全部产物）；
      附件已复制但旁路产物失败时先回滚本次附件副本，不留半套。
    """
    from deeparche.product.orch.input_attachment import (
        LOCK_FILENAME,
        META_FILENAME,
    )

    root = Path(sessions_dir)
    old_name = _session_rel_name(old_sid)
    new_rel = _session_rel_name(new_sid)
    old_dir = root / old_name
    new_dir = root / new_rel
    meta_sid = (str(metadata_session_id)
                if metadata_session_id is not None else new_rel)
    total = 0
    copied_targets: list[SessionEntry] = []
    attachments = old_dir / "attachments"
    if attachments.is_dir():
        entries: list[SessionEntry] = []
        att_entries: list[tuple[Path, str]] = []
        for path in sorted(attachments.rglob("*")):
            if not path.is_file():
                continue
            if (path.name == LOCK_FILENAME
                    or path.name.startswith(".part-")):
                continue
            rel_in = path.relative_to(attachments).as_posix()
            entries.append(SessionEntry(f"{new_rel}/attachments/{rel_in}", path))
            att_entries.append((path, rel_in))
        if entries:
            result = copy_session_entries(entries, root)
            if result.get("ok"):
                total += len(result.get("copied") or [])
                copied_targets = [SessionEntry(e.rel, root / e.rel)
                                  for e in entries]
                try:
                    for src_path, rel_in in att_entries:
                        if src_path.name != META_FILENAME:
                            continue
                        dst = new_dir / "attachments" / rel_in
                        _rebase_attachment_meta(
                            dst, str(old_sid), meta_sid)
                except BaseException as exc:
                    if strict and copied_targets:
                        remove_session_entries(copied_targets, root)
                    if strict:
                        raise RuntimeError(
                            f"会话附件元数据 rebase 失败（{exc}）——"
                            f"新会话 {new_sid} 附件元数据缺失") from exc
                    warnings.warn(
                        f"会话附件元数据 rebase 失败（{exc}）",
                        RuntimeWarning, stacklevel=2)
            else:
                msg = (f"会话附件复制失败（{result.get('reason')}）——"
                       f"新会话 {new_sid} 附件缺失")
                if strict:
                    raise RuntimeError(msg)
                warnings.warn(msg, RuntimeWarning, stacklevel=2)
    try:
        total += fork_sidecars(sessions_dir, old_sid, new_sid, strict=strict)
    except BaseException:
        if strict and copied_targets:
            remove_session_entries(copied_targets, root)
        raise
    return total
