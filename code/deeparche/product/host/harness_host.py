"""HarnessHost：进程级 Session 生命周期协调器（T3 / PLAN-000406 §15.5）。

职责边界：

- 进程内可管理多个 SessionRuntime；一个 SessionRef 同一时刻最多一个 runtime；
- 同 SessionRef 并发 open 合并到同一 in-flight，只创建一次 runtime；
- 一个 session 一个 writer lease（第二 owner ⇒ WriterHeld）；
- 不同 session 可并发；close 幂等；generation 保护旧 SessionRef；
- open/get/close/list_sessions/acquire_writer/release_writer 由
  `RuntimeOwner` 单源实现——本类不维护第二套 runtime registry。

P1 R2（PLAN-000523）：本类同时是**进程级共享只读入口**（`deeparche.product.harness`
公开导出）。同进程多个 `HarnessService(..., host=shared_host)` 显式共享同一
Host 时，可见彼此已打开的 runtime observer 与已注册的 live feed；未共享 Host
各自隔离并回退 durable。Host 内含 live feed 注册表（R1 feed 扩展）：

- 键 = `(canonical_work_dir, session_id)`；精确查找，不枚举、不跨 root 猜测、
  不提供公开列表；
- 只定位（locator），不授权：权限沿用 PyAPI 进程内可信模型（合法 canonical
  SessionRef 即访问凭据；无新增用户 ACL/认证；多租户需拆 Host/service/进程）；
- generation/owner 为只读元信息；旧 generation 查找 active feed ⇒
  StaleGeneration；关闭/结束/异常注销，无幽灵 feed；
- registry 钩子为内部方法（`_register_live_feed` / `_unregister_live_feed` /
  `_lookup_live_feed`），不暴露为渠道公共 API，不泄露内部对象。

**不属于 Host**（仍由既有领域/生命周期实现单源，后续任务承接）：

    workspace.use / session.create / public HarnessService / CLI / Channel；
    turn / queue / approval / event 业务；
    open/resume 的 Context/reload 实现（复用现有 ProductRuntime/reload）。

`runtime_factory` 是唯一构造缝：测试/渠道注入 fake 或真实 ProductRuntime
构造器；Host 只负责生命周期协调，不解释 provider/model/work_dir 语义。
"""

from __future__ import annotations

import os
import threading
from dataclasses import dataclass, replace
from typing import Any

from deeparche.orch.service.live_feed import LiveSessionFeed
from deeparche.product.api.display import (
    SessionNotOpen,
    SessionRef,
    StaleGeneration,
)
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


@dataclass(frozen=True)
class _LiveFeedEntry:
    """Host live feed 注册项（只读元信息；registry 只定位不授权）。"""

    work_dir: str
    session_id: str
    generation: int
    owner: str
    feed: LiveSessionFeed
    runtime: Any = None


