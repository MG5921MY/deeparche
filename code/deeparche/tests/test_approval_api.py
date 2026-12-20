#!/usr/bin/env python3
"""审批统一契约 / 注册点 / 跨进程总线测试（T3-P1——2026-10-10）。

覆盖（判据对应用户质量要求：路径单一 / 语义一致 / 首答生效 / 失败可见）：
- 契约往返：`ApprovalRequest` / `ApprovalDecision` 的 JSON 保真（未知字段忽略）；
- 枚举单一：非法 decision 构造即 `ValueError`（**含 timeout**——消除既有漂移）；
- 注册表：优先级链式（高优先先问、返回 None 回退）、单方异常不崩链、**全不接 ⇒
  安全默认 deny**（绝不静默放行）、register/unregister/list；
- 总线：publish→decide→wait 往返；**首答生效**（二次投递 False，不覆盖）；
  超时 → 枚举内 `timeout` + **审计落盘**；`gc` 后待批目录只剩"进行中"；
  `list_pending`/`get` 供命令式展示。

运行：python tests/test_approval_api.py
"""

import json
import os
import sys
import time

code_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, code_dir)
from deeparche.tests._test_bootstrap import (  # noqa: E402
    assert_raises, scratch_path, setup_stdout,
)

from deeparche.product.orch.approval_api import (  # noqa: E402
    APPROVE, DECISIONS, DENY, KIND_COMMAND, KIND_TOOL, TIMEOUT,
    ApprovalDecision, ApprovalRegistry, ApprovalRequest, FileApprovalBus,
)


def _ws() -> str:
    return scratch_path("t3_approval_")


def _req(**kw) -> ApprovalRequest:
    base = dict(request_id=ApprovalRequest.new_id(), kind=KIND_TOOL,
                tool_name="shell_execute", created_at=time.time(),
                args_display='{"command": "echo hi"}',
                risk="medium", system_reason="需要审批")
    base.update(kw)
    return ApprovalRequest(**base)


def test_contract_roundtrip_and_enum():
    """契约往返保真 + 非法决策构造即拒（含 timeout 在枚举内）。"""
    req = _req(session_id="s1", work_dir=r"C:\ws", timeout_s=12.5,
               default_on_timeout=DENY)
    back = ApprovalRequest.from_json(req.to_json())
    assert back == req, (back, req)
    assert TIMEOUT in DECISIONS and set(DECISIONS) == {
        "approve", "deny", "remember", "timeout", "cancelled"}
    # 未知字段忽略（向前兼容：新版本写的文件被旧版本读）
    import json
    raw = json.loads(req.to_json())
    raw["unknown_future_field"] = 1
    assert ApprovalRequest.from_json(json.dumps(raw)) == req
    for bad in ("ALLOW", "yes", "", None):
        with assert_raises(ValueError):
            ApprovalDecision(request_id="r", decision=bad)  # type: ignore[arg-type]
    dec = ApprovalDecision(request_id="r", decision=APPROVE,
                           decider="command:x", note="ok")
    assert ApprovalDecision.from_json(dec.to_json()) == dec
    print("✅ 契约往返（JSON 保真 + 未知字段忽略）+ 决策枚举（非法即拒，含 timeout）")


def test_registry_chain_and_safe_default():
    """优先级链式 + 单方异常不崩链 + 全不接 ⇒ 安全默认 deny。"""
    reg = ApprovalRegistry()

    class P:
        def __init__(self, name, ret, prio_holder=None, boom=False):
            self.name = name
            self.ret = ret
            self.boom = boom
            self.calls = []

        def present(self, req):
            self.calls.append(req.request_id)
            if self.boom:
                raise RuntimeError("presenter down")
            return self.ret

    low = P("low", ApprovalDecision(request_id="x", decision=APPROVE,
                                    decider="low"))
    high = P("high", None)                      # 高优先但"本次不接"⇒ 应回退
    boom = P("boom", None, boom=True)
    reg.register("low", low, priority=1)
    reg.register("high", high, priority=9)
    reg.register("boom", boom, priority=5)
    req = _req()
    got = reg.resolve(req)
    assert got.decision == APPROVE and got.decider == "low", got
    assert high.calls == [req.request_id], "高优先应先被问到"
    assert boom.calls == [req.request_id], "异常方不应阻断后续"
    assert reg.list()[0][0] == "high", reg.list()
    assert reg.unregister("high") is True and reg.unregister("high") is False
    empty = ApprovalRegistry().resolve(req)
    assert empty.decision == DENY and empty.decider == "none", empty
    print("✅ 注册表（优先级链式 / None 回退 / 异常不崩链 / 全不接＝安全默认 deny）")


