#!/usr/bin/env python3
"""approval_relay 测试（T3-P2——跨 agent / 跨会话审批，2026-10-10）。

被测主体：`product/orch/approval_relay.py` 的四个契约面 +
`product/cli/approval_ui.py::_bus_approve` 的**决策方身份贯通审计**。

为什么必须有这些断言（P2 的验收点）
------------------------------------
T3-P1 已把"非 TTY 的 ask 上浮 + 外部主体作答"打通（`test_approval_cli_bus.py`）。
P2 要的是**跨 agent 语义**，三条都不能只靠端到端观察：

1. **作答必须可归属**：agent 作答落 `decider="agent:<id>"`，且 audit.log 里
   `审批人` 字段跟着决策方走——否则"跨 agent 审批"与"人在键盘上敲命令"
   在审计里长得一样，"谁批的"不可查。
2. **同源禁止在两侧都可达**：展示侧（`AgentRelayPresenter` 不接自己的 ask ⇒
   注册表链式回退 ⇒ 安全默认 deny，**绝不静默放行**）与作答侧
   （`decide_as_agent` 给出**可见原因**而非静默 False）。
3. **注册点是真注册点**：注册了展示方就走注册方；**一个都没注册**时缺省语义
   必须是"总线同步桥"（发布 + 等外部主体），而不是注册表的"全不接 ⇒ deny"——
   后者会把 CLI 非 TTY 路径从"等人答"悄悄降级成"立即拒绝"（语义回归）。

运行：python tests/test_approval_relay.py
"""

import io
import os
import sys
import threading
import time

code_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, code_dir)
from deeparche.tests._test_bootstrap import scratch_path, setup_stdout  # noqa: E402

from deeparche.core.call_grant import canonical_args_hash                 # noqa: E402
from deeparche.product.orch.approval import audit_path                    # noqa: E402
from deeparche.product.orch.approval_api import (                         # noqa: E402
    APPROVE, DENY, KIND_TOOL, REGISTRY, TIMEOUT, ApprovalDecision,
    ApprovalRequest, FileApprovalBus,
)
from deeparche.product.orch.approval_relay import (                       # noqa: E402
    AgentRelayPresenter, agent_decider, answer_word, audit_approver_for,
    decide_as_agent, pending_for_agent, resolve_decision,
)


def _ws() -> str:
    return scratch_path("t3p2relay_")


def _req(wd: str, rid: str = "apr-t3p2-1", *, requester: str = "main",
         tool: str = "shell_execute", timeout_s: float | None = 10.0
         ) -> ApprovalRequest:
    return ApprovalRequest(
        request_id=rid, kind=KIND_TOOL, tool_name=tool, created_at=time.time(),
        args_display='{"command": "echo hi"}', args_raw="", risk="执行代码",
        system_reason="未放行 → ask", requester=requester, session_id="s-1",
        work_dir=wd, timeout_s=timeout_s, default_on_timeout=DENY)


def _answer_when_published(wd: str, *, word: str, agent_id: str,
                           deadline_s: float = 10.0) -> None:
    """扮演**另一个 agent**：看到待批即以自身身份作答（跨进程语义在单进程内
    等价模拟——双方只经**文件总线**通信，不共享内存对象）。

    Windows 并发读/替换下 `list_pending()` / `decide_as_agent()` 可能瞬时
    失败（返回 `(False, reason)` 或抛异常）：在 deadline 内重试直到受理，
    不得因一次瞬时失败静默退出；超时抛出可见失败（测试有有限等待兜底）。
    """
    end = time.time() + deadline_s
    last_reason = "未发现待批请求"
    while time.time() < end:
        try:
            pend = FileApprovalBus(wd).list_pending()
            if pend:
                ok, reason = decide_as_agent(
                    wd, pend[0].request_id, word, agent_id=agent_id)
                if ok:
                    return
                last_reason = reason
        except Exception as exc:                                # noqa: BLE001
            last_reason = f"{type(exc).__name__}: {exc}"
        time.sleep(0.02)
    raise AssertionError(
        f"应答线程在 {deadline_s}s 内未受理（word={word!r}, "
        f"agent_id={agent_id!r}）：{last_reason}")


class _Ctx:
    """最小命令上下文（duck typing——与 CommandContext 的 `work_dir`/`emit` 同面）。"""

    def __init__(self, wd: str) -> None:
        self.work_dir = wd
        self.lines: list[str] = []

    def emit(self, text: str, level: str = "info") -> None:
        self.lines.append(text)

    @property
    def text(self) -> str:
        return "\n".join(self.lines)


