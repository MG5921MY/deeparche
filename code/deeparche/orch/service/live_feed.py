"""LiveSessionFeed：会话级进程内实时只读事件发布器（generic；无产品依赖）。

设计（PLAN-000523 R1 / OUT-000885）：

- 每个活跃会话/一代 generation 一个只读发布器（由持有写权的运行实例拥有）；
- 两类事件：durable（与 EventLog 同源，带原 EventLog seq）与 ephemeral
  （仅内存实时事件，带单调 live_seq + 最近已提交 EventLog seq 锚点）；
- 有界 ring（事件数/字节上限）与每订阅者有界队列/字节预算；发布者只做
  定长入队/裁剪/丢弃并标 lagged/resync_required，永不等待订阅者；
- close/flush 幂等、异常隔离；订阅 close 只释放自身；无后台线程；
- LiveEvent / PyAPI 由产品 harness 负责，本模块不 import product。
"""

from __future__ import annotations

import copy
import threading
import weakref
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

__all__ = [
    "LIVE_FEED_RING_MAX_EVENTS",
    "LIVE_FEED_RING_MAX_BYTES",
    "LIVE_FEED_SUBSCRIBER_MAX_EVENTS",
    "LIVE_FEED_SUBSCRIBER_MAX_BYTES",
    "LiveFeedError",
    "LiveFeedEvent",
    "LiveSubscription",
    "LiveSessionFeed",
]

#: ring 事件数上限（实现常量；R1 初始值 512）。
LIVE_FEED_RING_MAX_EVENTS = 512
#: ring 字节预算上限（实现常量；R1 初始值 2 MiB）。
LIVE_FEED_RING_MAX_BYTES = 2 * 1024 * 1024
#: 每订阅者队列事件数上限（默认与 ring 同量级：合法游标完整重放必可装入）。
LIVE_FEED_SUBSCRIBER_MAX_EVENTS = LIVE_FEED_RING_MAX_EVENTS
#: 每订阅者字节预算上限。
LIVE_FEED_SUBSCRIBER_MAX_BYTES = LIVE_FEED_RING_MAX_BYTES


class LiveFeedError(RuntimeError):
    """generic live feed 可见错误（harness 负责映射为 HarnessError）。

    `code` ∈ `resync_required` / `stale_generation`；`details` 携带
    live_seq/覆盖范围/generation 等诊断字段。
    """

    def __init__(self, code: str, message: str, *,
                 details: dict[str, Any] | None = None) -> None:
        code_text = str(code or "").strip()
        if not code_text:
            raise ValueError("LiveFeedError.code 不能为空")
        self.code = code_text
        self.message = str(message or "")
        self.details = dict(details or {})
        super().__init__(self.message)

    def __str__(self) -> str:
        return f"[{self.code}] {self.message}" if self.message else self.code


@dataclass(frozen=True)
class LiveFeedEvent:
    """feed 内部事件（被 harness 投影为 LiveEvent；不持久化）。"""

    ephemeral: bool
    live_seq: int
    kind: str
    payload: dict
    durable_anchor_seq: int = 0
    event_seq: int = 0
    event_id: str = ""
    ts: str = ""


def _nonneg_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} 必须是非负整数——实际: {value!r}")
    return value


def _positive_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} 必须是正整数——实际: {value!r}")
    return value


def _estimate_bytes(value: Any) -> int:
    """事件/队列字节预算的线性近似（不序列化/不无限递归复制）。"""
    if value is None:
        return 8
    if isinstance(value, bool):
        return 8
    if isinstance(value, (int, float)):
        return 16
    if isinstance(value, str):
        return len(value.encode("utf-8")) + 1
    if isinstance(value, (bytes, bytearray)):
        return len(value) + 1
    if isinstance(value, Mapping):
        total = 16
        for key, item in value.items():
            total += _estimate_bytes(key) + _estimate_bytes(item)
        return total
    if isinstance(value, (list, tuple, set, frozenset)):
        total = 16
        for item in value:
            total += _estimate_bytes(item)
        return total
    return len(str(value).encode("utf-8")) + 1


