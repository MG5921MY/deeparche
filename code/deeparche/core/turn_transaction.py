"""TurnTransaction —— 回合终态的显式所有者（0.45.6 Phase 1b）。

终态不是从生成器为何退出推断出来的：`done` 是业务终态，
`GeneratorExit` 只是 Python 控制流。本对象只在 `running` 时接受一次终止，
之后 `finish()` 幂等，并通过 `ContextManager.close_turn` 写
synthetic results + `sys_turn_end`（单 append_many）。
"""

from __future__ import annotations

import warnings
from typing import Any

from deeparche.core.turn_token import TurnToken

_TERMINAL = frozenset({"completed", "cancelled", "failed", "recovered"})


class TurnTransaction:
    """一个回合的显式终态（running → completed/cancelled/failed/recovered）。"""

    __slots__ = ("turn_id", "token", "context", "state", "reason", "finished")

    def __init__(self, turn_id: str, token: TurnToken, context: Any) -> None:
        self.turn_id = str(turn_id or "")
        self.token = token
        self.context = context
        self.state = "running"
        self.reason = ""
        self.finished = False

    def _settle(self, state: str, reason: str) -> bool:
        if self.state != "running":
            return False
        self.state = state
        self.reason = str(reason or state)
        return True

    def complete(self, reason: str = "completed") -> None:
        self._settle("completed", reason)

    def cancel(self, reason: str = "user") -> None:
        if self._settle("cancelled", reason):
            self.token.cancel(reason)

    def fail(self, reason: str = "error") -> None:
        """失败终止：与 cancel 对称地传播取消到 token/children。"""
        if self._settle("failed", reason):
            self.token.cancel(reason)

    def consumer_close(self) -> None:
        self.cancel("consumer")

    def finish(self) -> None:
        """写唯一终态事件；终态未决时按 failed/unknown-exit 收口。"""
        if self.finished:
            return
        if self.state not in _TERMINAL:
            self.fail("unknown-exit")
        self.finished = True
        sealed = self.context.close_turn(
            self.reason or self.state,
            status=self.state,
            turn_id=self.turn_id)
        if sealed:
            warnings.warn(
                f"[tool-pairing] 回合中止，补写 {len(sealed)} 条取消结果",
                RuntimeWarning)
        session_status = ("idle" if self.state in ("completed", "recovered")
                          else "interrupted")
        write_state = getattr(self.context, "append_session_state", None)
        if callable(write_state):
            try:
                write_state(session_status, self.reason or self.state,
                            self.turn_id)
            except Exception as exc:  # noqa: BLE001 —— 状态写失败 fail-closed
                mark = getattr(self.context, "mark_degraded", None)
                if callable(mark):
                    mark(f"session state terminal write failed: {exc}")
                warnings.warn(
                    f"[session-state] terminal 写入失败: {exc}", RuntimeWarning)
