#!/usr/bin/env python3
"""
结构化工具错误码测试（2026-08-14——dsh 借鉴 ①）。

覆盖（四码全路径 + 缓存红线）：
- PERMISSION_DENIED：安全策略 deny + 审批拒绝（loop 事件级）
- TOOL_CRASH：工具执行异常（is_error 兜底）
- TOOL_TIMEOUT：沙箱/直连超时（SandboxResult.error_code → shell 旁路 dict）
- SANDBOX_BLOCKED：capability_guard 拒绝
- 旁路完整性：StreamEvent.error_code → DisplayEvent.error_code →
  SessionLog 落库（非空才加键——正常结果字节形状不变）
- 缓存红线：error_code 不进模型消息字节（_messages_to_turns 只读 content）

运行：python tests/test_tool_error_codes.py
"""

import os
import sys

code_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, code_dir)
from deeparche.tests._test_bootstrap import (  # 任务E单源
    setup_stdout, scratch_path,
)
from deeparche.tests._approval_fixture import DenyPort

from deeparche.core.context import ContextManager
from deeparche.product.orch.approval import make_checker
from deeparche.core.errors import (
    PERMISSION_DENIED,
    SANDBOX_BLOCKED,
    TOOL_CANCELLED,
    TOOL_CRASH,
    TOOL_INVALID_ARGS,
    TOOL_TIMEOUT,
    ToolError,
    is_tool_error_code,
)
from deeparche.core.loop import AgentLoop
from deeparche.core.permission import Resource, Rule
from deeparche.core.tools import ToolRegistry
from deeparche.core.types import StreamEvent


def _make_loop(llm, tools, policy=None):
    ctx = ContextManager(system_message="s")
    loop = AgentLoop(llm=llm, context=ctx, tools=tools,
                     safety_checker=policy, approval=DenyPort())
    return loop, ctx


class FakeToolCallLLM:
    """单轮工具调用 fake：产 tool_call + done，随后收敛。"""

    def __init__(self, tool_name="noop", arguments=None, calls=1):
        self.tool_name = tool_name
        self.arguments = arguments if arguments is not None else {}
        self.count = 0
        self.calls = calls

    def stream(self, messages, tools=None, capabilities=None):
        self.count += 1
        if self.count <= self.calls:
            yield StreamEvent(type="tool_call", tool_call={
                "name": self.tool_name, "arguments": self.arguments,
                "id": f"call_{self.count}"})
            yield StreamEvent(type="done", content="")
        else:
            yield StreamEvent(type="text", delta="收敛")
            yield StreamEvent(type="done", content="收敛")


def _tool_result_events(loop, user_input="hi"):
    """收集 tool_result 事件。"""
    return [e for e in loop.run_stream(user_input) if e.type == "tool_result"]


def test_permission_denied_by_policy():
    """安全策略 deny → 事件 error_code=PERMISSION_DENIED（文案不变）。"""
    tools = ToolRegistry()

    @tools.register(name="write_file", description="写",
                    parameters={"type": "object", "properties": {}},
                    path_args=("path",), resource_args={"path": "fs"})
    def write_file(**kw):
        return "ok"

    policy = make_checker(scratch_path("toolerr_wd_"), require_approval=False,
                    include_user=False,
                    extra_rules=[Rule("write_file", Resource("fs", "*.env"), "deny")])
    loop, _ = _make_loop(FakeToolCallLLM(tool_name="write_file",
                                         arguments={"path": "secret.env"}),
                         tools, policy)
    evs = _tool_result_events(loop)
    assert len(evs) == 1, evs
    assert evs[0].error_code == PERMISSION_DENIED, evs[0]
    assert "denied by safety policy" in evs[0].tool_result
    print("✅ PERMISSION_DENIED（安全策略 deny 事件码）")


def test_permission_denied_by_confirm_reject():
    """审批拒绝 → 事件 error_code=PERMISSION_DENIED。"""
    tools = ToolRegistry()

    @tools.register(name="write_file", description="写",
                    parameters={"type": "object", "properties": {}},
                    path_args=("path",))
    def write_file(**kw):
        return "ok"

    policy = make_checker(scratch_path("toolerr_wd_"), require_approval=True,
                    include_user=False)
    loop, _ = _make_loop(FakeToolCallLLM(tool_name="write_file",
                                         arguments={"path": "../outside.txt"}),
                         tools, policy)
    # 交互消费：confirm_request 事件产出后回传拒绝决策
    # （run_stream 在审批到达时会重置 _confirm_decision——不可预置）
    evs = []
    gen = loop.run_stream("写外部文件")
    for e in gen:
        if e.type == "confirm_request":
            assert e.tool_name == "write_file"
            loop.resolve_confirm("deny")
        if e.type == "tool_result":
            evs.append(e)
    assert len(evs) == 1, evs
    assert evs[0].error_code == PERMISSION_DENIED, evs[0]
    assert "denied by user confirmation" in evs[0].tool_result
    print("✅ PERMISSION_DENIED（审批拒绝事件码）")


def test_tool_crash_fallback():
    """工具抛异常（is_error）→ 无更具体码时兜底 TOOL_CRASH。"""
    tools = ToolRegistry()

    @tools.register(name="boom", description="炸",
                    parameters={"type": "object", "properties": {}})
    def boom(**kw):
        raise RuntimeError("内核炸了")

    loop, _ = _make_loop(FakeToolCallLLM(tool_name="boom"), tools)
    evs = _tool_result_events(loop)
    assert len(evs) == 1, evs
    assert evs[0].error_code == TOOL_CRASH, evs[0]
    assert evs[0].tool_status == "error"
    print("✅ TOOL_CRASH（执行异常兜底码）")