def test_bus_roundtrip_first_answer_wins_and_timeout_and_gc():
    """总线：往返 / 首答生效 / 超时+审计 / GC / 命令式查询面。"""
    wd = _ws()
    bus = FileApprovalBus(wd, poll_fast_s=0.005, poll_slow_s=0.02)
    req = _req()
    bus.publish(req)
    assert [r.request_id for r in bus.list_pending()] == [req.request_id]
    assert bus.get(req.request_id) == req
    assert bus.decide(req.request_id, APPROVE, decider="command:agent2") is True
    assert bus.decide(req.request_id, DENY, decider="command:late") is False, \
        "首答生效——后写者必须失败（绝不覆盖）"
    dec = bus.wait(req)
    assert dec.decision == APPROVE and dec.decider == "command:agent2", dec
    audit = bus.audit_dir / f"{req.request_id}.jsonl"
    assert audit.is_file(), "已决应写审计"
    assert bus.gc() >= 1, "GC 应清理已决项"
    assert bus.list_pending() == [], bus.list_pending()

    req2 = _req(timeout_s=0.3)
    bus.publish(req2)
    t0 = time.time()
    dec2 = bus.wait(req2)
    assert dec2.decision == TIMEOUT, dec2
    assert dec2.decider == "none"
    assert 0.2 < (time.time() - t0) < 5.0, "超时应按 timeout_s 触发"
    assert (bus.audit_dir / f"{req2.request_id}.jsonl").is_file(), "超时也要审计"
    assert not (bus.decisions_dir / f"{req2.request_id}.json").exists(), \
        "超时不写 decisions（未决与已决分离）"
    print("✅ 总线（往返 / 首答生效 / 超时枚举+审计 / GC / 待批查询面）")


def test_no_pollution_in_cwd():
    """落点单一：总线只在 `<work_dir>/.deeparche/approvals/` 下建目录（不落 cwd）。"""
    wd = _ws()
    cwd_files = set(os.listdir(os.getcwd()))
    bus = FileApprovalBus(wd)
    req = _req()
    bus.publish(req)
    bus.decide(req.request_id, DENY, decider="command:x")
    bus.wait(req)
    bus.gc()
    assert set(os.listdir(os.getcwd())) == cwd_files, "总线不得在 cwd 留任何条目"
    assert (bus.root / "audit").is_dir(), "审计目录应在 approvals/ 下"
    print("✅ 落点单一（仅 <work_dir>/.deeparche/approvals/，cwd 零新条目）")


def test_command_face_pending_and_decide():
    """命令式展示面：`/pending` 列出待批、`/decide` 作答（首答生效 + 可见错误）。"""
    import types
    from deeparche.product.orch.approval_command import cmd_decide, cmd_pending

    wd = _ws()
    bus = FileApprovalBus(wd)
    req = _req(work_dir=wd)
    bus.publish(req)
    out: list[str] = []
    ctx = types.SimpleNamespace(work_dir=wd, emit=lambda t, *a: out.append(t))
    cmd_pending(ctx, "")
    joined = "\n".join(out)
    assert req.request_id in joined and "shell_execute" in joined, joined
    out.clear()
    cmd_pending(ctx, "--ids")
    assert out == [req.request_id], out
    out.clear()
    cmd_decide(ctx, f"{req.request_id} 允许")
    assert any("已受理" in t for t in out), out
    assert bus.decide(req.request_id, DENY, decider="late") is False, "首答应已生效"
    out.clear()
    cmd_decide(ctx, "apr-nonexistent allow")
    assert any("未找到" in t for t in out), out
    out.clear()
    cmd_decide(ctx, "apr-x 随便")
    assert any("未知作答" in t for t in out), out
    print("✅ 命令面（/pending 列表 / /decide 首答生效 / 未知 id 与未知作答均可见）")


