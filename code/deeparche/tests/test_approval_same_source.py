#!/usr/bin/env python3
"""审批**同源禁止护栏**与**落审词表归一**测试（T3-P1——2026-10-10）。

覆盖两项用户裁定/要求：

1. **同源禁止**（用户裁定："仅 `agent:<同一 id>` 自审即拒"）
   判据单源 `approval_api.same_source_forbidden`；机制在**两处**兜底：
   - `FileApprovalBus.decide`：以 agent 身份作答自己的 ask ⇒ 拒绝投递（False）；
   - `ApprovalRegistry.resolve`：呈现方返回同源决策 ⇒ 视为"本次不接"，继续链式
     尝试（全不接 ⇒ 安全默认 deny，**绝不静默放行**）。
   人 / 渠道 / 命令面 / 服务面（`user`/`cli`/`feishu`/`command`/`api`/`policy`/
   `system`）**不受限**——跨主体审批是允许的（T3-c 的目的）。
   **主代理也是 agent 主体**（2026-10-11 用户裁定 B：与子代理**对称**）——
   `main` 批自己的 ask 同样被拒；批**子代理**的 ask 照旧允许（身份不同）。

2. **reviewer 落审词表归一**（用户裁定："把 reviewer 的 allow/deny 在审计落点归一
   为契约枚举"）
   reviewer 的 checker 契约词表是 `allow/deny/ask`（`reviewer.decide` 返回值不可改），
   而审计枚举是 `{approve,deny,remember,timeout}` ⇒ 不归一则同一件事在 audit.log
   有两种写法。归一只作用于**落审**；`audit_skip_values`（如 `ask`）仍按**原词**跳过。

运行：python tests/test_approval_same_source.py
"""

import os
import sys
import time
import types

code_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, code_dir)
from deeparche.tests._test_bootstrap import scratch_path, setup_stdout  # noqa: E402

from deeparche.product.orch.approval import audit_path                 # noqa: E402
from deeparche.product.orch.approval_api import (                      # noqa: E402
    APPROVE, DENY, KIND_TOOL, ApprovalDecision, ApprovalRegistry,
    ApprovalRequest, FileApprovalBus, agent_identity, compose_requester,
    normalize_decision, normalize_requester, same_source_forbidden,
)


def _ws() -> str:
    return scratch_path("t3aprsrc_")


def _req(**kw) -> ApprovalRequest:
    base = dict(request_id=ApprovalRequest.new_id(), kind=KIND_TOOL,
                tool_name="shell_execute", created_at=time.time(),
                args_display="{}", requester="main")
    base.update(kw)
    return ApprovalRequest(**base)


def _log(wd: str) -> str:
    p = audit_path(wd)
    return p.read_text(encoding="utf-8", errors="replace") if p.is_file() else ""


def test_identity_and_forbidden_matrix():
    """判据表：只有**同一 agent 身份**才禁止；人与跨主体不受限。"""
    assert agent_identity("agent:x") == "x"
    assert agent_identity("subagent:s1") == "s1"
    assert agent_identity("user") is None
    assert agent_identity("command") is None
    assert agent_identity("") is None
    assert agent_identity("agent:") is None          # 空前缀 ⇒ 非有效身份
    # 主代理（2026-10-11 裁定 B）：`main` 是 agent 主体身份（裸 / 合并格式皆可解析）
    assert agent_identity("main") == "main"
    assert agent_identity("main（主代理）") == "main"
    assert agent_identity("主代理") is None          # 纯展示串（旧数据）⇒ 无身份

    # 禁止：同一 agent（跨前缀写法也算同一身份）
    assert same_source_forbidden("agent:x", "agent:x") is True
    assert same_source_forbidden("subagent:s1", "agent:s1") is True
    # 禁止：**主代理自批**（裁定 B——与子代理对称）
    assert same_source_forbidden("main（主代理）", "agent:main") is True
    assert same_source_forbidden("main", "agent:main") is True
    # 允许：主代理批**子代理**的 ask（身份不同——T3-c 的跨主体审批）
    assert same_source_forbidden("main（主代理）", "agent:parent") is False
    # 允许：不同 agent / 人 / 渠道 / 命令面 / 服务面
    assert same_source_forbidden("agent:x", "agent:y") is False
    assert same_source_forbidden("main", "user") is False
    assert same_source_forbidden("subagent:s1", "command") is False
    assert same_source_forbidden("main", "agent:x") is False
    assert same_source_forbidden("agent:x", "user") is False

    # 词表归一（未知名原样返回——不编造）
    assert normalize_decision("allow") == APPROVE
    assert normalize_decision("ALLOW") == APPROVE
    assert normalize_decision("deny") == DENY
    assert normalize_decision("ask") == "ask"
    assert normalize_decision("") == ""
    assert normalize_decision("weird") == "weird"
    print("✅ 判据表（agent 身份识别 / 同源禁止 / 词表归一，人与跨主体不受限）")


