"""工具调用资源租约（M1.3b 2026-10-25）。

CallGrant = 授权（能不能开始/继续）；CallLease = **资源/生命周期**
（哪些 Popen/句柄/临时资源属于本次调用、何时收口）。两者不合并，
不持久化，重启后全部失效。

状态：active → closing → closed；close/complete 幂等。
- `close(reason)`：先 revoke grant（若仍 active），再禁止新资源，最后清理；
  取消/超时/scope close 走这里。
- `complete()`：结果已写回后调用；settle grant，再清理资源。
- cleanup 失败不静默：记录 `cleanup_failures`（类型/文本）；状态不伪装成功。
- 线程不能被强杀：close 时 worker 仍未结束 ⇒ `leaked=True`，状态
  timeout/cancelled 明确标记 unknown，迟到结果由 grant/lease 栅栏拒绝。
"""

from __future__ import annotations

import os
import shutil
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

ACTIVE = "active"
CLOSING = "closing"
CLOSED = "closed"

STATUS_COMPLETED = "completed"
STATUS_CANCELLED = "cancelled"
STATUS_TIMEOUT = "timeout"
STATUS_CLOSED = "closed"


class LeaseClosedError(RuntimeError):
    """lease 已关闭，不能再登记资源/使用。"""


@dataclass(frozen=True)
class CleanupFailure:
    kind: str
    error: str


class _LeaseCancellables:
    """CallLease 的可取消资源集（关闭后拒绝入库并立即回收迟到资源）。"""

    def __init__(self, lease: "CallLease") -> None:
        self._lease = lease
        self._items: set = set()

    def add(self, item: Any) -> None:
        with self._lease._lock:
            if self._lease.status == ACTIVE:
                self._items.add(item)
                return
        self._lease._reclaim_late(item)

    def discard(self, item: Any) -> None:
        with self._lease._lock:
            self._items.discard(item)

    def clear(self) -> None:
        with self._lease._lock:
            self._items.clear()

    def __iter__(self):
        with self._lease._lock:
            return iter(list(self._items))

    def __len__(self) -> int:
        with self._lease._lock:
            return len(self._items)

    def __bool__(self) -> bool:
        with self._lease._lock:
            return bool(self._items)

    def __contains__(self, item: Any) -> bool:
        with self._lease._lock:
            return item in self._items

    def __repr__(self) -> str:
        with self._lease._lock:
            return f"LeaseCancellables({self._items!r})"


@dataclass
class CallLease:
    """一次工具调用的资源租约（scope 所有；不可持久化）。"""

    grant: Any
    lease_id: str = field(default_factory=lambda: f"lease-{uuid.uuid4().hex[:12]}")
    timeout_s: float | None = None
    status: str = ACTIVE
    created_at: float = field(default_factory=time.time)
    last_seen: float = field(default_factory=time.time)
    deadline: float | None = None
    worker_done: bool = False
    leaked: bool = False
    cleanup_failures: list[CleanupFailure] = field(default_factory=list)
    _cleanups: list[tuple[str, Callable[[], None]]] = field(default_factory=list,
                                                            repr=False)
    cancellables: Any = field(default_factory=set, repr=False, compare=False)
    _lock: threading.RLock = field(default_factory=threading.RLock,
                                   repr=False, compare=False)

    def __post_init__(self) -> None:
        self.cancellables = _LeaseCancellables(self)
        if self.timeout_s is not None:
            self.deadline = self.created_at + max(0.0, float(self.timeout_s))

    @property
    def active(self) -> bool:
        with self._lock:
            return self.status == ACTIVE

    @property
    def closed(self) -> bool:
        with self._lock:
            return self.status not in (ACTIVE, CLOSING)

    def ping(self) -> bool:
        """心跳；未关闭则刷新 last_seen，并按 timeout_s 延后 deadline。"""
        with self._lock:
            if self.status != ACTIVE:
                return False
            now = time.time()
            self.last_seen = now
            if self.timeout_s is not None:
                self.deadline = now + max(0.0, float(self.timeout_s))
            return True

    def add_cleanup(self, kind: str, close_fn: Callable[[], None]) -> None:
        """显式登记 cleanup；kind 仅作排序/诊断（process 最先）。"""
        with self._lock:
            if self.status != ACTIVE:
                raise LeaseClosedError(f"lease 已关闭: {self.lease_id}")
            self._cleanups.append((str(kind or "other"), close_fn))

    def add_resource(self, resource: Any) -> None:
        """按资源形态登记 cleanup（Popen/路径/socket/可调用/close 对象）。"""
        import subprocess
        if isinstance(resource, subprocess.Popen):
            self.add_cleanup("process", lambda r=resource: _kill_tree(r))
        elif isinstance(resource, (str, os.PathLike)):
            p = os.fspath(resource)
            self.add_cleanup("path", lambda p=p: _remove_path(p))
        elif callable(resource) and not hasattr(resource, "close"):
            self.add_cleanup("callable", resource)
        elif hasattr(resource, "close"):
            self.add_cleanup("handle", lambda r=resource: r.close())
        else:
            raise TypeError(f"无法识别 lease 资源类型: {type(resource)!r}")

    def _reclaim_late(self, item: Any) -> None:
        """lease 关闭后迟到的资源登记：立即回收，避免成为孤儿。"""
        try:
            import subprocess
            if isinstance(item, subprocess.Popen):
                _kill_tree(item)
            elif callable(item):
                item()
        except Exception as exc:  # noqa: BLE001
            self.cleanup_failures.append(CleanupFailure("cancellable", str(exc)))

    def worker_finished(self) -> None:
        """标记执行函数已返回/抛错（之后 close 不再算 leaked）。"""
        with self._lock:
            self.worker_done = True

    def complete(self, *, settle_grant: bool = True) -> None:
        """结果已接受：清理资源，终态 completed。

        `settle_grant=False` 用于后台任务：结果还没注入，grant 必须继续
        active 作为迟到/取消栅栏；由 claim/collect 再 settle。
        """
        self._finish(STATUS_COMPLETED, revoke=False,
                     settle_grant=settle_grant)

    def close(self, reason: str = "cancelled", *,
              timed_out: bool = False) -> None:
        """取消/超时/scope close：先 revoke grant，再清理资源。"""
        self._finish(STATUS_TIMEOUT if timed_out else STATUS_CANCELLED,
                     revoke=True, reason=reason)

    def _finish(self, status: str, *, revoke: bool,
                reason: str = "", settle_grant: bool = True) -> None:
        with self._lock:
            if self.status != ACTIVE:
                return
            self.status = CLOSING
            cleanups = list(self._cleanups)
            self._cleanups.clear()
            cancellables = list(self.cancellables)
            self.cancellables.clear()
            if not self.worker_done:
                self.leaked = True
        if revoke:
            try:
                if getattr(self.grant, "active", False):
                    self.grant.revoke(reason or status)
            except Exception as exc:  # noqa: BLE001
                self.cleanup_failures.append(CleanupFailure("grant_revoke", str(exc)))
        elif settle_grant:
            try:
                if getattr(self.grant, "active", False):
                    self.grant.settle()
            except Exception as exc:  # noqa: BLE001
                self.cleanup_failures.append(CleanupFailure("grant_settle", str(exc)))
        # 进程树优先，其余 cleanup 按登记顺序。
        ordered = sorted(cleanups, key=lambda x: 0 if x[0] == "process" else 1)
        for kind, fn in ordered:
            try:
                fn()
            except Exception as exc:  # noqa: BLE001
                self.cleanup_failures.append(CleanupFailure(kind, str(exc)))
        # 现有工具注册集：Popen 进程树优先，callable 次之。
        for item in cancellables:
            try:
                import subprocess
                if isinstance(item, subprocess.Popen):
                    _kill_tree(item)
                elif callable(item):
                    item()
            except Exception as exc:  # noqa: BLE001
                self.cleanup_failures.append(CleanupFailure("cancellable", str(exc)))
        with self._lock:
            self.status = status
            self.last_seen = time.time()

    @property
    def timed_out(self) -> bool:
        with self._lock:
            return self.status == STATUS_TIMEOUT