def test_pending_excludes_settled_requests():
    """`/pending` 语义：**只列未决**——已决 / 已超时（落审计）都不算待批。

    实测缺口（2026-10-10 用户反馈）：已受理的 ask 仍长期留在待批列表（归档只在
    "发布新 ask"时顺带做）⇒ 看起来像"要重启才刷新"。读侧须**每次读都正确**
    （`/pending` 本就每次读盘 ⇒ 天然热更新，不涉及重启）。
    """
    wd = _ws()
    bus = FileApprovalBus(wd)
    bus.publish(_req(request_id="apr-open", work_dir=wd))
    bus.publish(_req(request_id="apr-decided", work_dir=wd))
    bus.publish(_req(request_id="apr-timeout", work_dir=wd))
    assert {r.request_id for r in bus.list_pending()} == \
        {"apr-open", "apr-decided", "apr-timeout"}, "初始三条都应算待批"

    # ① 已决（decision 文件存在）② 已超时终态（审计落 timeout——与 wait() 同入口）
    assert bus.decide("apr-decided", APPROVE, decider="agent:x") is True
    bus._audit(_req(request_id="apr-timeout", work_dir=wd),      # noqa: SLF001
               ApprovalDecision(request_id="apr-timeout", decision=TIMEOUT,
                                decider="none", note="超时"))
    pend = {r.request_id for r in bus.list_pending()}
    assert pend == {"apr-open"}, f"已决/已超时不得算待批：{pend}"
    assert bus.is_settled("apr-open") is False
    assert bus.is_settled("apr-decided") is True
    assert bus.is_settled("apr-timeout") is True

    # 归档判据（2026-10-17 **收窄**）：只归档"**等待方已处理完**"的——`audit/`
    # 存在即 `wait` 已读到决策并落审（`_audit` 是唯一写者）。
    # `apr-decided` 虽已答，但**等待方可能还没轮询到**——归档它会删掉等待方还没
    # 读到的决策 ⇒ 等待方一直等 ⇒ 超时被**误判为拒绝**（实测竞态，见
    # `FileApprovalBus.gc` 的说明）。故它**留在 requests/**（`list_pending` 用
    # `is_settled` 把它排除在"待批"之外——读侧语义不变）。
    assert bus.gc() == 1, "只应归档已落审的那条（未读的不得删）"
    assert {p.stem for p in bus.requests_dir.glob("*.json")} == \
        {"apr-open", "apr-decided"}, "已答但等待方未读的**不得**被归档"
    assert (bus.audit_dir / "apr-timeout.jsonl").is_file(), "审计原文必须保留"
    print("✅ /pending 只列未决（已决/已超时被过滤；gc 只归档已落审；审计原文保留）")


def test_bus_presenter_cross_actor():
    """BusPresenter：present 阻塞等决策，**另一个主体**作答后立即返回。"""
    import threading
    from deeparche.product.orch.approval_command import BusPresenter

    wd = _ws()
    req = _req(work_dir=wd, timeout_s=10)
    got: list = []

    def _present() -> None:
        got.append(BusPresenter().present(req))

    th = threading.Thread(target=_present, daemon=True)
    th.start()
    deadline = time.time() + 10
    while time.time() < deadline and not FileApprovalBus(wd).get(req.request_id):
        time.sleep(0.02)
    assert FileApprovalBus(wd).get(req.request_id) is not None, "present 应已发布请求"
    assert FileApprovalBus(wd).decide(req.request_id, APPROVE,
                                      decider="command:other-agent") is True
    th.join(timeout=10)
    assert got and got[0].decision == APPROVE, got
    assert got[0].decider == "command:other-agent", got[0]
    print("✅ BusPresenter 跨主体（另一主体经命令作答 → present 立即返回该决策）")