def _canonical_live_root(path: Any) -> str:
    text = str(path or "").strip()
    if not text:
        raise ValueError("work_dir 不能为空")
    try:
        return os.path.realpath(text)
    except (OSError, ValueError):
        return text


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

    def __init__(self, runtime_factory: Any | None = None) -> None:
        super().__init__(runtime_factory=runtime_factory)
        self._feed_lock = threading.RLock()
        self._live_feeds: dict[tuple[str, str], _LiveFeedEntry] = {}
        self._live_feed_identity: dict[
            int, tuple[tuple[str, str], LiveSessionFeed]] = {}

    # ---- 生命周期（复用 RuntimeOwner，绑定/清理 live feed） ------------

    def open(self, session_ref: SessionRef, *,
             runtime_factory: Any | None = None) -> OpenResult:
        result = super().open(session_ref, runtime_factory=runtime_factory)
        self._bind_runtime(result.runtime)
        return result

    def close(self, session_ref: SessionRef) -> None:
        key = self._key(session_ref)
        with self._lock:
            runtime = self._runtimes.get(key)
        try:
            super().close(session_ref)
        except BaseException:
            if runtime is not None:
                self._forget_runtime_feeds(runtime)
            raise
        if runtime is not None:
            self._forget_runtime_feeds(runtime)
        else:
            self._forget_feeds_at_key(key)

    # ---- live feed registry（私有钩子；不提供公开列表/枚举） -----------

    @staticmethod
    def _feed_key(work_dir: Any, session_id: Any) -> tuple[str, str]:
        root = _canonical_live_root(work_dir)
        sid = str(session_id or "").strip()
        if not sid:
            raise ValueError("session_id 不能为空")
        return (root, sid)

    def _register_live_feed(self, feed: Any, *, work_dir: Any,
                            owner: str = "runtime",
                            runtime: Any = None) -> bool:
        if not isinstance(feed, LiveSessionFeed):
            raise ValueError(
                f"需要 LiveSessionFeed，收到 {type(feed).__name__}")
        if feed.closed:
            return False
        key = self._feed_key(work_dir, feed.session_id)
        entry = _LiveFeedEntry(
            work_dir=key[0],
            session_id=key[1],
            generation=int(feed.generation),
            owner=str(owner or ""),
            feed=feed,
            runtime=runtime,
        )
        stale_feed: LiveSessionFeed | None = None
        with self._feed_lock:
            old = self._live_feeds.get(key)
            if old is not None and old.feed is not feed:
                if (not old.feed.closed
                        and int(old.feed.generation) > entry.generation):
                    return False
                self._live_feed_identity.pop(id(old.feed), None)
                stale_feed = old.feed
            self._live_feeds[key] = entry
            self._live_feed_identity[id(feed)] = (key, feed)
        if stale_feed is not None:
            try:
                stale_feed.close("stale_generation")
            except Exception:                               # noqa: BLE001
                pass
        return True

    def _unregister_live_feed(self, feed: Any) -> bool:
        if not isinstance(feed, LiveSessionFeed):
            return False
        with self._feed_lock:
            rec = self._live_feed_identity.get(id(feed))
            if rec is None or rec[1] is not feed:
                return False
            key = rec[0]
            entry = self._live_feeds.get(key)
            if entry is not None and entry.feed is feed:
                self._live_feeds.pop(key, None)
            self._live_feed_identity.pop(id(feed), None)
            return True

    def _lookup_live_feed(self, session_ref: Any) -> LiveSessionFeed | None:
        if not isinstance(session_ref, SessionRef):
            return None
        try:
            key = self._feed_key(
                session_ref.work_dir, session_ref.session_id)
        except ValueError:
            return None
        with self._feed_lock:
            entry = self._live_feeds.get(key)
            if entry is None:
                return None
            feed = entry.feed
            if feed.closed:
                self._live_feeds.pop(key, None)
                self._live_feed_identity.pop(id(feed), None)
                return None
            ref_gen = int(session_ref.generation or 0)
            if ref_gen and ref_gen != int(feed.generation):
                raise StaleGeneration(
                    f"live feed generation 不匹配: {ref_gen} != "
                    f"{int(feed.generation)}")
            return feed

    def _bind_runtime(self, runtime: Any) -> None:
        if runtime is None:
            return
        try:
            setattr(runtime, "_live_feed_host", self)
        except Exception:                                   # noqa: BLE001
            pass
        self._sync_runtime_feed(runtime)

    def _sync_runtime_feed(self, runtime: Any) -> None:
        try:
            feed = getattr(runtime, "_live_feed", None)
        except Exception:                                   # noqa: BLE001
            feed = None
        if not isinstance(feed, LiveSessionFeed):
            return
        if feed.closed:
            self._unregister_live_feed(feed)
            return
        try:
            ref = runtime.session_ref
            work_dir = getattr(runtime, "work_dir", "")
        except Exception:                                   # noqa: BLE001
            return
        if not isinstance(ref, SessionRef) or not work_dir:
            return
        sid = str(ref.session_id or "")
        if (not sid or str(feed.session_id) != sid
                or int(feed.generation) != int(ref.generation or 0)):
            self._unregister_live_feed(feed)
            return
        try:
            key = self._feed_key(work_dir, sid)
        except ValueError:
            return
        with self._feed_lock:
            rec = self._live_feed_identity.get(id(feed))
            if rec is not None and rec[1] is feed and rec[0] == key:
                return
        self._unregister_live_feed(feed)
        try:
            self._register_live_feed(
                feed, work_dir=work_dir, owner="runtime", runtime=runtime)
        except ValueError:
            return

    def _forget_runtime_feeds(self, runtime: Any) -> None:
        with self._feed_lock:
            keys = [
                (key, entry)
                for key, entry in self._live_feeds.items()
                if entry.runtime is runtime
            ]
            for key, entry in keys:
                self._live_feeds.pop(key, None)
                self._live_feed_identity.pop(id(entry.feed), None)
        for _key, entry in keys:
            try:
                if not entry.feed.closed:
                    entry.feed.close(reason="closed")
            except Exception:                               # noqa: BLE001
                pass

    def _forget_feeds_at_key(self, key: tuple[str, str]) -> None:
        with self._feed_lock:
            entry = self._live_feeds.pop(key, None)
            if entry is not None:
                self._live_feed_identity.pop(id(entry.feed), None)
        if entry is not None:
            try:
                if not entry.feed.closed:
                    entry.feed.close(reason="closed")
            except Exception:                               # noqa: BLE001
                pass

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
        self._bind_runtime(runtime)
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
            if new_key != old_key:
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
        self._bind_runtime(runtime)
        return OpenResult(runtime, False)