class CallLeaseRegistry:
    """scope 拥有的 lease 容器 + bounded watchdog。"""

    def __init__(self, *, watchdog_interval: float | None = None) -> None:
        self._leases: dict[str, CallLease] = {}
        self._lock = threading.RLock()
        self._closed = False
        self._watch_stop = threading.Event()
        self._watch_thread: threading.Thread | None = None
        self._watch_interval = float(watchdog_interval or 0.0)

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    def create(self, grant: Any, *, timeout_s: float | None = None) -> CallLease:
        with self._lock:
            if self._closed:
                raise LeaseClosedError("lease registry 已关闭")
            lease = CallLease(grant=grant, timeout_s=timeout_s)
            self._leases[lease.lease_id] = lease
            return lease

    def active(self) -> list[CallLease]:
        with self._lock:
            return [x for x in self._leases.values() if x.active]

    def close_all(self, reason: str = "cancelled") -> int:
        with self._lock:
            leases = list(self._leases.values())
        n = 0
        for lease in leases:
            if lease.active:
                lease.close(reason)
                n += 1
        return n

    def close(self) -> None:
        with self._lock:
            self._closed = True
        self.stop_watchdog()
        self.close_all("scope_closed")

    def start_watchdog(self, interval: float = 0.2) -> None:
        with self._lock:
            if self._closed or self._watch_thread is not None:
                return
            self._watch_interval = max(0.05, float(interval))
            self._watch_stop.clear()
            t = threading.Thread(target=self._watch_loop, daemon=True,
                                 name="call-lease-watchdog")
            self._watch_thread = t
            t.start()

    def stop_watchdog(self) -> None:
        self._watch_stop.set()
        t = self._watch_thread
        if t is not None and t is not threading.current_thread():
            t.join(timeout=1.0)
        with self._lock:
            if self._watch_thread is t:
                self._watch_thread = None

    def _watch_loop(self) -> None:
        while not self._watch_stop.wait(self._watch_interval):
            now = time.time()
            with self._lock:
                leases = list(self._leases.values())
            for lease in leases:
                with lease._lock:
                    expired = (lease.status == ACTIVE
                               and not lease.worker_done
                               and lease.deadline is not None
                               and now >= lease.deadline)
                if expired:
                    # 不硬杀线程：close 清理资源，worker 仍在 ⇒ leaked/unknown。
                    lease.close("timeout", timed_out=True)


def _kill_tree(proc: Any) -> None:
    try:
        from deeparche.core.sandbox import _kill_process_tree
        _kill_process_tree(proc)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _remove_path(path: str) -> None:
    if os.path.isdir(path):
        shutil.rmtree(path, ignore_errors=True)
    else:
        try:
            os.remove(path)
        except FileNotFoundError:
            pass


__all__ = [
    "ACTIVE", "CLOSING", "CLOSED", "STATUS_COMPLETED", "STATUS_CANCELLED",
    "STATUS_TIMEOUT", "STATUS_CLOSED", "LeaseClosedError", "CleanupFailure",
    "CallLease", "CallLeaseRegistry",
]
