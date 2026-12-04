"""RuntimeOwner：展示层的唯一 ProductRuntime 创建/关闭入口。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from deeparche.product.api.display import (
    Attachment,
    SessionNotOpen,
    SessionRef,
    StaleGeneration,
)
from deeparche.product.api.runtime import ProductRuntime


@dataclass(frozen=True)
class OpenResult:
    runtime: ProductRuntime
    created: bool


class RuntimeOwner:
    """进程内 session→runtime owner（不跨进程、不持久化 lease/queue）。"""

    def __init__(self, runtime_factory: Callable[[SessionRef], ProductRuntime]
                 | None = None) -> None:
        self._runtime_factory = runtime_factory
        self._runtimes: dict[tuple[str, str], ProductRuntime] = {}
        self._generations: dict[tuple[str, str], int] = {}

    def _current_generation(self, key: tuple[str, str],
                            runtime: ProductRuntime) -> int:
        """以 runtime.generation 为准（resume/reload 会递增）；
        `_generations` 只是无 generation 属性的替身回退。"""
        live = int(getattr(runtime, "generation", 0) or 0)
        if live:
            return live
        return int(self._generations.get(key, 0) or 0)

    def open(self, session_ref: SessionRef, *,
             runtime_factory: Callable[[SessionRef], ProductRuntime]
             | None = None) -> OpenResult:
        key = (session_ref.work_dir, session_ref.session_id)
        existing = self._runtimes.get(key)
        if existing is not None:
            current = self._current_generation(key, existing)
            if session_ref.generation and session_ref.generation != current:
                raise StaleGeneration(
                    f"session generation 不匹配: {session_ref.generation} != "
                    f"{current}")
            return OpenResult(existing, False)
        factory = runtime_factory or self._runtime_factory
        if factory is None:
            raise RuntimeError("RuntimeOwner.open 缺少 runtime_factory")
        runtime = factory(session_ref)
        self._runtimes[key] = runtime
        self._generations[key] = int(getattr(runtime, "generation", 0)
                                     or session_ref.generation or 1)
        return OpenResult(runtime, True)

    def close(self, session_ref: SessionRef) -> None:
        key = (session_ref.work_dir, session_ref.session_id)
        runtime = self._runtimes.get(key)
        if runtime is None:
            return
        current = self._current_generation(key, runtime)
        if session_ref.generation and session_ref.generation != current:
            raise StaleGeneration(
                f"session generation 不匹配: {session_ref.generation} != {current}")
        self._runtimes.pop(key, None)
        detach_all = getattr(runtime, "detach_all", None)
        if callable(detach_all):
            detach_all()
        runtime.close()
        self._generations.pop(key, None)

    def get(self, session_ref: SessionRef) -> ProductRuntime:
        key = (session_ref.work_dir, session_ref.session_id)
        runtime = self._runtimes.get(key)
        if runtime is None:
            raise SessionNotOpen(
                f"session 未 open: {session_ref.session_id!r}")
        current = self._current_generation(key, runtime)
        if session_ref.generation and session_ref.generation != current:
            raise StaleGeneration(
                f"session generation 不匹配: {session_ref.generation} != {current}")
        return runtime

    def list_sessions(self, work_dir: str | None = None) -> list[dict]:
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

    def rebind(self, attachment_id: str, target_session_ref: SessionRef,
               after_seq: int = 0) -> Attachment:
        source: ProductRuntime | None = None
        attachment: Attachment | None = None
        for runtime in self._runtimes.values():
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


__all__ = ["OpenResult", "RuntimeOwner"]
