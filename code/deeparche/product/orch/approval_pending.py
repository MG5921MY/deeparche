"""scope-owned approval service（M1.2c 2026-10-24）。

单一审批 owner：

- `request()`：生成唯一 ticket，写 `sys_approval{status=requested}` 并 durable；
  bus 只是发布会话请求的 transport，不是第二事实源。
- `resolve()`：**唯一 terminal 写者**；按 `request_id + status` 幂等；
  approved/denied/timeout/cancelled 原样保真，不映射为 denied。
- `scope.close()`：只收口本 scope 的 pending，不波及父/兄弟。
- `audit.log` 是人类可读投影；outbox 是 transport（无 context 时暂存，
  下次 drain 到 EventLog）。

loop 只持 `core.approval.ApprovalPort`；本类实现该协议，core 不 import 本模块。
"""

from __future__ import annotations

import json
import os
import threading
import time
import warnings
from pathlib import Path
from typing import Any, Callable

from deeparche.core.approval import (
    APPROVED,
    CANCELLED as APPROVAL_CANCELLED,
    DENIED,
    TIMEOUT as APPROVAL_TIMEOUT,
    ApprovalOutcome,
    ApprovalTicket,
)
from deeparche.core.atomic import replace_with_retry
from deeparche.core.call_grant import canonical_args_hash
from deeparche.product.orch.approval import audited_decision
from deeparche.product.orch.approval_api import (
    APPROVE, CANCELLED, DENY, KIND_TOOL, REMEMBER,
    TIMEOUT, ApprovalDecision, ApprovalRequest, FileApprovalBus,
    normalize_decision as _normalize_decision, normalize_requester)
from deeparche.product.orch.approval_relay import resolve_decision


def build_request(*, kind: str, tool_name: str, args_display: str,
                  risk: str = "", system_reason: str = "",
                  model_reason: str = "", source: str = "main",
                  work_dir: str = "", session_id: str = "",
                  call_id: str = "", request_id: str = "",
                  args_hash: str = "",
                  timeout_s: float | None = None,
                  default_on_timeout: str = DENY) -> ApprovalRequest:
    """构造审批请求（唯一业务构造点；展示方只读字段）。"""
    if kind == KIND_TOOL and (not request_id or not args_hash):
        raise ValueError("工具审批必须复用 confirm_request 的 request_id/args_hash")
    return ApprovalRequest(
        request_id=(request_id or ApprovalRequest.new_id()),
        kind=kind,
        tool_name=tool_name or "",
        created_at=time.time(),
        args_display=args_display or "",
        risk=risk or "",
        system_reason=system_reason or "",
        model_reason=model_reason or "",
        requester=normalize_requester(source),
        session_id=str(session_id or ""),
        call_id=str(call_id or ""),
        args_hash=str(args_hash or ""),
        work_dir=work_dir or os.getcwd(),
        timeout_s=timeout_s,
        default_on_timeout=default_on_timeout,
    )


def publish_request(req: ApprovalRequest) -> Path:
    """发布请求到唯一 transport。"""
    return FileApprovalBus(req.work_dir or os.getcwd()).publish(req)


def wait_request(req: ApprovalRequest, *, agent_id: str = ""):
    """等待决策（注册点优先 / 总线同步桥单源）。"""
    return resolve_decision(req, agent_id=agent_id)


def normalize_decision(dec: Any) -> str:
    """把总线/契约决策归一为落审词。"""
    return _normalize_decision(getattr(dec, "decision", dec))


def audit_decision(work_dir: str, tool_name: str, decision: str, *,
                   summary: str = "", approver: str = "user",
                   session_id: str = "", request_id: str = "",
                   actor: str = "") -> str:
    """业务审计单源（audited_decision 薄包装；不新增审计格式）。"""
    return audited_decision(
        work_dir, tool_name or "", decision,
        summary=str(summary or ""), approver=approver,
        session_id=session_id, request_id=request_id, actor=actor)


def run_pending_tick(subagent_mgr: Any,
                     decide: Callable[[Any, str], str],
                     resolve: Callable[[Any, str, str], None]) -> None:
    """子代理审批 tick 的单源循环（展示/决策/投递由调用方注入）。"""
    if subagent_mgr is None:
        return
    try:
        pending = subagent_mgr.collect_pending_approvals()
    except Exception:  # noqa: BLE001 —— 收集失败不影响等待循环
        return
    for amgr, aid, aev, source in pending:
        try:
            decision = decide(aev, source)
        except Exception:  # noqa: BLE001
            decision = "deny"
        resolve(amgr, aid, decision)


