"""能力快照与变更通知（A5——2026-09-15 用户定稿）。

职责（产品约定层）：
- 能力快照文件 `<work_dir>/.deeparche/capabilities.snapshot.json` 的读写
  （**跨会话**对比的权威依据——解决"重启后模型不知道变了"）；
- 启动同步：上次快照 vs 当前能力 → 记入家族变更表（待推送）；
- "发生即通知"的**摘要组装**（聚合计数 + 少量名字 + 截断——防注入风暴）。

家族自身拥有变更记录（SkillManager / MCPManager）——本模块经 duck-typing
调用其 `snapshot()/apply_snapshot()/take_pending()`（不 import builtin）。
通知落地（用户提示 + 模型注入 + 落盘）由前端在**回合边界**完成
（复用后台结果 drain 的既有模板——路径单一）。

并发（PLAN-000464）：快照是 **work_dir 级共享状态**（多实例/多会话共享），
写入以 `<work_dir>/.deeparche/capabilities.lock` 串行——跨进程
`core.file_lock.FileLock` + 进程内 `threading.RLock`（顺序 RLock → FileLock）；
落盘用唯一临时文件 + fsync + `core.atomic.replace_with_retry`。读路径不加锁
（原子替换保证读到完整文件），锁超时/写失败告警后跳过本次 best-effort。
"""

from __future__ import annotations

import json
import os
import stat
import tempfile
import threading
import warnings
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from deeparche.core.atomic import replace_with_retry
from deeparche.core.file_lock import FileLock, FileLockError
from deeparche.core.inject_texts import inject_text
from deeparche.product.orch.paths import capabilities_snapshot_path

_SNAPSHOT_VERSION = 1
# 摘要里每类最多列几个名字（万级批量变更 → 计数 + "等"；防注入风暴）
_NOTICE_NAME_SHOW = 5

#: 内置默认通知文案（键 `skills_updated` / `mcp_updated`——键集单源
#: `core.inject_texts.INJECT_MESSAGE_KEYS`）。
#:
#: 为什么做成模板而不是直接拼串：这两行是**唯一**告诉模型"工具面变了"的通道，
#: 措辞（尤其"该用哪个查询工具"）必须可由 `[prompts].inject_messages` 改写。
#: `{summary}` = `_summarize()` 的聚合摘要（`+N（a, b）`）——**覆盖时必须保留该占位**，
#: 否则模型只看到"已更新"却不知道变了什么。
DEFAULT_SKILLS_UPDATED = ("技能库已更新：{summary}——需要时用 "
                          "skill_search / skill_list 查看")
DEFAULT_MCP_UPDATED = "MCP 已更新：{summary}——需要时用 mcp_list / mcp_find 查看"

#: 写锁有界等待（秒）——回合边界调用，不得长时间阻塞；超时告警并跳过本次写。
_LOCK_TIMEOUT_S = 2.0

#: 锁文件名（与快照同目录：`<work_dir>/.deeparche/capabilities.lock`）。
_LOCK_FILENAME = "capabilities.lock"

#: 进程内按快照绝对路径注册的 RLock（同进程多实例/多线程先在此串行）。
#: 注册表由 `_RLOCK_REGISTRY_LOCK` 保护，只增不减（路径数 = 工作区数）。
_RLOCK_REGISTRY: dict[str, threading.RLock] = {}
_RLOCK_REGISTRY_LOCK = threading.Lock()


def _snapshot_rlock(path: Path) -> threading.RLock:
    """按快照绝对路径取进程内 RLock（同路径的所有实例共享一把）。"""
    key = str(path.resolve())
    with _RLOCK_REGISTRY_LOCK:
        lock = _RLOCK_REGISTRY.get(key)
        if lock is None:
            lock = threading.RLock()
            _RLOCK_REGISTRY[key] = lock
        return lock