def _clean_registry() -> None:
    for name, _prio in REGISTRY.list():
        REGISTRY.unregister(name)


def test_identity_and_word_table_single_source():
    """身份写法与作答词表**单源**（命令面不再自带第二份词表）。"""
    assert agent_decider("reviewer") == "agent:reviewer", agent_decider("reviewer")
    assert agent_decider("agent:x") == "agent:x", "已带前缀不得叠成 agent:agent:x"
    assert agent_decider("  ") == "", "空身份不得编造前缀"
    assert answer_word("允许") == APPROVE and answer_word("approve") == APPROVE
    assert answer_word("reject") == DENY and answer_word("记住") == "remember"
    assert answer_word("maybe") is None, "未知名必须返回 None（不猜）"
    from deeparche.product.orch import approval_command as _ac
    assert not hasattr(_ac, "_WORDS"), \
        "作答词表必须单源（approval_relay.ANSWER_WORDS）——命令面自留一份即漂移起点"
    print("✅ 身份/词表单源（agent_decider + ANSWER_WORDS；命令面无第二份词表）")


def test_relay_presenter_cross_agent_answer():
    """跨 agent 审批成立：present 期间**另一个 agent** 以自身身份作答 ⇒ 原样返回。"""
    wd = _ws()
    req = _req(wd, requester="subagent:sa-1")
    got: list[ApprovalDecision | None] = []
    th = threading.Thread(target=_answer_when_published,
                          args=(wd,), kwargs={"word": "allow",
                                              "agent_id": "relay-reviewer"},
                          daemon=True)
    th.start()
    got.append(AgentRelayPresenter(agent_id="relay-reviewer").present(req))
    th.join(timeout=10)
    dec = got[0]
    assert dec is not None and dec.decision == APPROVE, dec
    assert dec.decider == "agent:relay-reviewer", \
        f"决策必须归属到作答的 agent 身份：{dec.decider}"
    print("✅ 跨 agent 审批（ask → 另一个 agent 以 agent:<id> 身份作答 → 原样返回）")


def test_relay_presenter_refuses_self_approval():
    """同源自审：展示方**不接**（返回 None），注册表链式回退到**安全默认 deny**。"""
    wd = _ws()
    req = _req(wd, rid="apr-self", requester="subagent:sa-1")
    assert AgentRelayPresenter(agent_id="sa-1").present(req) is None, \
        "同一个 agent 不得审自己的 ask（展示侧第一步就该不接）"
    _clean_registry()
    REGISTRY.register("self-relay", AgentRelayPresenter(agent_id="sa-1"))
    try:
        dec = REGISTRY.resolve(req)
    finally:
        _clean_registry()
    assert dec.decision == DENY and dec.decider == "none", \
        f"全部不接 ⇒ 安全默认 deny（绝不静默放行）：{dec}"
    assert not FileApprovalBus(wd).requests_dir.exists() or \
        not FileApprovalBus(wd).list_pending(), \
        "同一 agent 的 ask 若被本人在展示侧拦下，就不该被他自己的展示方发布出去"
    print("✅ 同源自审（展示方不接 → 链式回退 → 安全默认 deny；护栏不在作答前放行）")


def test_decide_as_agent_visible_refusal_and_first_answer_wins():
    """作答侧：成功归身份；同源/未知词/缺身份都返回**可见原因**；首答生效。"""
    wd = _ws()
    rid = "apr-decide-1"
    FileApprovalBus(wd).publish(_req(wd, rid=rid, requester="subagent:sa-9"))
    ok, msg = decide_as_agent(wd, rid, "allow", agent_id="relay-reviewer")
    assert ok and "agent:relay-reviewer" in msg, msg
    dec = ApprovalDecision.from_json(
        (FileApprovalBus(wd).decisions_dir / f"{rid}.json").read_bytes())
    assert dec.decision == APPROVE and dec.decider == "agent:relay-reviewer", dec
    # 首答生效：后到者可见地失败（不覆盖）
    ok2, msg2 = decide_as_agent(wd, rid, "deny", agent_id="other-agent")
    assert not ok2 and "已被更早" in msg2, msg2
    # 同源禁止：请求方自己的 agent 身份 ⇒ 可见拒绝，且**不落决策文件**
    rid2 = "apr-decide-2"
    FileApprovalBus(wd).publish(_req(wd, rid=rid2, requester="subagent:sa-9"))
    ok3, msg3 = decide_as_agent(wd, rid2, "allow", agent_id="sa-9")
    assert not ok3 and "同源禁止" in msg3, msg3
    assert not (FileApprovalBus(wd).decisions_dir / f"{rid2}.json").is_file(), \
        "被拒绝的作答不得留下决策文件（否则等于放行）"
    # 未知词 / 缺身份
    ok4, msg4 = decide_as_agent(wd, rid2, "maybe", agent_id="x")
    assert not ok4 and "未知作答" in msg4, msg4
    ok5, msg5 = decide_as_agent(wd, rid2, "allow", agent_id="")
    assert not ok5 and "身份" in msg5, msg5
    print("✅ agent 作答入口（归身份 / 首答生效 / 同源与未知词均可见拒绝）")


