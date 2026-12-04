"""审批端口（M1.2c 2026-10-24）。

内核只定义**最小协议**，不 import 产品实现：

- `request(...)`：为一次待批动作建立唯一 ticket；实现方负责把
  `sys_approval{status=requested}` 落 EventLog 并 durable（`tool_dispatch`）。
- `resolve(ticket, decision)`：唯一终态写者；状态只能是
  approved/denied/timeout/cancelled，且按 `request_id + status` 幂等。
- 没有 port 时 loop **fail-closed**（不派发），不得静默放行。

`ApprovalTicket` 把 request identity 从 loop 传给 CLI/bus：request_id、
session_id、call_id、canonical args_hash 只在本对象里生成一次。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

APPROVED = "approved"
DENIED = "denied"
TIMEOUT = "timeout"
CANCELLED = "cancelled"
APPROVAL_STATUSES = frozenset({APPROVED, DENIED, TIMEOUT, CANCELLED})


@dataclass(frozen=True)
class ApprovalTicket:
    """一次审批的唯一身份（由 port.request 生成并返回）。"""

    request_id: str
    session_id: str
    call_id: str
    tool_name: str
    args_hash: str
    requester: str = "main"
    reason: str = ""
    kind: str = "tool"

    def __post_init__(self) -> None:
        if not str(self.request_id or ""):
            raise ValueError("ApprovalTicket.request_id 不能为空")
        if not str(self.args_hash or ""):
            raise ValueError("ApprovalTicket.args_hash 不能为空")


@dataclass(frozen=True)
class ApprovalOutcome:
    """审批终态（唯一写者返回）。"""

    request_id: str
    status: str
    decision: str = ""
    decider: str = ""
    note: str = ""
    decided_ts: float = 0.0

    def __post_init__(self) -> None:
        if self.status not in APPROVAL_STATUSES:
            raise ValueError(
                f"非法审批终态 {self.status!r}——应为 {sorted(APPROVAL_STATUSES)}")

    @property
    def approved(self) -> bool:
        return self.status == APPROVED

    @property
    def remembered(self) -> bool:
        return self.status == APPROVED and self.decision == "remember"


@runtime_checkable
class ApprovalPort(Protocol):
    """loop 持有的审批端口（实现由产品/装配注入；core 零产品依赖）。"""

    def request(self, *, session_id: str, call_id: str, tool_name: str,
                args: dict[str, Any] | None, requester: str, reason: str,
                kind: str) -> ApprovalTicket:
        ...

    def resolve(self, ticket: ApprovalTicket, decision: str, *,
                decider: str = "user") -> ApprovalOutcome:
        ...


__all__ = [
    "APPROVED", "DENIED", "TIMEOUT", "CANCELLED", "APPROVAL_STATUSES",
    "ApprovalTicket", "ApprovalOutcome", "ApprovalPort",
]