def _event_size(event: LiveFeedEvent) -> int:
    return (64
            + len(event.kind.encode("utf-8"))
            + _estimate_bytes(event.payload)
            + len(event.event_id.encode("utf-8"))
            + len(event.ts.encode("utf-8")))


def _clone_event(event: LiveFeedEvent) -> LiveFeedEvent:
    return LiveFeedEvent(
        ephemeral=event.ephemeral,
        live_seq=event.live_seq,
        kind=event.kind,
        payload=_payload_copy(event.payload),
        durable_anchor_seq=event.durable_anchor_seq,
        event_seq=event.event_seq,
        event_id=event.event_id,
        ts=event.ts,
    )


class LiveSubscription:
    """单个订阅者的有界队列与等待/关闭/背压状态（由 feed 锁保护）。"""

    def __init__(self, feed: "LiveSessionFeed", *,
                 after_live_seq: int, include_ephemeral: bool) -> None:
        self._feed = feed
        self._include_ephemeral = bool(include_ephemeral)
        self._delivered_live_seq = int(after_live_seq)
        self._queue: deque[tuple[LiveFeedEvent, int]] = deque()
        self._queue_bytes = 0
        self._closed = False
        self._terminal_error: LiveFeedError | None = None

    # ---- feed 锁内操作 ----

    def _enqueue_locked(self, event: LiveFeedEvent, size: int) -> bool:
        if self._closed:
            return False
        if event.ephemeral and not self._include_ephemeral:
            return True
        if (len(self._queue) + 1 > self._feed._subscriber_max_events
                or self._queue_bytes + size
                > self._feed._subscriber_max_bytes):
            self._mark_lag_locked(event)
            return False
        self._queue.append((event, size))
        self._queue_bytes += size
        return True

    def _mark_lag_locked(self, event: LiveFeedEvent) -> None:
        feed = self._feed
        self._queue.clear()
        self._queue_bytes = 0
        self._closed = True
        self._terminal_error = feed._resync_error_locked(
            self._delivered_live_seq, "slow_consumer",
            lagged=True, dropped_live_seq=event.live_seq)
        feed._subscribers.discard(self)

    def _mark_terminal_locked(self, error: LiveFeedError) -> None:
        self._queue.clear()
        self._queue_bytes = 0
        self._closed = True
        self._terminal_error = error
        self._feed._subscribers.discard(self)

    # ---- 公共等待/关闭 ----

    def next_event(self) -> LiveFeedEvent | None:
        """等待下一条事件；正常结束/自身或 feed 正常关闭返回 None。"""
        feed = self._feed
        with feed._cond:
            while True:
                if self._terminal_error is not None:
                    error = self._terminal_error
                    if (error.code == "resync_required"
                            and not feed._closed):
                        details = dict(error.details)
                        earliest = feed._earliest_live_seq_locked()
                        details.update({
                            "live_seq": feed._live_seq,
                            "latest_live_seq": feed._live_seq,
                            "earliest_live_seq": earliest,
                            "ring_earliest_live_seq": earliest,
                            "ring_latest_live_seq": feed._live_seq,
                        })
                        error = LiveFeedError(
                            error.code, error.message, details=details)
                    raise error
                if self._queue:
                    event, size = self._queue.popleft()
                    self._queue_bytes -= size
                    self._delivered_live_seq = event.live_seq
                    if event.ephemeral and not self._include_ephemeral:
                        continue
                    return _clone_event(event)
                if self._closed:
                    return None
                if feed._closed:
                    if feed._close_reason == "stale_generation":
                        self._terminal_error = feed._stale_error_locked()
                        raise self._terminal_error
                    return None
                feed._cond.wait()

    def close(self) -> None:
        """释放自身订阅（幂等；清除 terminal/队列；只影响本订阅）。"""
        feed = self._feed
        with feed._cond:
            self._closed = True
            self._terminal_error = None
            self._queue.clear()
            self._queue_bytes = 0
            feed._subscribers.discard(self)
            feed._cond.notify_all()

    @property
    def delivered_live_seq(self) -> int:
        with self._feed._cond:
            return self._delivered_live_seq

    @property
    def closed(self) -> bool:
        with self._feed._cond:
            return self._closed