def test_pending_for_agent_excludes_own_requests():
    """待批读侧同样不可达自审：agent 看不到（更批不了）自己发起的 ask。"""
    wd = _ws()
    bus = FileApprovalBus(wd)
    bus.publish(_req(wd, rid="apr-mine", requester="subagent:sa-1"))
    bus.publish(_req(wd, rid="apr-other", requester="main"))
    ids = {r.request_id for r in pending_for_agent(wd, "sa-1")}
    assert ids == {"apr-other"}, f"自己的 ask 不得出现在自己的待批列表：{ids}"
    ids2 = {r.request_id for r in pending_for_agent(wd, "someone-else")}
    assert ids2 == {"apr-mine", "apr-other"}, ids2
    print("✅ 待批读侧（agent 的待批列表剔除自己的 ask——自审在读侧亦不可达）")


def test_resolve_decision_prefers_registered_presenter():
    """注册点：注册了展示方 ⇒ 决策由注册方给出（插件/渠道/其他 agent 的接入面）。"""
    wd = _ws()
    req = _req(wd, rid="apr-reg-1")

    class _Fixed:
        name = "fixed-plugin"

        def present(self, _req):
            return ApprovalDecision(request_id=_req.request_id,
                                    decision=APPROVE,
                                    decider="agent:plugin-x", note="插件作答")

    _clean_registry()
    REGISTRY.register("fixed-plugin", _Fixed(), priority=50)
    try:
        dec = resolve_decision(req)
    finally:
        _clean_registry()
    assert dec.decision == APPROVE and dec.decider == "agent:plugin-x", dec
    print("✅ 注册点优先（注册的展示方接手 ⇒ 决策由它给出，无需改产品代码）")


def test_resolve_decision_falls_back_to_bus_when_nothing_registered():
    """**缺省语义**：无注册展示方 ⇒ 走总线同步桥（发布 + 等外部主体），不是 deny。"""
    wd = _ws()
    req = _req(wd, rid="apr-fb-1", timeout_s=15.0)
    _clean_registry()
    th = threading.Thread(target=_answer_when_published,
                          args=(wd,), kwargs={"word": "allow",
                                              "agent_id": "relay-reviewer"},
                          daemon=True)
    th.start()
    dec = resolve_decision(req)
    th.join(timeout=10)
    assert dec.decision == APPROVE, \
        f"无注册展示方时必须回退总线桥（否则 CLI 非 TTY 从'等人答'退化成'立即拒绝'）：{dec}"
    assert dec.decider == "agent:relay-reviewer", dec.decider
    print("✅ 缺省回退（无注册方 ⇒ 总线同步桥；语义不退化为立即拒绝）")


def test_audit_approver_follows_decider_identity():
    """审计 `审批人` 由决策方身份单源映射（跨 agent 可辨；超时归机制）。"""
    cases = [
        (ApprovalDecision("r", APPROVE, decider="agent:relay-reviewer"),
         "agent:relay-reviewer"),
        (ApprovalDecision("r", APPROVE, decider="command"), "user"),
        (ApprovalDecision("r", DENY, decider="feishu"), "feishu"),
        (ApprovalDecision("r", TIMEOUT, decider="none"), "system"),
        (ApprovalDecision("r", DENY, decider="none"), "system"),
    ]
    for dec, want in cases:
        assert audit_approver_for(dec) == want, (dec, audit_approver_for(dec), want)
    print("✅ 审计身份映射（agent:<id> 原样 / 命令面→user / 超时→system）")