def test_sandbox_timeout_code_flow():
    """沙箱超时 → SandboxResult.error_code=TOOL_TIMEOUT → shell 旁路 dict
    → loop 事件码 + 落库 + 模型消息字节不变（缓存红线）。"""
    from deeparche.orch.service import StreamSession
    from deeparche.core.sandbox import SubprocessSandbox
    from deeparche.builtin.shell_tool import register_shell_tool
    from deeparche.tests.support.context_fixture import context_from_messages

    work = scratch_path("toolerr_wd_")
    tools = ToolRegistry()
    register_shell_tool(tools, work, sandbox=SubprocessSandbox(work_dir=work))

    # 旁路 dict 契约（shell fn 直返）
    out = tools.get("shell_execute").fn(command="sleep 30", timeout=1)
    assert isinstance(out, dict) and out["error_code"] == TOOL_TIMEOUT, out
    assert "timed out" in out["text"]

    # loop 事件级 + 落库
    loop, ctx = _make_loop(FakeToolCallLLM(tool_name="shell_execute",
                                           arguments={"command": "sleep 30",
                                                      "timeout": 1}),
                           tools)
    ss = StreamSession(loop, "跑个超时命令")
    evs = list(ss)
    tr = [e for e in evs if e.type == "tool_result"]
    assert tr and tr[0].error_code == TOOL_TIMEOUT, tr
    # 落库（非空才加键）
    entries = ss.log.to_list()
    tool_entry = next(e for e in entries if e.get("role") == "tool")
    assert tool_entry.get("error_code") == TOOL_TIMEOUT, tool_entry
    # 缓存红线：error_code 不进模型消息字节（Context 投影只读 content）
    ctx = context_from_messages("SYS", entries)
    tool_turn = next(t for t in ctx.turns if t.role == "tool")
    assert tool_turn.parts[0].tool_result == tool_entry["content"]
    assert all(TOOL_TIMEOUT not in str(m) for m in ctx.build_messages()), \
        "error_code 不得进入模型消息字节"
    print("✅ TOOL_TIMEOUT（沙箱→旁路 dict→事件→落库→模型字节不变）")


def test_sandbox_blocked_code():
    """capability_guard 拒绝 → SandboxResult.error_code=SANDBOX_BLOCKED。"""
    from deeparche.core.sandbox import (
        CapabilitySandboxRunner,
        SandboxRequest,
    )

    sb = CapabilitySandboxRunner(max_capability_level="write")
    result = sb.run_command("echo hi", request=SandboxRequest(
        tool_name="shell_execute", call_id="c1",
        capability_level="execute", requested_capabilities=["executes_code"]))
    assert result.status == "denied"
    assert result.error_code == SANDBOX_BLOCKED, result
    print("✅ SANDBOX_BLOCKED（capability_guard 拒绝码）")


def test_error_code_enum_contract():
    """六码集中单源 + is_tool_error_code 校验。"""
    codes = (TOOL_TIMEOUT, PERMISSION_DENIED, SANDBOX_BLOCKED, TOOL_CRASH,
             TOOL_CANCELLED, TOOL_INVALID_ARGS)
    assert len(set(codes)) == 6
    for c in codes:
        assert is_tool_error_code(c)
    assert is_tool_error_code(None)
    assert not is_tool_error_code("UNKNOWN_CODE")
    print("✅ 错误码枚举契约（六码集中 + 校验函数）")


def test_invalid_args_code():
    """required 漏参 → TOOL_INVALID_ARGS（无内部函数名/TypeError）。"""
    tools = ToolRegistry()

    @tools.register(name="needs_id", description="需要 id",
                    parameters={"type": "object",
                                "properties": {"id": {
                                    "type": "string",
                                    "description": "目标 ID"}},
                                "required": ["id"]})
    def needs_id(id):
        return id

    try:
        tools.execute("needs_id", {})
        raise AssertionError("漏参应抛 ToolError")
    except ToolError as exc:
        assert exc.code == TOOL_INVALID_ARGS, exc.code
        text = str(exc)
        assert "缺少必填参数" in text and "id" in text, text
        assert "needs_id" not in text, "不得泄漏内部函数名"
        assert "TypeError" not in text, text
    print("✅ TOOL_INVALID_ARGS（required 漏参统一边界）")


def test_normal_result_shape_unchanged():
    """正常工具结果：无 error_code 键——落库字节形状不变（精确断言兼容）。"""
    from deeparche.orch.log import SessionLog

    log = SessionLog()
    log.append_tool_result("t1", "file_read", "内容")
    assert log.to_list()[-1] == {"role": "tool", "tool_call_id": "t1",
                                 "name": "file_read", "content": "内容"}
    print("✅ 正常结果落库形状不变（无 error_code 键）")


if __name__ == "__main__":
    tests = [
        test_permission_denied_by_policy,
        test_permission_denied_by_confirm_reject,
        test_tool_crash_fallback,
        test_sandbox_timeout_code_flow,
        test_sandbox_blocked_code,
        test_error_code_enum_contract,
        test_invalid_args_code,
        test_normal_result_shape_unchanged,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    if failed:
        print(f"\n错误码测试: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\n错误码测试全部通过 ✅（{len(tests)} 项）")
