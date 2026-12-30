"""会话级 EventJournal 生命周期（orch 单一 helper）。

为什么需要本模块
----------------
生产 Context 在装配返回后即可被命令使用；`save_session` 的前置条件是
Context 已挂载**可写** EventJournal。此前启动装配只创建 Context，首轮
`run_turn` 才 attach journal，形成“命令可用但事件真源尚未建立”的半构造
状态。

本模块把“为生产会话建立事件真源”收敛到一个入口；装配、首轮、resume、
/new 只做幂等确认，不在命令层补 journal，也不把“无 journal 成功”恢复为
兼容兜底。
"""

from __future__ import annotations

from typing import Any

import warnings


def ensure_session_journal(context: Any, session_mgr: Any,
                           session_id: str, *, sync: bool = True,
                           lease: Any = None, owner_id: Any = None) -> Any:
    """确保 ``context`` 挂载与 ``session_id`` 匹配的可写 EventJournal。

    语义：

    - 无 Context / 无 session_id / 存储无 ``sessions_dir`` ⇒ 返回 ``None``，
      不伪造 journal（纯内存 Context 仍保持非 durable，save 继续 fail-visible）。
    - 同 session + 已有可写 journal ⇒ 幂等返回，不重复创建/同步。
    - 不同 session/journal ⇒ 先 detach 旧 journal，再 attach 新 journal；
      新 journal 只在成功 attach 后关闭旧 journal。旧 journal 存在时
      ``sync`` 强制为 False：旧会话事件不得复制进新会话。
    - 创建/attach 失败 ⇒ 关闭新建 journal；若旧 journal 仍在，恢复旧 journal，
      不把 Context 留在半构造状态。
    - lease=None 且需创建/挂接可写 journal ⇒ 必须提供显式非空 ``owner_id``
      （调用 ``acquire_writer(sid, owner_id)``）；失败清理按同 owner 释放。
    """
    if context is None:
        return None
    sid = str(session_id or "")
    sessions_dir = getattr(session_mgr, "sessions_dir", None)
    if not sid or sessions_dir is None:
        return None
    open_journal = getattr(session_mgr, "open_journal", None)
    if not callable(open_journal):
        raise RuntimeError(
            "会话存储缺少 open_journal（SessionStore 契约）——"
            "拒绝在无事件端口的存储上建立事件真源")

    current = getattr(context, "event_journal", None)
    if (current is not None
            and str(getattr(current, "session_id", "") or "") == sid
            and not bool(getattr(current, "read_only", False))):
        return current

    acquire = getattr(session_mgr, "acquire_writer", None)
    owner = ""
    if lease is None:
        from deeparche.orch.session_lock import require_writer_owner
        owner = require_writer_owner(owner_id)
        if not callable(acquire):
            raise RuntimeError(
                "会话存储缺少 acquire_writer（SessionStore 契约）——"
                "lease=None 分支必须用显式 owner 获取写租约")

    old = current
    if old is not None:
        context.detach_event_journal()

    journal = None
    acquired_here = False
    try:
        if lease is None:
            lease = acquire(sid, owner)
            acquired_here = True
        journal = open_journal(sid, lease=lease)
        # 旧 journal 存在 = 这是会话切换；事件属于旧 session，不能 sync 进新
        # journal。新装配/裸 Context 才允许把内存中已有事件同步到新 journal。
        context.attach_event_journal(journal, sync=bool(sync and old is None))
    except Exception:
        if journal is not None:
            try:
                journal.close()
            except Exception as close_exc:  # noqa: BLE001 —— 清理路径不掩盖主异常
                warnings.warn(
                    f"[session-journal] 清理新建 journal 失败：{close_exc}",
                    RuntimeWarning, stacklevel=2)
        if acquired_here:
            release = getattr(session_mgr, "release_writer", None)
            if callable(release):
                try:
                    release(sid, owner)
                except Exception as rel_exc:  # noqa: BLE001
                    warnings.warn(
                        f"[session-journal] 清理释放写租约失败（{sid}）：{rel_exc}",
                        RuntimeWarning, stacklevel=2)
        if old is not None and getattr(context, "event_journal", None) is None:
            try:
                context.attach_event_journal(old, sync=False)
            except Exception as restore_exc:  # noqa: BLE001 —— 保留主异常
                warnings.warn(
                    f"[session-journal] 恢复旧 journal 失败：{restore_exc}",
                    RuntimeWarning, stacklevel=2)
        raise

    if old is not None:
        try:
            old.close()
        except Exception as close_exc:  # noqa: BLE001 —— 新 journal 已生效
            warnings.warn(
                f"[session-journal] 关闭旧 journal 失败：{close_exc}",
                RuntimeWarning, stacklevel=2)
    return journal


__all__ = ["ensure_session_journal"]
