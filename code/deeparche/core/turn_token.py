"""TurnToken —— 回合取消的一等凭据（0.45.6 Phase 1）。

取消不是布尔旗标：它必须能从产品/编排传播到 LLM 流、审批等待、工具派发与
子代理；并且必须保留**第一个**取消原因（后续 cancel 幂等）。

取消唤醒/监听契约（T1）：
- `cancel()` 置状态后唤醒等待者（Event）并在锁外异步派发已注册监听器；
  回调异常隔离为 RuntimeWarning；cancel 调用本身不等回调/流关闭/worker；
- `add_cancel_callback(callback)` 注册回调，返回句柄；已取消时立即异步触发并
  返回 0；`remove_cancel_callback(handle)` 移除，避免监听器泄漏；
- `wait_cancelled(timeout)` 以 Event 阻塞等待取消信号。

不持久化 token 对象；durable 终态由 `ContextManager.close_turn` 写
`sys_turn_end`。token 自身从不直接写 Context。
"""

from __future__ import annotations

import inspect
import queue
import threading
import warnings
from typing import Callable, Iterable


class TurnBusyError(RuntimeError):
    """同一 AgentLoop 已有 active run（内核不可重入 fail-fast）。"""


class TurnCancelled(RuntimeError):
    """回合已取消（`raise_if_cancelled` 抛出；reason 保留首因）。"""

    def __init__(self, reason: str) -> None:
        super().__init__(f"turn cancelled: {reason}")
        self.reason = reason


class TurnToken:
    """线程安全的取消凭据树（parent cancel → children cancel）。"""

    __slots__ = ("turn_id", "_reason", "_cancelled", "_lock", "_children",
                 "_parent", "_cancel_event", "_listeners", "_next_listener_id")

    def __init__(self, turn_id: str = "", *, parent: "TurnToken | None" = None
                 ) -> None:
        self.turn_id = turn_id
        self._reason: str | None = None
        self._cancelled = False
        self._lock = threading.RLock()
        self._children: list[TurnToken] = []
        self._parent = parent
        self._cancel_event = threading.Event()
        self._listeners: dict[int, Callable[[str], None]] = {}
        self._next_listener_id = 1

    @property
    def cancelled(self) -> bool:
        with self._lock:
            return self._cancelled

    @property
    def reason(self) -> str | None:
        with self._lock:
            return self._reason

    @staticmethod
    def _invoke_listener(callback: Callable[[str], None], reason: str) -> None:
        try:
            callback(reason)
        except Exception as exc:  # noqa: BLE001 —— 监听器异常隔离
            warnings.warn(
                f"[turn-token] cancel callback failed: {type(exc).__name__}: {exc}",
                RuntimeWarning)

    @classmethod
    def _dispatch_listeners(cls, callbacks: list[Callable[[str], None]],
                            reason: str) -> None:
        """锁外异步派发（每回调独立 daemon 线程：不阻塞 cancel/不互相拖累）。"""
        for callback in callbacks:
            try:
                thread = threading.Thread(
                    target=cls._invoke_listener,
                    args=(callback, reason),
                    name="turn-cancel-listener",
                    daemon=True,
                )
                thread.start()
            except RuntimeError as exc:  # noqa: BLE001 —— 线程不可创建也不阻塞取消
                warnings.warn(
                    f"[turn-token] cancel callback dispatch failed: {exc}",
                    RuntimeWarning)

    def cancel(self, reason: str = "user") -> None:
        """幂等取消；保留第一个 reason，唤醒等待者并级联到全部 children。"""
        with self._lock:
            if self._cancelled:
                return
            self._cancelled = True
            self._reason = str(reason or "user")
            first_reason = self._reason
            self._cancel_event.set()
            callbacks = list(self._listeners.values())
            self._listeners.clear()
            children = list(self._children)
        # 锁外派发/级联：回调可再入读 token 而不死锁；cancel 不等回调完成。
        self._dispatch_listeners(callbacks, first_reason)
        for child in children:
            child.cancel(first_reason)

    def child(self) -> "TurnToken":
        """创建子 token（父已取消则立即取消）。"""
        with self._lock:
            child = TurnToken(self.turn_id, parent=self)
            self._children.append(child)
            reason = self._reason
            cancelled = self._cancelled
        if cancelled:
            child.cancel(reason or "user")
        return child

    def raise_if_cancelled(self) -> None:
        with self._lock:
            if self._cancelled:
                raise TurnCancelled(self._reason or "user")

    def wait_cancelled(self, timeout: float | None = None) -> bool:
        """阻塞等待取消信号；返回是否已取消（Event 唤醒，无轮询）。"""
        return self._cancel_event.wait(timeout)

    def add_cancel_callback(self, callback: Callable[[str], None]) -> int:
        """注册取消回调（回调签名为 `(reason: str) -> None`）。

        返回监听器句柄（>0）；token 已取消时立即异步触发并返回 0。
        回调异常被隔离；回调执行不在 token 锁内，且不阻塞 cancel 调用方。
        """
        with self._lock:
            if self._cancelled:
                already_cancelled = True
                reason = self._reason or "user"
                handle = 0
            else:
                already_cancelled = False
                handle = self._next_listener_id
                self._next_listener_id += 1
                self._listeners[handle] = callback
        if already_cancelled:
            self._dispatch_listeners([callback], reason)
        return handle

    def remove_cancel_callback(self, handle: int) -> bool:
        """移除已注册监听器（幂等；取消后监听器表已清空，返回 False）。"""
        if not handle:
            return False
        with self._lock:
            return self._listeners.pop(int(handle), None) is not None

    def children(self) -> Iterable["TurnToken"]:
        with self._lock:
            return tuple(self._children)


