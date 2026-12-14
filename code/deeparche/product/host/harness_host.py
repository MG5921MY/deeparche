"""HarnessHost：进程级 Session 生命周期协调器（T3 / PLAN-000406 §15.5）。

职责边界：

- 进程内可管理多个 SessionRuntime；一个 SessionRef 同一时刻最多一个 runtime；
- 同 SessionRef 并发 open 合并到同一 in-flight，只创建一次 runtime；
- 一个 session 一个 writer lease（第二 owner ⇒ WriterHeld）；
- 不同 session 可并发；close 幂等；generation 保护旧 SessionRef；
- open/get/close/list_sessions/acquire_writer/release_writer 由
  `RuntimeOwner` 单源实现——本类不维护第二套 runtime registry。

**不属于 Host**（仍由既有领域/生命周期实现单源，后续任务承接）：

    workspace.use / session.create / public HarnessService / CLI / Channel；
    turn / queue / approval / event 业务；
    open/resume 的 Context/reload 实现（复用现有 ProductRuntime/reload）。

`runtime_factory` 是唯一构造缝：测试/渠道注入 fake 或真实 ProductRuntime
构造器；Host 只负责生命周期协调，不解释 provider/model/work_dir 语义。
"""

from __future__ import annotations

from dataclasses import replace

from deeparche.product.api.display import SessionNotOpen, SessionRef
from deeparche.product.api.owner import (
    OpenResult,
    RuntimeOwner,
    WriterHeld,
    WriterLease,
    WriterLeaseError,
    WriterLeaseMismatch,
)

__all__ = [
    "HarnessHost",
    "OpenResult",
    "WriterHeld",
    "WriterLease",
    "WriterLeaseError",
    "WriterLeaseMismatch",
]


class HarnessHost(RuntimeOwner):
    """进程级生命周期门面；registry/lease/generation 复用 RuntimeOwner。

    2026-12-07 T4 补齐两个**接续**操作（不新建 registry、不复制 runtime）：

    - `adopt`：把已装配的内存 pending runtime 登记进 Host
      （`session.create` 的内部 ID 由装配生成，客户端不可指定）；
    - `rekey`：workspace.use（重装配 + 新会话）与 session.fork（新分支 id）
      在运行中改变同一个 ProductRuntime 的 `session_ref`；把 registry key /
      writer lease 迁到新 ref，生命周期仍由本 Host 单源承接。

    两个方法只改变**登记位置**，不改变 open/get/close/lease 既有语义；
    runtime 构造/关闭仍归既有 `ProductRuntime` 生命周期。
    """

    def adopt(self, runtime: object, *,
              session_ref: SessionRef | None = None) -> OpenResult:
        """登记已构造的 runtime（pending create 的唯一接续点）。

        `session_ref` 缺省取 `runtime.session_ref`；空 session_id 可见拒绝
        （内部 ID 必须由装配生成）。目标 key 已存在 ⇒ 可见拒绝，不覆盖。
        """
        ref = (session_ref if session_ref is not None
               else getattr(runtime, "session_ref", None))
        if ref is None or not str(getattr(ref, "session_id", "") or ""):
            raise ValueError("adopt 需要非空的 session_ref.session_id")
        key = self._key(ref)
        with self._lock:
            if key in self._runtimes or key in self._inflight:
                raise ValueError(
                    f"session 已在 Host 注册: {ref.session_id!r}")
            self._runtimes[key] = runtime
            self._generations[key] = int(
                getattr(runtime, "generation", 0) or ref.generation or 1)
        return OpenResult(runtime, True)

    def rekey(self, old_ref: SessionRef,
              new_ref: SessionRef | None = None) -> OpenResult:
        """把 runtime 的 registry key/writer lease 迁到新 ref（不重建 runtime）。

        `new_ref` 缺省取 `runtime.session_ref`；必须与 runtime 的当前
        work_dir/session_id 一致（只允许**同一个** runtime 换坐标）。
        旧 key 不存在 ⇒ SessionNotOpen；新 key 已占用 ⇒ 可见拒绝。
        writer lease 的 owner/lease_id 不变，只更新 session_ref。
        """
        old_key = self._key(old_ref)
        with self._lock:
            runtime = self._runtimes.get(old_key)
            if runtime is None:
                raise SessionNotOpen(
                    f"session 未 open: {old_ref.session_id!r}")
            target = (new_ref if new_ref is not None
                      else getattr(runtime, "session_ref", None))
            if target is None or not str(
                    getattr(target, "session_id", "") or ""):
                raise ValueError("rekey 需要非空的新 session_id")
            new_key = self._key(target)
            if new_key == old_key:
                return OpenResult(runtime, False)
            if new_key in self._runtimes or new_key in self._inflight:
                raise ValueError(
                    f"目标 session 已在 Host 注册: {target.session_id!r}")
            actual = getattr(runtime, "session_ref", None)
            if actual is None or self._key(actual) != new_key:
                raise ValueError(
                    "rekey 目标必须与 runtime.session_ref 一致")
            generation = self._current_generation(old_key, runtime)
            self._runtimes.pop(old_key)
            self._generations.pop(old_key, None)
            self._runtimes[new_key] = runtime
            self._generations[new_key] = generation
            lease = self._writers.pop(old_key, None)
            if lease is not None:
                self._writers[new_key] = replace(
                    lease,
                    session_ref=SessionRef(
                        new_key[0], new_key[1], generation))
        return OpenResult(runtime, False)