class ApprovalTerminalError(RuntimeError):
    """审批请求/终态无法落 EventLog——必须可见，禁止 audit-only。"""


_DECISION_STATUS = {
    APPROVE: APPROVED, "allow": APPROVED, REMEMBER: APPROVED,
    DENY: DENIED, TIMEOUT: APPROVAL_TIMEOUT,
    CANCELLED: APPROVAL_CANCELLED, "cancel": APPROVAL_CANCELLED,
    APPROVED: APPROVED, DENIED: DENIED,
}
_DECISION_RAW = {
    APPROVE: APPROVE, "allow": APPROVE, REMEMBER: REMEMBER,
    DENY: DENY, TIMEOUT: TIMEOUT, CANCELLED: CANCELLED,
    "cancel": CANCELLED, APPROVED: APPROVE, DENIED: DENY,
}


def _status(decision: str) -> str:
    return _DECISION_STATUS.get(str(decision or "").lower(), DENIED)


def _raw_decision(decision: str) -> str:
    return _DECISION_RAW.get(str(decision or "").lower(), DENY)


def _ticket_for(req: ApprovalRequest) -> ApprovalTicket:
    return ApprovalTicket(
        request_id=req.request_id, session_id=req.session_id,
        call_id=req.call_id, tool_name=req.tool_name,
        args_hash=req.args_hash, requester=req.requester,
        reason=req.system_reason or "", kind=req.kind)