def test_bus_decide_rejects_same_source_agent():
    """总线兜底：agent 以自己身份作答自己的 ask ⇒ 拒绝投递（不写 decisions）。"""
    wd = _ws()
    bus = FileApprovalBus(wd)
    req = _req(requester="agent:a", work_dir=wd)
    bus.publish(req)

    assert bus.decide(req.request_id, APPROVE, decider="agent:a") is False, \
        "同一 agent 不得审自己的 ask（兜底在总线层）"
    assert not (bus.decisions_dir / f"{req.request_id}.json").exists(), \
        "被拒绝的作答不得留下决策文件"

    # 另一 agent 作答 ⇒ 受理（跨主体允许）
    assert bus.decide(req.request_id, APPROVE, decider="agent:b") is True
    dec = bus.wait(req)
    assert dec.decision == APPROVE and dec.decider == "agent:b", dec

    # requester=main（主代理发起）⇒ **另一个** agent 作答不受限（身份不同）
    req2 = _req(requester="main", work_dir=wd)
    bus.publish(req2)
    assert bus.decide(req2.request_id, DENY, decider="agent:a") is True
    print("✅ 总线兜底（自审被拒且不落盘；跨主体与人发起的 ask 不受限）")


def test_registry_skips_same_source_presenter():
    """注册表：同源呈现方的决策视为"本次不接"，继续链式（全不接 ⇒ 安全默认）。"""

    class P:
        def __init__(self, name, decider, prio, ret_decision):
            self.name = name
            self._decider = decider
            self.priority = prio
            self.ret_decision = ret_decision
            self.calls = []

        def present(self, req):
            self.calls.append(req.request_id)
            return ApprovalDecision(request_id=req.request_id,
                                    decision=self.ret_decision,
                                    decider=self._decider)

    req = _req(requester="subagent:s1")
    same = P("same", "agent:s1", 9, APPROVE)        # 同源：应被跳过
    other = P("other", "agent:s2", 1, DENY)         # 跨主体：应被采用
    reg = ApprovalRegistry()
    reg.register("same", same, priority=9)
    reg.register("other", other, priority=1)
    got = reg.resolve(req)
    assert got.decider == "agent:s2" and got.decision == DENY, got
    assert same.calls == [req.request_id] and other.calls == [req.request_id], \
        "同源呈现方应先被问到，但其决策被拒后链式回退到下一个"

    # 只有同源呈现方 ⇒ 全不接 ⇒ 安全默认（不静默放行）
    reg2 = ApprovalRegistry()
    reg2.register("same", same, priority=9)
    got2 = reg2.resolve(req)
    assert got2.decision == DENY and got2.decider == "none", got2
    print("✅ 注册表（同源决策被跳过 → 链式回退；全不接 ⇒ 安全默认 deny）")


def test_reviewer_audit_word_normalized():
    """reviewer 判定词落审归一：`allow` → `approve`；`ask` 仍按原词跳过。"""
    from deeparche.product.orch.model_calls.service import SystemModelCallService

    wd = _ws()
    stub = types.SimpleNamespace(work_dir=wd)
    spec = types.SimpleNamespace(name="reviewer", audit_source="reviewer",
                                 audit_skip_values=("ask",))
    fields = {"tool": "shell_execute"}

    SystemModelCallService._audit(stub, spec, {}, fields,
                                  {"decision": "allow"}, "prov-x")
    text = _log(wd)
    assert "approve" in text and "allow" not in text, \
        f"落审须归一为契约枚举（不得留 allow 字面）：{text!r}"
    assert "shell_execute" in text and "model_calls.reviewer" in text, text

    # ask ⇒ 原词命中跳过值 ⇒ 不落审（行为不变）
    before = len(text.splitlines())
    SystemModelCallService._audit(stub, spec, {}, fields,
                                  {"decision": "ask"}, "prov-x")
    assert len(_log(wd).splitlines()) == before, "ask 仍按原词跳过（不落审）"

    # deny ⇒ 原样（映射表里无 deny，属直通）
    SystemModelCallService._audit(stub, spec, {}, fields,
                                  {"decision": "deny"}, "prov-x")
    assert "deny" in _log(wd), _log(wd)
    print("✅ reviewer 落审归一（allow→approve；ask 原词跳过；deny 直通）")


