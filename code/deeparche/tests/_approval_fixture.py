"""测试用最小 ApprovalPort（不落 EventLog；只验证 loop 协议）。"""

from __future__ import annotations

import uuid
from typing import Any

from deeparche.core.approval import (
    APPROVED, DENIED, ApprovalOutcome, ApprovalTicket)
from deeparche.core.call_grant import canonical_args_hash


class DenyPort:
    """收到任何决策都返回 denied 的 fail-closed 测试 port。"""

    def request(self, *, session_id: str, call_id: str, tool_name: str,
                args: dict[str, Any] | None, requester: str, reason: str,
                kind: str) -> ApprovalTicket:
        return ApprovalTicket(
            request_id=f"apr-test-{uuid.uuid4().hex[:10]}",
            session_id=session_id or "test", call_id=call_id,
            tool_name=tool_name,
            args_hash=canonical_args_hash(tool_name, args or {}),
            requester=requester, reason=reason, kind=kind)

    def resolve(self, ticket: ApprovalTicket, decision: str, *,
                decider: str = "user") -> ApprovalOutcome:
        return ApprovalOutcome(
            request_id=ticket.request_id, status=DENIED,
            decision="deny", decider=decider, decided_ts=0.0)


class EchoPort:
    """按决策返回 approve/deny 的测试 port（无 EventLog）。"""

    def request(self, *, session_id: str, call_id: str, tool_name: str,
                args: dict[str, Any] | None, requester: str, reason: str,
                kind: str) -> ApprovalTicket:
        return ApprovalTicket(
            request_id=f"apr-test-{uuid.uuid4().hex[:10]}",
            session_id=session_id or "test", call_id=call_id,
            tool_name=tool_name,
            args_hash=canonical_args_hash(tool_name, args or {}),
            requester=requester, reason=reason, kind=kind)

    def resolve(self, ticket: ApprovalTicket, decision: str, *,
                decider: str = "user") -> ApprovalOutcome:
        approved = str(decision).lower() in ("approve", "allow", "remember")
        return ApprovalOutcome(
            request_id=ticket.request_id,
            status=APPROVED if approved else DENIED,
            decision=str(decision), decider=decider, decided_ts=0.0)