def test_cli_decide_as_agent_records_identity_and_default_unchanged():
    """命令面：`/decide … --as <agent>` 落 `agent:<id>`；不带 `--as` 逐字不变。"""
    from deeparche.product.orch.approval_command import cmd_decide

    wd = _ws()
    ctx = _Ctx(wd)
    bus = FileApprovalBus(wd)
    rid = "apr-cmd-1"
    bus.publish(_req(wd, rid=rid, requester="subagent:sa-1"))
    cmd_decide(ctx, f"{rid} allow --as relay-reviewer")
    dec = ApprovalDecision.from_json(
        (bus.decisions_dir / f"{rid}.json").read_bytes())
    assert dec.decision == APPROVE and dec.decider == "agent:relay-reviewer", (dec, ctx.text)
    assert "agent:relay-reviewer" in ctx.text, ctx.text
    # 回归：不带 --as = 人经命令作答（decider="command"，与 T3-P1 逐字一致）
    rid2 = "apr-cmd-2"
    bus.publish(_req(wd, rid=rid2, requester="main"))
    cmd_decide(ctx, f"{rid2} deny")
    dec2 = ApprovalDecision.from_json(
        (bus.decisions_dir / f"{rid2}.json").read_bytes())
    assert dec2.decision == DENY and dec2.decider == "command", dec2
    # 用法错（--as 缺参）不得作答
    ctx2 = _Ctx(wd)
    cmd_decide(ctx2, f"{rid2} allow --as")
    assert "用法" in ctx2.text, ctx2.text
    print("✅ 命令面 /decide --as（身份入决策；缺省 decider=command 逐字未变）")


def test_cli_bus_approve_audits_decider_identity():
    """端到端（CLI 非 TTY 单源）：跨 agent 作答 ⇒ 审计 `审批人: agent:<id>`。"""
    from deeparche.product.cli import approval_ui as aui

    wd = _ws()
    _clean_registry()
    th = threading.Thread(target=_answer_when_published,
                          args=(wd,), kwargs={"word": "allow",
                                              "agent_id": "relay-reviewer"},
                          daemon=True)
    th.start()
    buf = io.StringIO()
    orig = sys.stdout
    sys.stdout = buf
    timeout_key = "DACH_APPROVAL_TIMEOUT_S"
    had_timeout = timeout_key in os.environ
    prev_timeout = os.environ.get(timeout_key)
    os.environ[timeout_key] = "5"
    try:
        dec = aui._bus_approve(kind=KIND_TOOL, tool_name="shell_execute",
                               args_display='{"command": "echo hi"}',
                               risk="执行代码", system_reason="未放行 → ask",
                               model_reason="", work_dir=wd,
                               source="subagent:sa-1",
                               call_id="call-relay-1",
                               request_id="apr-cli-relay-1",
                               args_hash=canonical_args_hash(
                                   "shell_execute", {"command": "echo hi"}))
    finally:
        sys.stdout = orig
        if had_timeout:
            os.environ[timeout_key] = prev_timeout or ""
        else:
            os.environ.pop(timeout_key, None)
        th.join(timeout=10)
    assert dec == "approve", (dec, buf.getvalue())
    text = audit_path(wd).read_text(encoding="utf-8", errors="replace")
    assert "审批人: agent:relay-reviewer" in text, \
        f"跨 agent 作答必须在 audit.log 可归属：{text}"
    print("✅ CLI 非 TTY 审计贯通（审批人: agent:<id>——此前恒写 user，不可辨）")


if __name__ == "__main__":
    setup_stdout()
    tests = [
        test_identity_and_word_table_single_source,
        test_relay_presenter_cross_agent_answer,
        test_relay_presenter_refuses_self_approval,
        test_decide_as_agent_visible_refusal_and_first_answer_wins,
        test_pending_for_agent_excludes_own_requests,
        test_resolve_decision_prefers_registered_presenter,
        test_resolve_decision_falls_back_to_bus_when_nothing_registered,
        test_audit_approver_follows_decider_identity,
        test_cli_decide_as_agent_records_identity_and_default_unchanged,
        test_cli_bus_approve_audits_decider_identity,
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
        print(f"approval_relay 测试失败 ❌（{len(tests) - failed}/{len(tests)} 通过）")
        sys.exit(1)
    print(f"approval_relay 测试全部通过 ✅（{len(tests)} 项）")