def test_pending_detail_by_id():
    """`/pending <id>`：单条详情（工具/申请方/参数/等待时长）+ 未找到可见提示。

    子菜单补齐（2026-10-17）：id 位与 `cmd_decide` 判"该 id 是否存在"**同一数据面**
    （`bus.get`——不另建查询）；**无参列表行为不变**（见
    `test_command_face_pending_and_decide`）。
    """
    import types
    from deeparche.product.orch.approval_command import cmd_pending

    wd = _ws()
    bus = FileApprovalBus(wd)
    req = _req(request_id="apr-detail-1", work_dir=wd, requester="agent:child")
    bus.publish(req)
    out: list[str] = []
    ctx = types.SimpleNamespace(work_dir=wd, emit=lambda t, *a: out.append(t))

    cmd_pending(ctx, req.request_id)
    text = "\n".join(out)
    for value in (req.request_id, req.tool_name, "agent:child", req.args_display):
        assert value in text, f"/pending <id> 详情缺 {value!r}：{text}"
    assert "s前" in text, f"详情应含等待时长：{text}"
    assert "待批审批 1 条" not in text, f"详情模式不应打列表头部：{text}"

    out.clear()
    cmd_pending(ctx, "apr-nonexistent")
    text = "\n".join(out)
    assert "未找到" in text and "apr-nonexistent" in text, text
    print("✅ /pending <id>（单条详情 + 等待时长 + 未找到可见提示）")


def test_pending_session_scope_and_decision_join():
    """M1.2：pending 按 session 隔离；decision/audit 带 session_id。"""
    wd = _ws()
    bus = FileApprovalBus(wd, poll_fast_s=0.005, poll_slow_s=0.02)
    a = _req(session_id="s1")
    b = _req(session_id="s2")
    bus.publish(a); bus.publish(b)
    assert [r.request_id for r in bus.list_pending(session_id="s1")] == [a.request_id]
    assert [r.request_id for r in bus.list_pending(session_id="s2")] == [b.request_id]
    assert bus.decide(a.request_id, APPROVE, decider="user") is True
    dec = bus.wait(a)
    assert dec.session_id == "s1", dec
    audit = bus.audit_dir / f"{a.request_id}.jsonl"
    assert '"session_id": "s1"' in audit.read_text(encoding="utf-8")
    print("✅ pending/decision/audit 按 session 隔离并可 join")

def test_scope_pending_close_cancelled_outbox_drain():
    """M1.2c：port request→close cancelled；无 context outbox 幂等 drain。"""
    from deeparche.core.context import ContextManager
    from deeparche.product.orch.approval_pending import ScopedApprovalPending

    wd = _ws()
    bus = FileApprovalBus(wd)
    svc = ScopedApprovalPending(session_id="s1", work_dir=wd, context=None,
                                bus=bus)
    ticket = svc.request(
        session_id="s1", call_id="call-1", tool_name="shell_execute",
        args={"command": "echo hi"}, requester="main", reason="test",
        kind="tool")
    assert [r.request_id for r in svc.list_pending()] == [ticket.request_id]
    svc.close()
    assert svc.list_pending() == []
    assert bus.list_pending(session_id="s1") == []

    ctx = ContextManager("SYS")
    ctx.ensure_epoch("SYS", [])
    svc2 = ScopedApprovalPending(session_id="s1", work_dir=wd, context=ctx,
                                 bus=bus)
    svc2._drain_outbox()
    apr = [e for e in ctx.events if e.kind == "sys_approval"]
    assert [e.payload.get("status") for e in apr] == ["requested", "cancelled"]
    assert all(e.payload.get("request_id") == ticket.request_id for e in apr)
    assert all(e.payload.get("args_hash") == ticket.args_hash for e in apr)
    # 再 drain 不重复
    svc2._drain_outbox()
    assert len([e for e in ctx.events if e.kind == "sys_approval"]) == 2
    print("✅ port request→close cancelled；outbox 幂等 drain")