def test_merged_requester_keeps_identity_and_label():
    """`requester` 的**合并格式**（T3-P2 用户裁定 2026-10-10：合并，不替换）。

    子代理 ask 的来源串同时要满足两类消费者：判据要可解析身份、展示/审计要
    "第几个 agent、什么类型"。故格式 = `<身份>（<人读标签>）`——身份在前。
    本用例把两件事都钉住：**身份能解析**且**标签没丢**，且判据在合并串上照旧生效。
    """
    merged = compose_requester("subagent:sub-abc-1", "第 1 个 agent: code-agent")
    assert merged == "subagent:sub-abc-1（第 1 个 agent: code-agent）", merged
    # 人读标签**没丢**（展示/审计侧要的就是这段）
    assert "第 1 个 agent: code-agent" in merged, merged
    # 机器身份**可解析**（判据侧要的就是这段）
    assert agent_identity(merged) == "sub-abc-1", agent_identity(merged)
    # 退化分支：缺一即原样返回（不编造括号）
    assert compose_requester("agent:x", "") == "agent:x"
    assert compose_requester("", "主代理") == "主代理"
    assert compose_requester("", "") == ""

    # 判据在合并串上生效（这正是"身份不能被标签吞掉"的意义）
    assert same_source_forbidden(merged, "agent:sub-abc-1") is True, \
        "合并后仍须认出'同一 agent 自审'"
    assert same_source_forbidden(merged, "agent:parent-agent") is False

    # 总线兜底（跨主体审批的单一决策路径）
    wd = _ws()
    bus = FileApprovalBus(wd)
    req = _req(requester=merged, work_dir=wd)
    bus.publish(req)
    assert bus.decide(req.request_id, APPROVE, decider="agent:sub-abc-1") is False, \
        "子代理不得以自己身份批准自己的 ask"
    assert not (bus.decisions_dir / f"{req.request_id}.json").exists()
    assert bus.decide(req.request_id, APPROVE, decider="agent:parent-agent") is True, \
        "另一个 agent（父/主代理）应能接住上浮的 ask"
    print("✅ 合并 requester（身份可解析 + 标签可见；同源判据在合并串上照旧生效）")


def test_main_request_cannot_self_approve():
    """**主代理不得自批**（2026-10-11 用户裁定 B：与子代理对称）。

    现场（R2-T4 复测腿 D）：主代理的 ask 里 `requester` 只是展示串 `"主代理"`
    ⇒ `agent_identity` 解析不出身份 ⇒ `agent:main` 能批自己的 ask，与
    "子代理不得自审"**不对称**（"自审被挡住"这条保证只对子代理成立）。
    修法 = 来源归一（`normalize_requester`）+ 判据认 `main`（`MAIN_IDENTITY`）。
    """
    # ① 来源归一：纯展示串补身份；已带身份者原样（子代理侧合并格式不动）
    assert normalize_requester("主代理") == "main（主代理）"
    assert normalize_requester("") == "main"
    assert normalize_requester("main") == "main"
    merged = "subagent:s1（第 1 个 agent: code）"
    assert normalize_requester(merged) == merged
    assert normalize_requester("agent:x") == "agent:x"

    # ② 总线兜底：主代理的 ask 不能被 agent:main 批……
    wd = _ws()
    bus = FileApprovalBus(wd)
    req = _req(requester=normalize_requester("主代理"), work_dir=wd)
    assert req.requester == "main（主代理）", req.requester
    bus.publish(req)
    assert bus.decide(req.request_id, APPROVE, decider="agent:main") is False, \
        "主代理不得自批自己的 ask（与子代理对称）"
    assert not (bus.decisions_dir / f"{req.request_id}.json").exists(), \
        "被拒的自审不得留下决策文件"
    # ……但人经命令面作答照旧不受限（跨主体审批）
    assert bus.decide(req.request_id, APPROVE, decider="command") is True
    print("✅ 主代理自批被拒（来源归一 + 判据认 main；命令面照旧可批）")


if __name__ == "__main__":
    setup_stdout()
    tests = [
        test_identity_and_forbidden_matrix,
        test_bus_decide_rejects_same_source_agent,
        test_registry_skips_same_source_presenter,
        test_reviewer_audit_word_normalized,
        test_merged_requester_keeps_identity_and_label,
        test_main_request_cannot_self_approve,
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
        print(f"approval_same_source 测试失败 ❌（{len(tests) - failed}/{len(tests)} 通过）")
        sys.exit(1)
    print(f"approval_same_source 测试全部通过 ✅（{len(tests)} 项）")