class ScopedApprovalPending:
    """scope-owned approval port/service（实现 core.ApprovalPort）。"""

    def __init__(self, *, session_id: str, work_dir: str,
                 context: Any = None, bus: FileApprovalBus | None = None,
                 effective_mode: str = "", approval_source: str = "",
                 parent_session_id: str = "", scope_id: str = "",
                 policy_getter: Callable[[], dict] | None = None,
                 root_session_id: str = "",
                 lineage: list[str] | tuple[str, ...] = (),
                 agent: str = "") -> None:
        self.session_id = str(session_id or "")
        self.work_dir = str(work_dir or "")
        self.context = context
        self._audit = {
            "effective_mode": str(effective_mode or ""),
            "approval_source": str(approval_source or ""),
            "parent_session_id": str(parent_session_id or ""),
            "scope_id": str(scope_id or session_id or ""),
            # S3：审计 root/origin/lineage（origin = 本 port 的 session_id）。
            "root_session_id": str(root_session_id or session_id or ""),
            "origin_session_id": str(session_id or ""),
            "lineage": list(lineage or ()),
            "agent": str(agent or ""),
        }
        self._policy_getter = policy_getter
        self.bus = bus or FileApprovalBus(self.work_dir)
        self._pending: dict[str, ApprovalRequest] = {}
        self._outcomes: dict[str, ApprovalOutcome] = {}
        self._timers: dict[str, threading.Timer] = {}
        self._lock = threading.RLock()
        self._drain_outbox()
        self._cancel_orphan_bus_requests()

    def _payload(self, req: ApprovalRequest) -> dict:
        out = {**_request_payload(req), **self._audit}
        if self._policy_getter is not None:
            try:
                out.update(self._policy_getter())
            except Exception:  # noqa: BLE001 —— 审计 fail-closed，不阻断审批
                out.update({"effective_mode": "manual",
                            "approval_source": "unknown"})
        return out

    def _cancel_orphan_bus_requests(self) -> None:
        """重启/新 service 接管同 session：旧 bus pending → cancelled。"""
        try:
            pending = self.bus.list_pending(session_id=self.session_id)
        except Exception:  # noqa: BLE001
            return
        for req in pending:
            if not req.request_id or req.request_id in self._pending:
                continue
            with self._lock:
                self._pending[req.request_id] = req
            try:
                self.bus.decide(req.request_id, CANCELLED,
                                decider="supervisor_recovery")
                self.resolve(_ticket_for(req), CANCELLED,
                             decider="supervisor_recovery")
            except Exception as exc:  # noqa: BLE001
                warnings.warn(
                    f"[approval] 陈旧 pending 收口失败（{req.request_id}）: "
                    f"{exc}", RuntimeWarning, stacklevel=2)
                with self._lock:
                    self._pending.pop(req.request_id, None)

    # ---- ApprovalPort -------------------------------------------------
    def request(self, *, session_id: str, call_id: str, tool_name: str,
                args: dict[str, Any] | None, requester: str,
                reason: str, kind: str,
                timeout_s: float | None = None,
                default_on_timeout: str = DENY,
                args_display: str = "",
                args_raw: str = "") -> ApprovalTicket:
        """建立唯一 ticket；requested 事件先 durable（bus 由展示面发布）。"""
        args_dict = dict(args or {})
        request_id = ApprovalRequest.new_id()
        sid = str(session_id or self.session_id)
        req = ApprovalRequest(
            request_id=request_id, kind=str(kind or "tool"),
            tool_name=str(tool_name or ""), created_at=_now(),
            args_display=(args_display or json.dumps(
                args_dict, ensure_ascii=False, sort_keys=True)),
            args_raw=(args_raw or json.dumps(
                args_dict, ensure_ascii=False, sort_keys=True)),
            system_reason=str(reason or ""), requester=str(requester or "main"),
            session_id=sid, call_id=str(call_id or ""),
            args_hash=canonical_args_hash(tool_name, args_dict),
            work_dir=self.work_dir,
            timeout_s=timeout_s,
            default_on_timeout=str(default_on_timeout or DENY))
        with self._lock:
            self._pending[request_id] = req
        try:
            if self.context is None:
                self._append_outbox({"request": json.loads(req.to_json()),
                                     "decision": None})
            else:
                self._append_request_event(req)
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                self._pending.pop(request_id, None)
            raise ApprovalTerminalError(
                f"审批请求落盘/发布失败（{request_id}）: {exc}") from exc
        self._arm_timeout(req)
        return _ticket_for(req)

    def _arm_timeout(self, req: ApprovalRequest) -> None:
        if req.timeout_s is None:
            return
        try:
            delay = max(0.0, float(req.timeout_s))
        except (TypeError, ValueError):
            return
        timer = threading.Timer(delay, self._on_timeout,
                                args=(req.request_id,))
        timer.daemon = True
        with self._lock:
            self._timers[req.request_id] = timer
        timer.start()

    def _on_timeout(self, request_id: str) -> None:
        """timeout_s 到点：transport 先落首答，再走同一 terminal writer。"""
        with self._lock:
            self._timers.pop(request_id, None)
            req = self._pending.get(request_id)
        if req is None:
            return
        try:
            dec = self.bus.get_decision(request_id)
            if dec is None and self.bus.get(request_id) is not None:
                self.bus.decide(request_id, TIMEOUT,
                                decider="system_timeout",
                                note="approval timeout")
                dec = self.bus.get_decision(request_id)
            if dec is not None:
                self.resolve(_ticket_for(req), dec.decision,
                             decider=dec.decider or "system_timeout")
            else:
                self.resolve(_ticket_for(req), TIMEOUT,
                             decider="system_timeout")
        except Exception as exc:  # noqa: BLE001
            warnings.warn(
                f"[approval] timeout 终态失败（{request_id}）: {exc}",
                RuntimeWarning, stacklevel=2)

    def resolve(self, ticket: ApprovalTicket, decision: str, *,
                decider: str = "user") -> ApprovalOutcome:
        """唯一 terminal 写者；重复 resolve 返回既有 outcome。"""
        status = _status(decision)
        with self._lock:
            existing = self._outcomes.get(ticket.request_id)
            if existing is not None:
                return existing
            req = self._pending.get(ticket.request_id)
        if req is None:
            if self._has_event(ticket.request_id, status):
                return self._outcome_from_event(ticket.request_id, status)
            raise ApprovalTerminalError(
                f"审批 {ticket.request_id} 未登记或已收口，拒绝写终态")
        # bus 的 decider 是作答身份（agent:<id>/system）；EventLog/audit 与
        # 决策文件 join 时保留同一身份，不统一降级为 user。
        try:
            bus_dec = self.bus.get_decision(ticket.request_id)
        except Exception:  # noqa: BLE001
            bus_dec = None
        if bus_dec is not None and str(bus_dec.decider or ""):
            decider = bus_dec.decider
        dec = ApprovalDecision(
            request_id=ticket.request_id, decision=_raw_decision(decision),
            decider=str(decider or "user"), note="",
            session_id=req.session_id)
        return self._terminal(req, dec)

    # ---- terminal -----------------------------------------------------
    def _terminal(self, req: ApprovalRequest,
                  dec: ApprovalDecision) -> ApprovalOutcome:
        status = _status(dec.decision)
        with self._lock:
            timer = self._timers.pop(req.request_id, None)
            if timer is not None:
                timer.cancel()
            existing = self._outcomes.get(req.request_id)
            if existing is not None:
                return existing
            if self.context is not None:
                if not self._has_event(req.request_id, status):
                    self.context.append_control("sys_approval", {
                        **self._payload(req), "status": status,
                        "decider": str(dec.decider or "system"),
                        "decision": str(dec.decision or ""),
                        "decided_ts": float(dec.decided_at or 0),
                    }, critical=True)
                    self.context.ensure_action_barriers("tool_dispatch")
                outcome = ApprovalOutcome(
                    request_id=req.request_id, status=status,
                    decision=str(dec.decision or ""),
                    decider=str(dec.decider or "system"),
                    note=str(dec.note or ""),
                    decided_ts=float(dec.decided_at or 0))
                self._consume_outbox(req.request_id, status)
            else:
                outcome = ApprovalOutcome(
                    request_id=req.request_id, status=status,
                    decision=str(dec.decision or ""),
                    decider=str(dec.decider or "system"),
                    note=str(dec.note or ""),
                    decided_ts=float(dec.decided_at or 0))
                self._append_outbox({
                    "request": json.loads(req.to_json()),
                    "decision": json.loads(dec.to_json()),
                })
            self._outcomes[req.request_id] = outcome
            self._pending.pop(req.request_id, None)
        # audit.log 是投影；失败不改变审批事实。S3：同一审计单源落
        # root/origin/lineage（origin = 本 port 的 session_id）。
        try:
            audited_decision(
                self.work_dir, req.tool_name or "", str(dec.decision or ""),
                summary=req.args_display or req.system_reason or "",
                approver=str(dec.decider or "system"),
                session_id=req.session_id, request_id=req.request_id,
                actor=str(dec.decider or ""),
                root_session_id=str(self._audit.get("root_session_id") or ""),
                lineage=list(self._audit.get("lineage") or ()))
        except Exception as exc:  # noqa: BLE001
            warnings.warn(f"[approval] audit.log 写入失败: {exc}",
                          RuntimeWarning, stacklevel=2)
        return outcome

    def _outcome_from_event(self, request_id: str,
                            status: str) -> ApprovalOutcome:
        for ev in reversed(getattr(self.context, "events", ())):
            if getattr(ev, "kind", "") != "sys_approval":
                continue
            p = ev.payload or {}
            if str(p.get("request_id") or "") != request_id:
                continue
            if str(p.get("status") or "") != status:
                continue
            return ApprovalOutcome(
                request_id=request_id, status=status,
                decision=str(p.get("decision") or ""),
                decider=str(p.get("decider") or ""),
                note="", decided_ts=float(p.get("decided_ts") or 0))
        raise ApprovalTerminalError(
            f"审批 {request_id} 的 EventLog 缺少 {status} 终态")

    # ---- scope lifecycle ---------------------------------------------
    def list_pending(self) -> list[ApprovalRequest]:
        with self._lock:
            return list(self._pending.values())

    def get_pending(self, request_id: str) -> ApprovalRequest | None:
        """按 request_id 读取本 scope 的 local pending（API 合并/作答用）。"""
        with self._lock:
            return self._pending.get(str(request_id or ""))

    def resolve_request(self, request_id: str, decision: str, *,
                        decider: str = "api"):
        """API local 作答：request_id → ticket → 唯一 terminal 写者。

        不经过总线；仍复用同一个 `resolve()`（首答幂等/EventLog/audit 单源）。
        """
        req = self.get_pending(request_id)
        if req is None:
            raise ApprovalTerminalError(
                f"审批 {request_id} 不在本 scope 的 local pending 中")
        return self.resolve(_ticket_for(req), decision, decider=decider)

    def cancel_pending(self, *, decider: str = "turn_cancel") -> int:
        """取消本 scope 的全部未决审批（取消/停机路径；已有首答用首答）。

        `resolve`（及若请求已发布到总线则先 `bus.decide(CANCELLED)` 唤醒
        总线等待方）走唯一 terminal 写者；返回本 scope 收口的 pending 数。
        """
        with self._lock:
            timers = list(self._timers.values())
            self._timers.clear()
            items = list(self._pending.values())
        for timer in timers:
            timer.cancel()
        count = 0
        for req in items:
            try:
                dec = self.bus.get_decision(req.request_id)
                if dec is None:
                    # 只有经 CLI/bus 发布过的请求才需要 settle transport；
                    # 本地 TTY 的 port request 不经过 bus（无第二份 pending）。
                    if self.bus.get(req.request_id) is not None:
                        self.bus.decide(req.request_id, CANCELLED,
                                        decider=decider)
                    self.resolve(_ticket_for(req), CANCELLED,
                                 decider=decider)
                else:
                    self.resolve(_ticket_for(req), dec.decision,
                                 decider=dec.decider or decider)
                count += 1
            except Exception as exc:  # noqa: BLE001
                warnings.warn(
                    f"[approval] {decider} 终态失败（{req.request_id}）: {exc}",
                    RuntimeWarning, stacklevel=2)
        return count

    def close(self) -> None:
        """scope close：只取消本 scope pending；已有首答用首答。"""
        self.cancel_pending(decider="scope_close")

    # ---- outbox -------------------------------------------------------
    def _outbox_path(self) -> Path:
        sid = "".join(c if (c.isalnum() or c in "-_") else "_"
                      for c in (self.session_id or "_nosession"))
        p = self.bus.outbox_dir / f"{sid}.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        return p

    def _append_outbox(self, record: dict) -> None:
        p = self._outbox_path()
        with p.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False,
                                sort_keys=True) + "\n")
            fh.flush()
            os.fsync(fh.fileno())

    def _drain_outbox(self) -> None:
        if self.context is None:
            return
        p = self._outbox_path()
        if not p.is_file():
            return
        rows = []
        for line in p.read_text(encoding="utf-8").splitlines():
            try:
                rows.append(json.loads(line))
            except Exception:  # noqa: BLE001
                continue
        keep = []
        for row in rows:
            try:
                req = ApprovalRequest.from_json(json.dumps(row["request"]))
                raw_dec = row.get("decision")
                if raw_dec is None:
                    if self._has_event(req.request_id, "requested"):
                        continue
                    self.context.append_control("sys_approval", {
                        **self._payload(req), "status": "requested",
                    }, critical=True)
                    self.context.ensure_action_barriers("tool_dispatch")
                else:
                    dec = ApprovalDecision.from_json(json.dumps(raw_dec))
                    status = _status(dec.decision)
                    if self._has_event(req.request_id, status):
                        continue
                    # outbox 是 transport：若 requested 尚未进 EventLog，
                    # 先补 requested，保证 requested/terminal 不孤立。
                    if not self._has_event(req.request_id, "requested"):
                        self.context.append_control("sys_approval", {
                            **self._payload(req), "status": "requested",
                        }, critical=True)
                        self.context.ensure_action_barriers("tool_dispatch")
                    self.context.append_control("sys_approval", {
                        **self._payload(req), "status": status,
                        "decider": str(dec.decider or "system"),
                        "decision": str(dec.decision or ""),
                        "decided_ts": float(dec.decided_at or 0),
                    }, critical=True)
                    self.context.ensure_action_barriers("tool_dispatch")
            except Exception:  # noqa: BLE001
                keep.append(row)
        if keep:
            tmp = p.with_name("." + p.name + ".tmp")
            tmp.write_text("".join(json.dumps(r, ensure_ascii=False,
                                              sort_keys=True) + "\n"
                                   for r in keep), encoding="utf-8")
            replace_with_retry(tmp, p)
        else:
            p.unlink(missing_ok=True)

    def _has_event(self, request_id: str, status: str) -> bool:
        for ev in getattr(self.context, "events", ()):
            if getattr(ev, "kind", "") != "sys_approval":
                continue
            p = ev.payload or {}
            if (str(p.get("request_id") or "") == request_id
                    and str(p.get("status") or "") == status):
                return True
        return False

    def _consume_outbox(self, request_id: str, status: str) -> None:
        p = self._outbox_path()
        if not p.is_file():
            return
        keep = []
        for line in p.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
                r = row.get("request") or {}
                d = row.get("decision") or {}
                if (str(r.get("request_id") or "") == request_id
                        and (_status(str(d.get("decision") or "")) == status
                             or not d)):
                    continue
            except Exception:  # noqa: BLE001
                pass
            keep.append(line)
        if keep:
            p.write_text("\n".join(keep) + "\n", encoding="utf-8")
        else:
            p.unlink(missing_ok=True)

    def _append_request_event(self, req: ApprovalRequest) -> None:
        self.context.append_control("sys_approval", {
            **self._payload(req), "status": "requested",
        }, critical=True)
        self.context.ensure_action_barriers("tool_dispatch")


def _request_payload(req: ApprovalRequest) -> dict:
    return {
        "session_id": req.session_id,
        "request_id": req.request_id,
        "call_id": req.call_id,
        "tool_name": req.tool_name,
        "args_hash": req.args_hash,
        "requester": req.requester,
        "reason": req.system_reason or "",
        "kind": req.kind,
    }


def _now() -> float:
    import time
    return time.time()


__all__ = ["ScopedApprovalPending", "ApprovalTerminalError"]