def test_port_single_terminal_idempotent_and_statuses():
    """M1.2c：port.resolve 唯一终态；四状态保真；重复 resolve 不追加。"""
    from deeparche.core.context import ContextManager
    from deeparche.product.orch.approval_pending import ScopedApprovalPending

    wd = _ws()
    ctx = ContextManager("SYS")
    ctx.ensure_epoch("SYS", [])
    svc = ScopedApprovalPending(session_id="s1", work_dir=wd, context=ctx)
    cases = (("approve", "approved"), ("deny", "denied"),
             ("timeout", "timeout"), ("cancelled", "cancelled"))
    tickets = []
    for i, (decision, want) in enumerate(cases):
        ticket = svc.request(
            session_id="s1", call_id=f"c{i}", tool_name="shell_execute",
            args={"command": f"echo {i}"}, requester="main",
            reason="test", kind="tool")
        tickets.append(ticket)
        out = svc.resolve(ticket, decision, decider="user")
        assert out.status == want, (decision, out)
        again = svc.resolve(ticket, "deny", decider="late")
        assert again == out, "重复 resolve 必须返回首个终态"
        rows = [e for e in ctx.events if e.kind == "sys_approval"
                and e.payload.get("request_id") == ticket.request_id]
        assert [r.payload["status"] for r in rows] == ["requested", want]
    svc.close()
    assert svc.list_pending() == []
    assert len([e for e in ctx.events if e.kind == "sys_approval"]) == 8
    print("✅ port 单一终态幂等；approve/deny/timeout/cancelled 保真")



def test_new_service_cancels_orphan_bus_pending():
    """P6.2：同 session 新 service 接管时旧 bus pending 必须 cancelled。"""
    from deeparche.core.context import ContextManager
    from deeparche.product.orch.approval_pending import ScopedApprovalPending

    wd = _ws()
    bus = FileApprovalBus(wd)
    ctx = ContextManager("SYS")
    ctx.ensure_epoch("SYS", [])
    old = ScopedApprovalPending(session_id="s1", work_dir=wd,
                                context=ctx, bus=bus)
    ticket = old.request(
        session_id="s1", call_id="c1", tool_name="shell_execute",
        args={"command": "echo hi"}, requester="main", reason="x",
        kind="tool")
    bus.publish(old._pending[ticket.request_id])
    assert [r.request_id for r in bus.list_pending(session_id="s1")] == [
        ticket.request_id]
    new = ScopedApprovalPending(session_id="s1", work_dir=wd,
                                context=ctx, bus=bus)
    assert bus.list_pending(session_id="s1") == []
    rows = [e for e in ctx.events if e.kind == "sys_approval"
            and e.payload.get("request_id") == ticket.request_id]
    assert [e.payload["status"] for e in rows] == ["requested", "cancelled"]
    assert new.list_pending() == []
    old.close()
    print("✅ 新 service 接管：旧 bus pending → cancelled，无重复 pending")
