"""RuntimeOwner：展示层的唯一 ProductRuntime 创建/关闭入口。"""

from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass, field
from typing import Callable

from deeparche.product.api.display import (
    Attachment,
    SessionNotOpen,
    SessionRef,
    StaleGeneration,
)
from deeparche.product.api.runtime import ProductRuntime


class WriterLeaseError(RuntimeError):
    """session writer lease 生命周期错误基类。"""


class WriterHeld(WriterLeaseError):
    """session 已被其他 owner 持有 writer lease。"""


class WriterLeaseMismatch(WriterLeaseError):
    """release_writer 的 owner_id 与当前 lease 不匹配。"""


@dataclass(frozen=True)
class OpenResult:
    runtime: ProductRuntime
    created: bool


@dataclass(frozen=True)
class WriterLease:
    """进程内 session writer 租约（不跨进程、不持久化）。"""

    session_ref: SessionRef
    owner_id: str
    lease_id: str


@dataclass
class _OpenFlight:
    """同 key 并发 open 的合并点：等待者共享一次 factory 结果。"""

    event: threading.Event = field(default_factory=threading.Event)
    runtime: ProductRuntime | None = None
    error: BaseException | None = None


class RuntimeOwner:
    """进程内 session→runtime owner（不跨进程、不持久化 lease/queue）。

    线程安全：registry / generation / writer lease / in-flight 全部由同一把
    锁保护；runtime 构造与关闭在锁外执行（可能阻塞，且不得阻塞其他
    session）。同 key 并发 open 只调用一次 runtime_factory，其他调用者等待
    同一 in-flight 结果；不同 key 可并发构造。
    """

    def __init__(self, runtime_factory: Callable[[SessionRef], ProductRuntime]
                 | None = None) -> None:
        self._runtime_factory = runtime_factory
        self._runtimes: dict[tuple[str, str], ProductRuntime] = {}
        self._generations: dict[tuple[str, str], int] = {}
        self._writers: dict[tuple[str, str], WriterLease] = {}
        self._inflight: dict[tuple[str, str], _OpenFlight] = {}
        self._lock = threading.RLock()

    @staticmethod
    def _key(session_ref: SessionRef) -> tuple[str, str]:
        return (session_ref.work_dir, session_ref.session_id)

    def _current_generation(self, key: tuple[str, str],
                            runtime: ProductRuntime) -> int:
        """以 runtime.generation 为准（resume/reload 会递增）；
        `_generations` 只是无 generation 属性的替身回退。"""
        live = int(getattr(runtime, "generation", 0) or 0)
        if live:
            return live
        return int(self._generations.get(key, 0) or 0)

    def _validate_generation(self, key: tuple[str, str],
                             session_ref: SessionRef,
                             runtime: ProductRuntime) -> int:
        current = self._current_generation(key, runtime)
        if session_ref.generation and session_ref.generation != current:
            raise StaleGeneration(
                f"session generation 不匹配: {session_ref.generation} != "
                f"{current}")
        return current

    def open(self, session_ref: SessionRef, *,
             runtime_factory: Callable[[SessionRef], ProductRuntime]
             | None = None) -> OpenResult:
        """打开/复用 session runtime；同 key 并发只创建一次。

        已有 runtime：校验 generation 后复用（created=False）；
        同 key 正在 open：等待同一 in-flight，不重复调用 factory；
        不同 key：各自独立创建（factory 在锁外执行，可并发）。
        """
        key = self._key(session_ref)
        with self._lock:
            existing = self._runtimes.get(key)
            if existing is not None:
                self._validate_generation(key, session_ref, existing)
                return OpenResult(existing, False)
            flight = self._inflight.get(key)
            if flight is not None:
                creator = False
            else:
                flight = _OpenFlight()
                self._inflight[key] = flight
                creator = True
                factory = runtime_factory or self._runtime_factory
                if factory is None:
                    self._inflight.pop(key, None)
                    raise RuntimeError("RuntimeOwner.open 缺少 runtime_factory")
        if not creator:
            flight.event.wait()
            if flight.error is not None:
                raise flight.error
            runtime = flight.runtime
            if runtime is None:
                raise RuntimeError("RuntimeOwner.open in-flight 结果缺失")
            with self._lock:
                self._validate_generation(key, session_ref, runtime)
            return OpenResult(runtime, False)
        try:
            runtime = factory(session_ref)
            if runtime is None:
                raise RuntimeError("RuntimeOwner.open runtime_factory 返回 None")
        except BaseException as exc:
            with self._lock:
                flight.error = exc
                self._inflight.pop(key, None)
                flight.event.set()
            raise
        with self._lock:
            flight.runtime = runtime
            self._runtimes[key] = runtime
            self._generations[key] = int(
                getattr(runtime, "generation", 0)
                or session_ref.generation or 1)
            self._inflight.pop(key, None)
            flight.event.set()
        return OpenResult(runtime, True)

    def close(self, session_ref: SessionRef) -> None:
        """关闭并移除 runtime（幂等）；释放 writer、detach_all、runtime.close。

        若同 key open 仍在进行，等待其完成后关闭结果（不留下孤儿 runtime）。
        """
        key = self._key(session_ref)
        while True:
            with self._lock:
                runtime = self._runtimes.get(key)
                if runtime is None:
                    flight = self._inflight.get(key)
                    if flight is None:
                        return
                else:
                    self._validate_generation(key, session_ref, runtime)
                    self._runtimes.pop(key, None)
                    self._generations.pop(key, None)
                    self._writers.pop(key, None)
                    flight = None
            if runtime is None:
                flight.event.wait()
                if flight.error is not None:
                    return
                continue
            detach_all = getattr(runtime, "detach_all", None)
            try:
                if callable(detach_all):
                    detach_all()
            finally:
                runtime.close()
            return

    def get(self, session_ref: SessionRef) -> ProductRuntime:
        key = self._key(session_ref)
        with self._lock:
            runtime = self._runtimes.get(key)
            if runtime is None:
                raise SessionNotOpen(
                    f"session 未 open: {session_ref.session_id!r}")
            self._validate_generation(key, session_ref, runtime)
            return runtime

    def attach_observer(self, session_ref: SessionRef, *,
                        after_seq: int = 0) -> Attachment | None:
        """为**已打开**的 runtime 创建 observer attachment。

        未打开返回 None（不创建 runtime、不 acquire writer lease、不加载
        工具/模型）；已打开时复用现有 `runtime.attach(role="observer")`
        （单 controller / 多 observer；observer 无 writer lease）。
        """
        key = self._key(session_ref)
        with self._lock:
            runtime = self._runtimes.get(key)
            if runtime is None:
                return None
            self._validate_generation(key, session_ref, runtime)
            return runtime.attach(role="observer", after_seq=after_seq)

    def list_sessions(self, work_dir: str | None = None) -> list[dict]:
        with self._lock:
            out: list[dict] = []
            for (wd, sid), runtime in self._runtimes.items():
                if work_dir is not None and wd != work_dir:
                    continue
                out.append({
                    "work_dir": wd,
                    "session_id": sid,
                    "generation": self._current_generation((wd, sid), runtime),
                })
        return sorted(out, key=lambda x: (x["work_dir"], x["session_id"]))

    def acquire_writer(self, session_ref: SessionRef,
                       owner_id: str) -> WriterLease:
        """获取 session 的进程内 writer lease；同 owner 幂等复用。"""
        owner = str(owner_id or "").strip()
        if not owner:
            raise ValueError("owner_id 不能为空")
        key = self._key(session_ref)
        with self._lock:
            runtime = self._runtimes.get(key)
            if runtime is None:
                raise SessionNotOpen(
                    f"session 未 open: {session_ref.session_id!r}")
            self._validate_generation(key, session_ref, runtime)
            current = self._writers.get(key)
            if current is not None:
                if current.owner_id != owner:
                    raise WriterHeld(
                        f"session {session_ref.session_id!r} writer 已被 "
                        f"{current.owner_id!r} 持有")
                return current
            lease = WriterLease(
                session_ref=session_ref,
                owner_id=owner,
                lease_id=f"lease-{uuid.uuid4().hex}",
            )
            self._writers[key] = lease
            return lease

    def release_writer(self, session_ref: SessionRef, owner_id: str) -> bool:
        """释放 writer lease；owner 不匹配 ⇒ WriterLeaseMismatch。"""
        owner = str(owner_id or "").strip()
        if not owner:
            raise ValueError("owner_id 不能为空")
        key = self._key(session_ref)
        with self._lock:
            runtime = self._runtimes.get(key)
            if runtime is None:
                self._writers.pop(key, None)
                return False
            self._validate_generation(key, session_ref, runtime)
            current = self._writers.get(key)
            if current is None:
                return False
            if current.owner_id != owner:
                raise WriterLeaseMismatch(
                    f"session {session_ref.session_id!r} writer 属于 "
                    f"{current.owner_id!r}，不是 {owner!r}")
            self._writers.pop(key, None)
            return True

    def rebind(self, attachment_id: str, target_session_ref: SessionRef,
               after_seq: int = 0) -> Attachment:
        with self._lock:
            runtimes = list(self._runtimes.values())
        source: ProductRuntime | None = None
        attachment: Attachment | None = None
        for runtime in runtimes:
            found = getattr(runtime, "get_attachment", lambda _id: None)(
                attachment_id)
            if found is not None:
                source, attachment = runtime, found
                break
        if source is None or attachment is None:
            raise SessionNotOpen(f"attachment 不存在: {attachment_id!r}")
        target = self.get(target_session_ref)
        if source is target:
            source.detach(attachment_id)
            return source.attach(role=attachment.role, after_seq=after_seq)
        new_attachment = target.attach(
            role=attachment.role, after_seq=after_seq)
        source.detach(attachment_id)
        return new_attachment


__all__ = [
    "OpenResult",
    "RuntimeOwner",
    "WriterHeld",
    "WriterLease",
    "WriterLeaseError",
    "WriterLeaseMismatch",
]