@contextmanager
def _snapshot_guard(work_dir: str | Path) -> Iterator[bool]:
    """work_dir 级快照写锁：**RLock → FileLock**（顺序固定，禁止反向）。

    yield True  = 已持锁（调用方直接 `_write_snapshot_unlocked`）；
    yield False = FileLock 超时/不可用——已告警，调用方跳过本次 best-effort
    （不阻断装配/回合）。
    """
    path = capabilities_snapshot_path(work_dir)
    lock_path = path.with_name(_LOCK_FILENAME)
    with _snapshot_rlock(path):
        lock = FileLock(lock_path, timeout=_LOCK_TIMEOUT_S)
        try:
            lock.acquire()
        except (FileLockError, OSError) as exc:
            warnings.warn(f"能力快照写入跳过（锁不可用，不影响功能）: {exc}",
                          RuntimeWarning, stacklevel=2)
            yield False
            return
        try:
            yield True
        finally:
            lock.release()


def load_snapshot(work_dir: str | Path) -> dict:
    """读取能力快照（原子读——不加锁；缺失/损坏 → 空 dict——不阻断）。"""
    path = capabilities_snapshot_path(work_dir)
    try:
        if not path.exists():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_snapshot_unlocked(path: Path, data: dict) -> None:
    """**已持锁**的原子写：唯一临时文件 + flush/fsync + 有界替换重试。

    失败时必须由调用方转成 best-effort 告警（本函数只清理 tmp 并上抛）。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False, indent=1).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(dir=path.parent,
                                    prefix=f".{path.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        if path.exists():
            try:
                os.chmod(tmp, stat.S_IMODE(path.stat().st_mode))
            except OSError:
                if os.name != "nt":
                    raise
                # Windows: chmod 仅 best-effort（不承诺 ACL）。
        replace_with_retry(tmp, path)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def save_snapshot(work_dir: str | Path, data: dict) -> None:
    """写入能力快照（外部入口——加锁的 best-effort 原子写；失败告警不阻断）。"""
    path = capabilities_snapshot_path(work_dir)
    try:
        with _snapshot_guard(work_dir) as ok:
            if not ok:
                return
            _write_snapshot_unlocked(path, data)
    except Exception as exc:
        warnings.warn(f"能力快照写入失败（不影响功能）: {exc}",
                      RuntimeWarning, stacklevel=2)


def current_snapshot(skill_manager: Any = None,
                     mcp_manager: Any = None) -> dict:
    """当前能力快照（家族自述——duck-typing）。"""
    data: dict = {"version": _SNAPSHOT_VERSION}
    if skill_manager is not None and hasattr(skill_manager, "snapshot"):
        try:
            data["skills"] = skill_manager.snapshot()
        except Exception:
            data["skills"] = {}
    if mcp_manager is not None and hasattr(mcp_manager, "snapshot"):
        try:
            data["mcp"] = mcp_manager.snapshot()
        except Exception:
            data["mcp"] = {}
    return data


def startup_sync(work_dir: str | Path, skill_manager: Any = None,
                 mcp_manager: Any = None) -> None:
    """启动同步：上次快照 vs 当前 → 家族变更表（待推送）→ 写新快照。

    在装配完成后、首次回合前调用（CLI main）。跨会话对比让"上个进程里
    改了技能/MCP"这件事在本次会话被模型感知（A5 快照对比）。
    锁内完成 load → apply → current → 写，保证多实例不丢基线。
    """
    path = capabilities_snapshot_path(work_dir)
    try:
        with _snapshot_guard(work_dir) as ok:
            if not ok:
                return
            prev = load_snapshot(work_dir)
            for mgr, key in ((skill_manager, "skills"), (mcp_manager, "mcp")):
                if mgr is None or not hasattr(mgr, "apply_snapshot"):
                    continue
                try:
                    mgr.apply_snapshot(prev.get(key) or {})
                except Exception:
                    pass
            _write_snapshot_unlocked(
                path, current_snapshot(skill_manager, mcp_manager))
    except Exception as exc:
        warnings.warn(f"能力快照写入失败（不影响功能）: {exc}",
                      RuntimeWarning, stacklevel=2)


def sync_snapshot(work_dir: str | Path, skill_manager: Any = None,
                  mcp_manager: Any = None) -> None:
    """刷新快照（回合边界 drain 后调用——保证下次对比基线最新）。

    锁内 current → 写；锁超时/写失败告警后跳过（不阻断回合）。
    """
    path = capabilities_snapshot_path(work_dir)
    try:
        with _snapshot_guard(work_dir) as ok:
            if not ok:
                return
            _write_snapshot_unlocked(
                path, current_snapshot(skill_manager, mcp_manager))
    except Exception as exc:
        warnings.warn(f"能力快照写入失败（不影响功能）: {exc}",
                      RuntimeWarning, stacklevel=2)


def _summarize(entries: list[dict]) -> str:
    """变更条目聚合为一行：`+N（a, b, c）−N（d）~N（e）`（超量截断）。

    only-name 条目前 N 个（`_NOTICE_NAME_SHOW`）＋"等"——万级批量变更
    不至于撑爆注入文本（其余经 `*_changes` 查询获取）。
    """
    buckets: dict[str, list[str]] = {}
    for e in entries:
        buckets.setdefault(str(e.get("action") or "updated"), []).append(
            str(e.get("name") or ""))
    parts = []
    for action, mark in (("added", "+"), ("removed", "−"), ("updated", "~")):
        names = sorted(n for n in buckets.get(action, []) if n)
        if not names:
            continue
        shown = ", ".join(names[:_NOTICE_NAME_SHOW])
        more = " 等" if len(names) > _NOTICE_NAME_SHOW else ""
        parts.append(f"{mark}{len(names)}（{shown}{more}）")
    return " ".join(parts)


def take_notices(skill_manager: Any = None,
                 mcp_manager: Any = None,
                 inject_messages: dict | None = None) -> list[tuple[str, str]]:
    """取走待推送变更并组装通知（前端回合边界调用——取后清空）。

    Args:
        skill_manager / mcp_manager: 家族管理器（duck-typing `take_pending`）
        inject_messages: `[prompts].inject_messages` 解析结果（None = 未配置
            ⇒ 用 `DEFAULT_*` 内置默认）。**由装配侧显式传入**——本模块是产品层，
            但不自己读配置（读取入口单一）。

    Returns:
        `[(kind, text)]`——每家族一行（无变更 = 空列表）；`kind ∈ {"skills","mcp"}`。
        调用方经 `system_notice.wrap(kind, text)` 标记来源类别——**认知偏差修复**
        （2026-10-14 用户裁定）：通知经 **user 通道**进入模型上下文（必要——模型
        必须知道工具面变了），若为裸文本则模型无法区分"系统通知"与用户发言。

    文案经 `core.inject_texts.inject_text` 取（**唯一入口**），占位 `{summary}`
    由本模块填聚合摘要。覆盖方写了未知占位 ⇒ `KeyError` 上抛（配置错误**可见**，
    不静默降级成半截文案——静默失效比报错更贵）。
    """
    lines: list[tuple[str, str]] = []
    if skill_manager is not None and hasattr(skill_manager, "take_pending"):
        try:
            pend = skill_manager.take_pending()
        except Exception:
            pend = []
        if pend:
            lines.append(("skills", inject_text(
                inject_messages, "skills_updated",
                DEFAULT_SKILLS_UPDATED).format(summary=_summarize(pend))))
    if mcp_manager is not None and hasattr(mcp_manager, "take_pending"):
        try:
            pend = mcp_manager.take_pending()
        except Exception:
            pend = []
        if pend:
            lines.append(("mcp", inject_text(
                inject_messages, "mcp_updated",
                DEFAULT_MCP_UPDATED).format(summary=_summarize(pend))))
    return lines