def test_product_api_approval_bridge_agent_and_remember():
    """API 桥：agent 同源/跨主体、命令 remember、attachment 权限。"""
    from deeparche.product.api import Attachment, ProductRuntime, SessionRef
    from deeparche.product.api.runtime import WorkspaceAssembler
    from deeparche.product.orch.approval_pending import ScopedApprovalPending

    wd = _ws()
    rt = object.__new__(ProductRuntime)
    rt.work_dir = wd
    rt._session_id_override = "s1"
    rt._attachments = {}
    rt._controller_attachment_id = None
    rt._services = (WorkspaceAssembler(rt),)
    att = Attachment("att-test", SessionRef(wd, "s1", 1), "controller",
                     "lease-test", 0)
    rt._attachments[att.attachment_id] = att
    rt._controller_attachment_id = att.attachment_id
    bus = FileApprovalBus(wd)
    service = ScopedApprovalPending(session_id="s1", work_dir=wd,
                                    context=None, bus=bus)
    rt._approval_service = service

    def _publish(*, kind=KIND_TOOL, requester="main"):
        ticket = service.request(
            session_id="s1", call_id=f"api-{requester}", tool_name="shell_execute",
            args={"command": "echo hi"}, requester=requester,
            reason="需要审批", kind=kind, timeout_s=None)
        req = service.get_pending(ticket.request_id)
        assert req is not None
        bus.publish(req)
        return req

    req_a = _publish(requester="agent:a")
    assert [r["request_id"]
            for r in rt.approvals(att.attachment_id)["items"]] == [
        req_a.request_id]
    assert rt.approvals(
        att.attachment_id)["items"][0]["presenter"] == "bus"

    denied = rt.decide_approval(
        att.attachment_id, req_a.request_id, "allow", agent_id="a")
    assert denied["accepted"] is False and "同源" in denied["reason"], denied
    assert denied["decider"] == "agent:a"

    allowed = rt.decide_approval(
        att.attachment_id, req_a.request_id, "allow", agent_id="b")
    assert allowed["accepted"] is True and allowed["decider"] == "agent:b", allowed
    assert bus.get_decision(req_a.request_id).decision == APPROVE

    req_cmd = _publish(kind=KIND_COMMAND)
    rejected = rt.decide_approval(
        att.attachment_id, req_cmd.request_id, "remember")
    assert rejected["accepted"] is False and "remember" in rejected["reason"], rejected
    accepted = rt.decide_approval(
        att.attachment_id, req_cmd.request_id, "allow")
    assert accepted["accepted"] is True and accepted["decision"] == APPROVE, accepted

    # timeout/cancel 也走同一个 service._terminal；首答保持不变。
    ticket_timeout = service.request(
        session_id="s1", call_id="timeout-1", tool_name="shell_execute",
        args={"command": "echo timeout"}, requester="main",
        reason="超时探针", kind=KIND_TOOL)
    out_timeout = service.resolve(ticket_timeout, TIMEOUT)
    assert out_timeout.status == TIMEOUT
    assert service.resolve(ticket_timeout, "allow").status == TIMEOUT
    ticket_cancel = service.request(
        session_id="s1", call_id="cancel-1", tool_name="shell_execute",
        args={"command": "echo cancel"}, requester="main",
        reason="取消探针", kind=KIND_TOOL)
    out_cancel = service.resolve(ticket_cancel, "cancelled")
    assert out_cancel.status == "cancelled"

    # outbox 与 audit 均由同一个 ScopedApprovalPending 写；bus 不写业务审计。
    outbox = service._outbox_path()
    assert outbox.is_file(), outbox
    rows = [json.loads(line) for line in outbox.read_text(
        encoding="utf-8").splitlines() if line.strip()]
    seen_ids = {str((row.get("request") or {}).get("request_id") or "")
                for row in rows}
    assert {req_a.request_id, req_cmd.request_id, ticket_timeout.request_id,
            ticket_cancel.request_id} <= seen_ids, seen_ids
    from deeparche.product.orch.approval import audit_path
    audit_lines = [ln for ln in audit_path(wd).read_text(
        encoding="utf-8").splitlines()
        if any(rid in ln for rid in (req_a.request_id, req_cmd.request_id,
                                     ticket_timeout.request_id,
                                     ticket_cancel.request_id))]
    assert len(audit_lines) == 4, audit_lines
    assert rt.approvals(att.attachment_id)["items"] == []
    print("✅ API approval：同源拒绝 / 跨 agent / 命令 remember / attachment")


