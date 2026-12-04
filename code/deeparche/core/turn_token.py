"""TurnToken —— 回合取消的一等凭据（0.45.6 Phase 1）。

取消不是布尔旗标：它必须能从产品/编排传播到 LLM 流、审批等待、工具派发与
子代理；并且必须保留**第一个**取消原因（后续 cancel 幂等）。

不持久化 token 对象；durable 终态由 `ContextManager.close_turn` 写
`sys_turn_end`。token 自身从不直接写 Context。
"""

from __future__ import annotations

import threading
from typing import Iterable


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
                 "_parent")

    def __init__(self, turn_id: str = "", *, parent: "TurnToken | None" = None
                 ) -> None:
        self.turn_id = turn_id
        self._reason: str | None = None
        self._cancelled = False
        self._lock = threading.RLock()
        self._children: list[TurnToken] = []
        self._parent = parent

    @property
    def cancelled(self) -> bool:
        with self._lock:
            return self._cancelled

    @property
    def reason(self) -> str | None:
        with self._lock:
            return self._reason

    def cancel(self, reason: str = "user") -> None:
        """幂等取消；保留第一个 reason，并级联到全部 children。"""
        with self._lock:
            first = not self._cancelled
            if first:
                self._cancelled = True
                self._reason = str(reason or "user")
            children = list(self._children)
        if first:
            for child in children:
                child.cancel(reason)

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

    def children(self) -> Iterable["TurnToken"]:
        with self._lock:
            return tuple(self._children)
