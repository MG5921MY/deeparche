"""子代理审批：树级 ApprovalBroker + manager 侧单视图适配。

S3（2026-11-30）：树级审批单源。

- `ApprovalBroker` 是整棵子代理树的**唯一 pending/decision 源**：每个
  `request_id` 在 broker 中恰有一条 pending；父/中间层只 forward（登记 +
  等待），不自动批准；root 视图可读全树，普通 manager 只读自己的子树；
  兄弟 pending 不可见。
- `ScopedApprovalPending` 仍是 origin 会话的**唯一 terminal 写者**
  （EventLog/audit/outbox）；broker 决定后经 origin port 的
  `resolve_request()` 写唯一终态，随后被唤醒的驱动线程再调
  `loop.resolve_confirm()` 时命中 port 幂等缓存，不产生第二终态。
- 旧 manager 私有 `_pending_approvals` 决策路径已删除；本模块
  `SubAgentApprovalService` 只做 broker 的 manager 视图/生命周期适配。

平台层零产品依赖：port 以 duck-typing 使用（`resolve_request` /
`get_pending`），本模块不 import product。
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any


@dataclass
class TreeApproval:
    """一条树级待决审批（broker 唯一持有；跨 manager 共享）。"""

    key: str
    request_id: str
    manager: Any
    event: Any
    subagent_id: str
    type_name: str
    source: str
    done: threading.Event = field(default_factory=threading.Event)
    decision: str | None = None
    origin_session_id: str = ""
    parent_session_id: str = ""
    root_session_id: str = ""
    lineage: tuple[str, ...] = ()
    port: Any = None
    created_at: float = field(default_factory=time.time)


def _deps_of(manager: Any) -> Any:
    return getattr(manager, "_deps", None)


def _manager_session_id(manager: Any) -> str:
    fn = getattr(manager, "_parent_session_id", None)
    if callable(fn):
        try:
            sid = fn()
        except Exception:                                  # noqa: BLE001
            sid = ""
        if sid:
            return str(sid)
    deps = _deps_of(manager)
    return str(getattr(deps, "session_id", "")
               or getattr(deps, "parent_session_id", "") or "")


def _manager_root_id(manager: Any) -> str:
    fn = getattr(manager, "_root_session_id", None)
    if callable(fn):
        try:
            root = fn()
        except Exception:                                  # noqa: BLE001
            root = ""
        if root:
            return str(root)
    deps = _deps_of(manager)
    return str(getattr(deps, "root_session_id", "")
               or getattr(deps, "session_id", "")
               or getattr(deps, "parent_session_id", "") or "")


def _manager_lineage(manager: Any) -> tuple[str, ...]:
    """本 manager 作为父的祖先链（root..本 manager）——origin 的 lineage。"""
    deps = _deps_of(manager)
    lineage = tuple(getattr(deps, "lineage", ()) or ())
    sid = _manager_session_id(manager)
    if sid and (not lineage or lineage[-1] != sid):
        lineage = (*lineage, sid)
    return lineage


def _port_of(loop: Any) -> Any:
    if loop is None:
        return None
    getter = getattr(loop, "_approval_port", None)
    if callable(getter):
        try:
            port = getter()
        except Exception:                                  # noqa: BLE001
            port = None
        if port is not None:
            return port
    return getattr(getattr(loop, "context", None), "approval_port", None)


class ApprovalBroker:
    """整棵子代理树的审批单源（root-owned；按 request_id 唯一 pending）。

    线程安全：所有 pending 读写走同一把锁；terminal 写与 `done` 唤醒
    在锁外执行（port 的 EventLog/audit IO 不得阻塞其他审批登记）。
    """

    def __init__(self, root_session_id: str = "") -> None:
        self._root_session_id = str(root_session_id or "")
        self._lock = threading.RLock()
        self._pending: dict[str, TreeApproval] = {}

    @property
    def root_session_id(self) -> str:
        return self._root_session_id

    def bind_root(self, root_session_id: str) -> None:
        if not self._root_session_id and root_session_id:
            self._root_session_id = str(root_session_id)

    def register(self, *, manager: Any, event: Any, subagent_id: str,
                 type_name: str = "", source: str = "",
                 port: Any = None, request_id: str = "") -> TreeApproval:
        """登记一条 pending（同 request_id 幂等——禁止双弹窗）。"""
        rid = str(request_id or getattr(event, "request_id", "") or "")
        key = rid or f"approval-{id(event):x}"
        with self._lock:
            existing = self._pending.get(key)
            if existing is not None:
                return existing
            entry = TreeApproval(
                key=key,
                request_id=rid,
                manager=manager,
                event=event,
                subagent_id=str(subagent_id or ""),
                type_name=str(type_name or ""),
                source=str(source or ""),
                origin_session_id=str(subagent_id or ""),
                parent_session_id=_manager_session_id(manager),
                root_session_id=(_manager_root_id(manager)
                                 or self._root_session_id),
                lineage=_manager_lineage(manager),
                port=port,
            )
            self._pending[key] = entry
            return entry

    def resolve(self, key: str, decision: str, *,
                decider: str = "user") -> bool:
        """唯一 decision：同一个 key 只有首个 resolve 生效。

        返回 True = 本次写入决策；False = 已被更早的 decision 收口。
        """
        with self._lock:
            entry = self._pending.pop(str(key or ""), None)
            if entry is None:
                return False
            entry.decision = str(decision or "deny")
        self._write_terminal(entry, entry.decision, decider)
        entry.done.set()
        return True

    def _write_terminal(self, entry: TreeApproval, decision: str,
                        decider: str) -> None:
        """经 origin port 写唯一终态（port 幂等；无 port 时由驱动线程写）。"""
        port = entry.port
        rid = entry.request_id
        if port is None or not rid:
            return
        resolve_request = getattr(port, "resolve_request", None)
        get_pending = getattr(port, "get_pending", None)
        if not callable(resolve_request):
            return
        if callable(get_pending):
            try:
                if get_pending(rid) is None:
                    return
            except Exception:                              # noqa: BLE001
                return
        try:
            resolve_request(rid, decision, decider=decider)
        except Exception:                                  # noqa: BLE001
            # 已终态/port 不可用：驱动线程的 resolve_confirm 会以可见错误
            # 收口；broker 不得因终端写失败制造第二终态。
            pass

    def wait(self, entry: TreeApproval,
             timeout_s: float | None = None) -> str:
        try:
            entry.done.wait(None if timeout_s is None else float(timeout_s))
        except Exception:                                  # noqa: BLE001
            pass
        return entry.decision or "deny"

    def pending_entries(self, manager: Any) -> list[TreeApproval]:
        """manager 视角的 pending：root 全树；其余仅自己的子树。"""
        holder = _manager_session_id(manager)
        holder_root = _manager_root_id(manager) or self._root_session_id
        with self._lock:
            entries = list(self._pending.values())
        return [e for e in entries if self._visible(e, holder, holder_root)]

    def _visible(self, entry: TreeApproval, holder: str,
                 holder_root: str) -> bool:
        if not holder:
            # 旧/无身份 manager（直接 orch 调用）：保持历史"可见"语义。
            return True
        if holder == entry.root_session_id:
            return True
        if holder_root and entry.root_session_id == holder_root \
                and holder == holder_root:
            return True
        return (holder == entry.origin_session_id
                or holder == entry.parent_session_id
                or holder in entry.lineage)

    def cancel_scope(self, session_id: str, *,
                     reason: str = "cancelled",
                     decider: str = "scope_close") -> int:
        """收口某会话子树内全部 pending（session_id 空 = 全部）。"""
        sid = str(session_id or "")
        with self._lock:
            keys = [k for k, e in self._pending.items()
                    if not sid or self._in_scope(e, sid)]
        count = 0
        for key in keys:
            if self.resolve(key, reason, decider=decider):
                count += 1
        return count

    @staticmethod
    def _in_scope(entry: TreeApproval, sid: str) -> bool:
        return (sid == entry.origin_session_id
                or sid == entry.parent_session_id
                or sid == entry.root_session_id
                or sid in entry.lineage)

    def close(self) -> int:
        return self.cancel_scope("", reason="cancelled",
                                 decider="broker_close")

    def pending_ids(self) -> list[str]:
        with self._lock:
            return list(self._pending)


class SubAgentApprovalService:
    """manager 侧审批适配：broker 单视图 + 生命周期收口。"""

    def __init__(self, manager):
        self._manager = manager

    def __getattr__(self, name):
        if name == "_manager":
            raise AttributeError(name)
        manager = object.__getattribute__(self, "_manager")
        try:
            return object.__getattribute__(manager, name)
        except AttributeError:
            return manager.__getattr__(name)

    def __setattr__(self, name, value):
        if name == "_manager":
            object.__setattr__(self, name, value)
        else:
            setattr(object.__getattribute__(self, "_manager"), name, value)

    def _broker(self) -> ApprovalBroker:
        broker = getattr(self._manager, "_approval_broker", None)
        if broker is None:
            broker = ApprovalBroker(
                root_session_id=_manager_root_id(self._manager))
            self._manager._approval_broker = broker
        return broker

    def _wait_approval(self, ev: Any, subagent_id: str,
                       type_name: str = "", loop: Any = None) -> str:
        """登记树级 pending 并阻塞等待 root 侧决策（父只 forward）。

        返回值保留 approve/remember/deny/timeout/cancelled 原始语义；
        超时由 broker 以 `timeout` 收口（origin port 写唯一终态）。
        """
        # 来源标注（用户需求：agent 序号/标识 + 类型名）；与产品侧解析同值。
        # 新随机 id 无顺序段：取 id 尾部标识（`sub-<12hex>` → 12hex）。
        seq = subagent_id.split("-")[-1] if "-" in subagent_id else subagent_id
        label = (f"第 {seq} 个 agent: {type_name}" if type_name
                 else f"第 {seq} 个 agent")
        source = f"subagent:{subagent_id}（{label}）"
        if loop is None:
            with self._active_lock:
                info = self._active.get(subagent_id) or {}
            loop = info.get("loop")
        entry = self._broker().register(
            manager=self._manager, event=ev, subagent_id=subagent_id,
            type_name=type_name, source=source, port=_port_of(loop),
            request_id=str(getattr(ev, "request_id", "") or ""))
        _timeout = getattr(self._policy, "approval_timeout_s", None)
        try:
            entry.done.wait(None if _timeout is None else float(_timeout))
        except Exception:                                  # noqa: BLE001
            pass
        if entry.done.is_set():
            return entry.decision or "deny"
        # 超时：经 broker 唯一 decision 收口；若同时被取消先到则返回取消。
        if self._broker().resolve(entry.key, "timeout",
                                  decider="system_timeout"):
            return "timeout"
        return entry.decision or "deny"

    def pending_approvals(self) -> list[tuple[str, Any, str]]:
        """manager 视角待决列表（root 全树；普通 manager 自己的子树）。"""
        return [(e.key, e.event, e.source)
                for e in self._broker().pending_entries(self._manager)]

    def collect_pending_approvals(self) -> list[tuple]:
        """递归收集视图（S3 单源：broker 已含子树；返回所属 manager 元组）。"""
        return [(e.manager, e.key, e.event, e.source)
                for e in self._broker().pending_entries(self._manager)]

    def resolve_approval(self, approval_id: str, decision: str) -> bool:
        """root/父侧解决审批（同 key 幂等——首答生效，无第二终态）。"""
        return self._broker().resolve(approval_id, decision)

    def _audit_approval_timeout(self, ev: Any) -> None:
        """子代理审批超时**上报**（无 origin port 的纯平台/替身路径兜底）。

        有 port 时由 port 的唯一 terminal 写者经 `audited_decision` 落审；
        本方法只覆盖"无 port"的纯平台/替身路径（平台零路径约定）。
        """
        hook = getattr(self._deps, "approval_audit", None)
        if hook is None:
            return
        try:
            hook(ev, "timeout")
        except Exception:                                  # noqa: BLE001
            pass

    def cancel_all_pending(self) -> int:
        """收口本 manager 子树内全部 pending（取消/停机/父 close）。"""
        return self._broker().cancel_scope(
            _manager_session_id(self._manager),
            reason="cancelled", decider="subagent_cancel")


__all__ = ["ApprovalBroker", "TreeApproval", "SubAgentApprovalService"]