def accepts_cancel_token(func: object) -> bool:
    """能力探测：callable 是否显式声明 `cancel_token` 关键字参数。

    仅显式声明视为支持取消契约（`**kwargs` 不算——避免把忽略取消的替身
    误判为可取消实现）；调用方在未声明时由自身取消竞态包装兜底。
    """
    try:
        params = inspect.signature(func).parameters  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    return "cancel_token" in params


# ---- 取消竞态迭代原语（T1）----
# 每个 next(iterator) 在 daemon reader 线程执行；消费方等待与取消信号竞态。
# 成功取出一个元素后 reader 暂停，直到消费方请求下一个（rendezvous）：
# 这样“元素产出后才发生的取消”不会丢弃已产出元素，且 generator 内取消
# 只会在消费方处理完上一元素、请求下一元素时发生——与同步迭代语义一致。
_STREAM_GO = object()
_STREAM_STOP = object()
_STREAM_ITEM = object()
_STREAM_END = object()
_STREAM_ERROR = object()
_STREAM_CANCELLED = object()
_STREAM_WAKE = object()


def _close_stream_iterator(iterator: object, thread_name: str) -> None:
    close = getattr(iterator, "close", None)
    if callable(close):
        try:
            close()
        except Exception as exc:  # noqa: BLE001 —— close 失败可见但不掩盖取消
            warnings.warn(
                f"[{thread_name}] iterator close failed: "
                f"{type(exc).__name__}: {exc}", RuntimeWarning)


def iter_with_cancel(iterator, token: "TurnToken | None", *,
                     thread_name: str = "turn-cancel-reader"):
    """取消竞态迭代阻塞式 iterator（无 token 时零行为变化）。

    取消时立即停止消费，不等下一事件/读超时/非合作 close；reader 线程
    daemon 持有可能阻塞的原生调用，待其解除后自行关闭 iterator。cleanup
    不 join reader（不把非合作 provider 放回取消关键路径）。
    """
    if token is None:
        yield from iterator
        return
    if token.cancelled:
        _close_stream_iterator(iterator, thread_name)
        return
    req_q: queue.Queue = queue.Queue()
    resp_q: queue.Queue = queue.Queue()
    abort = threading.Event()

    def _reader() -> None:
        try:
            while True:
                request = req_q.get()
                if (request is _STREAM_STOP or abort.is_set()
                        or token.cancelled):
                    return
                try:
                    item = next(iterator)
                except StopIteration:
                    resp_q.put((_STREAM_END, None))
                    return
                except BaseException as exc:  # noqa: BLE001 —— 异常转交消费方
                    if abort.is_set() or token.cancelled:
                        resp_q.put((_STREAM_CANCELLED, None))
                    else:
                        resp_q.put((_STREAM_ERROR, exc))
                    return
                if abort.is_set() or token.cancelled:
                    resp_q.put((_STREAM_CANCELLED, None))
                    return
                resp_q.put((_STREAM_ITEM, item))
        finally:
            _close_stream_iterator(iterator, thread_name)

    def _on_cancel(_reason: str) -> None:
        abort.set()
        resp_q.put((_STREAM_WAKE, None))

    handle = token.add_cancel_callback(_on_cancel)
    reader = threading.Thread(target=_reader, name=thread_name, daemon=True)
    try:
        reader.start()
        while True:
            if token.cancelled:
                return
            req_q.put(_STREAM_GO)
            while True:
                kind, payload = resp_q.get()
                if token.cancelled:
                    return
                if kind is _STREAM_WAKE:
                    continue
                if kind is _STREAM_ITEM:
                    yield payload
                    break
                if kind is _STREAM_CANCELLED:
                    return
                if kind is _STREAM_END:
                    return
                if kind is _STREAM_ERROR:
                    raise payload
    finally:
        abort.set()
        req_q.put(_STREAM_STOP)
        if handle:
            token.remove_cancel_callback(handle)