def test_tree_broker_single_pending_dual_view_exactly_once():
    """S3：ApprovalBroker 单 pending + ScopedApprovalPending 双视图对齐；
    root 一次 decision/port 一次 terminal；兄弟不可见；cancel 收口子树。"""
    from types import SimpleNamespace

    from deeparche.core.context import ContextManager
    from deeparche.orch.subagent_approval import ApprovalBroker
    from deeparche.product.orch.approval_pending import ScopedApprovalPending

    wd = _ws()
    root_ctx = ContextManager("ROOT")
    root_ctx.ensure_epoch("ROOT", [])
    child_ctx = ContextManager("CHILD")
    child_ctx.ensure_epoch("CHILD", [])

    def _mgr(sid, *, root="root", lineage=()):
        return SimpleNamespace(_deps=SimpleNamespace(
            session_id=sid, parent_session_id=sid, root_session_id=root,
            lineage=tuple(lineage)))

    root_m = _mgr("root")
    parent_m = _mgr("parent", lineage=("root",))
    sibling_m = _mgr("sibling", lineage=("root",))

    child_port = ScopedApprovalPending(
        session_id="child-2", work_dir=wd, context=child_ctx,
        parent_session_id="parent", scope_id="child-2",
        root_session_id="root", lineage=("root", "parent"))
    ticket = child_port.request(
        session_id="child-2", call_id="c1", tool_name="shell_execute",
        args={"command": "echo hi"}, requester="subagent:child-2",
        reason="需要审批", kind="tool")
    broker = ApprovalBroker(root_session_id="root")
    ev = SimpleNamespace(request_id=ticket.request_id, tool_name="shell_execute")
    entry = broker.register(manager=parent_m, event=ev,
                            subagent_id="child-2", type_name="all",
                            source="subagent:child-2", port=child_port,
                            request_id=ticket.request_id)

    # 双视图对齐：port pending == broker 单条 pending
    assert [r.request_id for r in child_port.list_pending()] == [
        ticket.request_id]
    assert [e.request_id for e in broker.pending_entries(root_m)] == [
        ticket.request_id]
    assert [e.request_id for e in broker.pending_entries(parent_m)] == [
        ticket.request_id]
    assert broker.pending_entries(sibling_m) == [], "兄弟 pending 不可见"
    assert entry.origin_session_id == "child-2"
    assert entry.root_session_id == "root"
    assert entry.lineage == ("root", "parent")

    # root 一次 decision → origin port 一次 terminal（exactly-once）
    assert broker.resolve(ticket.request_id, "approve", decider="user") is True
    assert broker.resolve(ticket.request_id, "deny", decider="late") is False
    assert child_port.list_pending() == []
    assert broker.pending_entries(root_m) == []
    rows = [e for e in child_ctx.events if e.kind == "sys_approval"
            and e.payload.get("request_id") == ticket.request_id]
    assert [e.payload["status"] for e in rows] == ["requested", "approved"]
    assert rows[0].payload.get("root_session_id") == "root"
    assert rows[0].payload.get("origin_session_id") == "child-2"
    assert list(rows[0].payload.get("lineage") or ()) == ["root", "parent"]

    # cancel 子树：只收口 origin=child-3 的 pending
    ticket2 = child_port.request(
        session_id="child-3", call_id="c2", tool_name="shell_execute",
        args={"command": "echo x"}, requester="subagent:child-3",
        reason="需要审批", kind="tool")
    ev2 = SimpleNamespace(request_id=ticket2.request_id,
                          tool_name="shell_execute")
    broker.register(manager=parent_m, event=ev2, subagent_id="child-3",
                    type_name="all", source="subagent:child-3",
                    port=child_port, request_id=ticket2.request_id)
    assert broker.cancel_scope("parent", reason="cancelled") == 1
    assert child_port.list_pending() == []
    rows2 = [e for e in child_ctx.events if e.kind == "sys_approval"
             and e.payload.get("request_id") == ticket2.request_id]
    assert [e.payload["status"] for e in rows2] == ["requested", "cancelled"]
    print("✅ S3 broker：单 pending / 双视图 / 兄弟不可见 / 单终态 / 子树 cancel")


if __name__ == "__main__":
    setup_stdout()
    tests = [
        test_contract_roundtrip_and_enum,
        test_registry_chain_and_safe_default,
        test_bus_roundtrip_first_answer_wins_and_timeout_and_gc,
        test_no_pollution_in_cwd,
        test_command_face_pending_and_decide,
        test_pending_detail_by_id,
        test_pending_excludes_settled_requests,
        test_bus_presenter_cross_actor,
        test_pending_session_scope_and_decision_join,
        test_scope_pending_close_cancelled_outbox_drain,
        test_port_single_terminal_idempotent_and_statuses,
        test_new_service_cancels_orphan_bus_pending,
        test_product_api_approval_bridge_agent_and_remember,
        test_tree_broker_single_pending_dual_view_exactly_once,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    print()
    if failed:
        print(f"approval_api 测试失败 ❌（{len(tests) - failed}/{len(tests)} 通过）")
        sys.exit(1)
    print(f"approval_api 测试全部通过 ✅（{len(tests)} 项）")