class LiveSessionFeed:
    """每活跃会话一个的只读实时发布器（generic；无产品依赖）。"""

    def __init__(self, session_id: str = "", generation: int = 1, *,
                 ring_max_events: int = LIVE_FEED_RING_MAX_EVENTS,
                 ring_max_bytes: int = LIVE_FEED_RING_MAX_BYTES,
                 subscriber_max_events: int = LIVE_FEED_SUBSCRIBER_MAX_EVENTS,
                 subscriber_max_bytes: int = LIVE_FEED_SUBSCRIBER_MAX_BYTES
                 ) -> None:
        self._session_id = str(session_id or "")
        if (isinstance(generation, bool) or not isinstance(generation, int)
                or generation < 0):
            raise ValueError(
                f"generation 必须是非负整数——实际: {generation!r}")
        self._generation = int(generation)
        self._ring_max_events = _positive_int(
            ring_max_events, "ring_max_events")
        self._ring_max_bytes = _positive_int(ring_max_bytes, "ring_max_bytes")
        self._subscriber_max_events = _positive_int(
            subscriber_max_events, "subscriber_max_events")
        self._subscriber_max_bytes = _positive_int(
            subscriber_max_bytes, "subscriber_max_bytes")
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._ring: deque[tuple[LiveFeedEvent, int]] = deque()
        self._ring_bytes = 0
        self._live_seq = 0
        self._durable_anchor_seq = 0
        self._closed = False
        self._close_reason = ""
        self._subscribers: weakref.WeakSet[LiveSubscription] = weakref.WeakSet()

    # ---- 只读投影 ----

    @property
    def session_id(self) -> str:
        return self._session_id

    @property
    def generation(self) -> int:
        return self._generation

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    @property
    def close_reason(self) -> str:
        with self._lock:
            return self._close_reason

    @property
    def latest_live_seq(self) -> int:
        with self._lock:
            return self._live_seq

    @property
    def earliest_live_seq(self) -> int:
        with self._lock:
            return self._earliest_live_seq_locked()

    def _earliest_live_seq_locked(self) -> int:
        if not self._ring:
            return self._live_seq + 1
        return self._ring[0][0].live_seq

    def stats(self) -> dict[str, Any]:
        """只读诊断统计（供测试/观测；不是 Harness 公共 DTO）。"""
        with self._lock:
            return {
                "session_id": self._session_id,
                "generation": self._generation,
                "closed": self._closed,
                "close_reason": self._close_reason,
                "live_seq": self._live_seq,
                "durable_anchor_seq": self._durable_anchor_seq,
                "earliest_live_seq": self._earliest_live_seq_locked(),
                "latest_live_seq": self._live_seq,
                "ring_count": len(self._ring),
                "ring_bytes": self._ring_bytes,
                "ring_max_events": self._ring_max_events,
                "ring_max_bytes": self._ring_max_bytes,
                "subscriber_count": len(self._subscribers),
                "subscriber_max_events": self._subscriber_max_events,
                "subscriber_max_bytes": self._subscriber_max_bytes,
            }

    # ---- 发布（永不等待订阅者；异常隔离） ----

    def publish_ephemeral(self, kind: str, payload: Mapping | None = None, *,
                          durable_anchor_seq: int | None = None
                          ) -> LiveFeedEvent | None:
        kind_text = str(kind or "").strip()
        if not kind_text:
            raise ValueError("kind 不能为空")
        body = _payload_copy(payload)
        anchor_override = (None if durable_anchor_seq is None
                           else _nonneg_int(
                               durable_anchor_seq, "durable_anchor_seq"))
        with self._cond:
            if self._closed:
                return None
            self._live_seq += 1
            anchor = self._durable_anchor_seq
            if anchor_override is not None:
                anchor = max(anchor, anchor_override)
            event = LiveFeedEvent(
                ephemeral=True, live_seq=self._live_seq, kind=kind_text,
                payload=body, durable_anchor_seq=int(anchor))
            self._publish_locked(event)
            return _clone_event(event)

    def publish_durable(self, *, seq: Any, kind: str,
                        payload: Mapping | None = None,
                        event_id: str = "", ts: str = ""
                        ) -> LiveFeedEvent | None:
        seq_i = _nonneg_int(seq, "seq")
        kind_text = str(kind or "").strip()
        if not kind_text:
            raise ValueError("kind 不能为空")
        body = _payload_copy(payload)
        with self._cond:
            if self._closed:
                return None
            self._live_seq += 1
            self._durable_anchor_seq = max(self._durable_anchor_seq, seq_i)
            event = LiveFeedEvent(
                ephemeral=False, live_seq=self._live_seq, kind=kind_text,
                payload=body, durable_anchor_seq=0, event_seq=seq_i,
                event_id=str(event_id or ""), ts=str(ts or ""))
            self._publish_locked(event)
            return _clone_event(event)

    def _publish_locked(self, event: LiveFeedEvent) -> None:
        size = _event_size(event)
        self._append_ring_locked(event, size)
        subscribers = list(self._subscribers)
        for sub in subscribers:
            try:
                sub._enqueue_locked(event, size)
            except Exception:                       # noqa: BLE001 —— 隔离
                sub._mark_terminal_locked(
                    LiveFeedError(
                        "resync_required", "live 订阅队列入队异常",
                        details={
                            "reason": "subscriber_error",
                            "session_id": self._session_id,
                            "generation": self._generation,
                            "live_seq": self._live_seq,
                            "after_live_seq": sub._delivered_live_seq,
                            "earliest_live_seq": (
                                self._earliest_live_seq_locked()),
                            "latest_live_seq": self._live_seq,
                            "lagged": True,
                            "resync_required": True,
                        }))
        self._cond.notify_all()

    def _append_ring_locked(self, event: LiveFeedEvent, size: int) -> None:
        if size > self._ring_max_bytes:
            # 单条超过 ring 预算：不保留它（ring 清空→任何旧游标需 resync）；
            # live 订阅者仍尝试收到该条（队列预算同样拦截超大事件）。
            self._ring.clear()
            self._ring_bytes = 0
            return
        while (self._ring
               and (len(self._ring) >= self._ring_max_events
                    or self._ring_bytes + size > self._ring_max_bytes)):
            _old, old_size = self._ring.popleft()
            self._ring_bytes -= old_size
        self._ring.append((event, size))
        self._ring_bytes += size

    # ---- 订阅 / 游标 ----

    def subscribe(self, *, after_live_seq: int = 0,
                  include_ephemeral: bool = True) -> LiveSubscription:
        after = _nonneg_int(after_live_seq, "after_live_seq")
        if not isinstance(include_ephemeral, bool):
            raise ValueError("include_ephemeral 必须是 bool")
        with self._cond:
            if self._closed:
                if self._close_reason == "stale_generation":
                    raise self._stale_error_locked()
                if after > self._live_seq:
                    raise self._resync_error_locked(after, "cursor_gap")
                if after < self._live_seq:
                    raise self._resync_error_locked(after, "cursor_expired")
                sub = LiveSubscription(
                    self, after_live_seq=after,
                    include_ephemeral=include_ephemeral)
                sub._closed = True
                return sub
            earliest = self._earliest_live_seq_locked()
            if after < earliest - 1:
                raise self._resync_error_locked(after, "cursor_expired")
            if after > self._live_seq:
                raise self._resync_error_locked(after, "cursor_gap")
            replay: list[tuple[LiveFeedEvent, int]] = []
            replay_bytes = 0
            for event, size in self._ring:
                if event.live_seq <= after:
                    continue
                if event.ephemeral and not include_ephemeral:
                    continue
                replay.append((event, size))
                replay_bytes += size
            if (len(replay) > self._subscriber_max_events
                    or replay_bytes > self._subscriber_max_bytes):
                raise self._resync_error_locked(
                    after, "replay_exceeds_subscriber_budget")
            sub = LiveSubscription(
                self, after_live_seq=after,
                include_ephemeral=include_ephemeral)
            for event, size in replay:
                sub._queue.append((event, size))
                sub._queue_bytes += size
            self._subscribers.add(sub)
            return sub

    # ---- 生命周期 ----

    def flush(self) -> None:
        """幂等唤醒等待订阅者（发布无缓冲；不改变事件/游标语义）。"""
        with self._cond:
            self._cond.notify_all()

    def close(self, reason: str = "closed") -> None:
        """幂等关闭：正常 close ⇒ 订阅 drain 后 StopIteration/None；
        reason='stale_generation' ⇒ 订阅立即收到 stale_generation。"""
        reason_text = str(reason or "closed") or "closed"
        with self._cond:
            if self._closed:
                return
            self._closed = True
            self._close_reason = reason_text
            subscribers = list(self._subscribers)
            self._subscribers.clear()
            self._ring.clear()
            self._ring_bytes = 0
            if reason_text == "stale_generation":
                stale = self._stale_error_locked()
                for sub in subscribers:
                    sub._mark_terminal_locked(stale)
            self._cond.notify_all()

    # ---- 错误构造（feed 锁内） ----

    def _coverage_details_locked(self, after_live_seq: int) -> dict[str, Any]:
        earliest = self._earliest_live_seq_locked()
        return {
            "session_id": self._session_id,
            "generation": self._generation,
            "after_live_seq": int(after_live_seq),
            "live_seq": self._live_seq,
            "earliest_live_seq": earliest,
            "latest_live_seq": self._live_seq,
            "ring_earliest_live_seq": earliest,
            "ring_latest_live_seq": self._live_seq,
        }

    def _resync_error_locked(self, after_live_seq: int, reason: str, *,
                             lagged: bool = False,
                             dropped_live_seq: int | None = None
                             ) -> LiveFeedError:
        details = self._coverage_details_locked(after_live_seq)
        details.update({
            "reason": str(reason),
            "lagged": bool(lagged),
            "resync_required": True,
        })
        if dropped_live_seq is not None:
            details["dropped_live_seq"] = int(dropped_live_seq)
        return LiveFeedError(
            "resync_required",
            f"live 流游标超出 ring 覆盖或订阅积压（{reason}），"
            "需用 durable 快照/event.since 重建",
            details=details)

    def _stale_error_locked(self) -> LiveFeedError:
        details = self._coverage_details_locked(self._dummy_cursor_locked())
        details.update({
            "reason": "stale_generation",
            "close_reason": self._close_reason,
            "resync_required": True,
        })
        return LiveFeedError(
            "stale_generation",
            "live feed generation 已失效，旧 handle/订阅必须重读会话后重建",
            details=details)

    def _dummy_cursor_locked(self) -> int:
        return self._live_seq


def _payload_copy(payload: Mapping | None) -> dict:
    if payload is None:
        return {}
    if not isinstance(payload, Mapping):
        raise TypeError(
            f"payload 必须是 dict/Mapping 或 None，收到 "
            f"{type(payload).__name__}")
    try:
        return copy.deepcopy(dict(payload))
    except Exception as exc:                            # noqa: BLE001
        raise TypeError(
            f"payload 无法深拷贝为隔离快照: "
            f"{type(exc).__name__}: {exc}") from exc
