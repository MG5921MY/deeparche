"""AgentLoop 单元测试 - 测试独立组件"""

import os
import sys
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.product.orch.approval import make_checker
# Windows 控制台默认 GBK，无法输出 emoji（UnicodeEncodeError）。
# 统一将 stdout 切换为 UTF-8，保证跨平台可用。
from deeparche.tests._test_bootstrap import (  # 任务E单源
    setup_stdout, scratch_path,
)


def test_safety_check():
    """测试安全检查方法"""
    from deeparche.core.loop import AgentLoop
    from deeparche.core.context import ContextManager
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.permission import Resource, Rule
    
    ctx = ContextManager(system_message="")
    tools = ToolRegistry()
    # 2026-08-25（权限内核 v3）：注册 file_read（resource_args——path → fs
    # 资源——审批接线需要）——旧 pattern "path=*.env" 迁移为 fs 资源
    tools.add(name="file_read", description="d", parameters={},
              fn=lambda: "", resource_args={"path": "fs"})

    # 创建策略：禁止 file_* 操作 .env 文件
    policy = make_checker(scratch_path("loopunit_wd_"), require_approval=False,
                        extra_rules=[Rule("file_*", Resource("fs", "*.env"), "deny")])

    loop = AgentLoop(
        llm=None,  # 不需要 LLM
        context=ctx,
        tools=tools,
        safety_checker=policy
    )

    # 测试拒绝（2026-08-26 任务E：契约 = 2 元组 (decision, reason)——
    # 此处原注释"3 元组"系笔误过期；断言去文案耦合——决策值是行为契约，
    # reason 文案非单元契约（只校验非空，避免改文案破坏测试））
    decision, reason = loop._check_safety("file_read", {"path": "secret.env"})
    assert decision == "deny"
    assert isinstance(reason, str) and reason

    # 测试允许（行为锚：无命中 → allow——策略未落 deny 路径不触发）
    decision, reason = loop._check_safety("file_read", {"path": "config.txt"})
    assert decision == "allow"

    print("✅ Safety check method works correctly")


def test_hook_context():
    """测试 Hook 上下文创建"""
    from deeparche.core.loop import AgentLoop
    from deeparche.core.context import ContextManager
    from deeparche.core.tools import ToolRegistry
    
    ctx = ContextManager(system_message="")
    tools = ToolRegistry()
    loop = AgentLoop(llm=None, context=ctx, tools=tools)
    
    hook_ctx = loop._hook_ctx(turn=5)
    assert hook_ctx.turn == 5
    
    print("✅ Hook context creation works correctly")


def test_cancel():
    """测试取消功能"""
    from deeparche.core.loop import AgentLoop
    from deeparche.core.context import ContextManager
    from deeparche.core.tools import ToolRegistry
    
    ctx = ContextManager(system_message="")
    tools = ToolRegistry()
    loop = AgentLoop(llm=None, context=ctx, tools=tools)
    
    assert loop.is_cancelled == False
    loop.cancel()
    assert loop.is_cancelled == True
    
    print("✅ Cancel function works correctly")


def test_hook_integration():
    """测试 Hook 列表管理"""
    from deeparche.core.loop import AgentLoop
    from deeparche.core.context import ContextManager
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.hooks import AgentHook
    
    class TestHook(AgentHook):
        pass
    
    ctx = ContextManager(system_message="")
    tools = ToolRegistry()
    hook1 = TestHook()
    hook2 = TestHook()
    
    loop = AgentLoop(llm=None, context=ctx, tools=tools, hooks=[hook1, hook2])
    
    assert len(loop.hooks) == 2
    assert loop.hooks[0] is hook1
    assert loop.hooks[1] is hook2
    
    print("✅ Hook list management works correctly")


def test_max_turns_config():
    """测试最大轮次配置"""
    from deeparche.core.loop import AgentLoop
    from deeparche.core.context import ContextManager
    from deeparche.core.tools import ToolRegistry
    
    ctx = ContextManager(system_message="")
    tools = ToolRegistry()
    
    loop = AgentLoop(llm=None, context=ctx, tools=tools, max_turns=50)
    assert loop.max_turns == 50
    
    loop2 = AgentLoop(llm=None, context=ctx, tools=tools)
    assert loop2.max_turns == 0  # 默认值（路线 A：0 = 不限制）
    
    print("✅ Max turns configuration works correctly")


def test_tool_history_bounded():
    """_tool_history 有界（2026-08-14 P3 边角——长会话无界增长）。

    背景：每次工具调用无条件 append，doom 检测只读窗口切片——全程无
    裁剪（慢速内存泄漏）。修复：append 后裁剪到 max(warn, force) 条；
    检测禁用（阈值 0）时保留 50 条小上限。
    """
    from deeparche.core.loop import AgentLoop
    from deeparche.core.context import ContextManager
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.types import StreamEvent

    class FakeLLM:
        def __init__(self):
            self.calls = 0

        def stream(self, messages, tools=None, capabilities=None):
            self.calls += 1
            if self.calls == 1:
                yield StreamEvent(type="tool_call", tool_call={
                    "name": "noop", "arguments": {}, "id": "c1"})
                yield StreamEvent(type="done", content="")
            else:
                yield StreamEvent(type="text", delta="done")
                yield StreamEvent(type="done", content="done")

    def make():
        tools = ToolRegistry()

        @tools.register(name="noop", description="noop",
                        parameters={"type": "object", "properties": {}})
        def noop(**kw):
            return "ok"
        return tools

    # ① 正常阈值（warn=5/force=10）→ 裁剪到 10
    loop = AgentLoop(llm=FakeLLM(), context=ContextManager(system_message="s"),
                     tools=make(),
                     doom_loop_warn_threshold=5, doom_loop_force_end_threshold=10)
    for i in range(200):  # 预填超界历史（签名全不同——不触发 doom）
        loop._tool_history.append(("noop", f"sig-{i}"))
    list(loop.run_stream("hi"))
    assert len(loop._tool_history) <= 10, len(loop._tool_history)

    # ② 检测禁用（阈值 0）→ 保留 50 条小上限
    loop2 = AgentLoop(llm=FakeLLM(), context=ContextManager(system_message="s"),
                      tools=make(),
                      doom_loop_warn_threshold=0, doom_loop_force_end_threshold=0)
    for i in range(200):
        loop2._tool_history.append(("noop", f"sig-{i}"))
    list(loop2.run_stream("hi"))
    assert len(loop2._tool_history) <= 50, len(loop2._tool_history)

    print("✅ _tool_history 有界（正常阈值裁剪 + 禁用时 50 条上限）")


def test_cancel_saves_intermediate():
    """取消分支入库（2026-08-17 取消数据保存——用户主诉修复）。

    背景：取消时此前直接 return——完整思考/部分文本全部丢失（模型发现
    问题未确认被终止 → 解决方案线索丢失）。修复：已产出的思考/部分
    文本入库（未执行的工具调用不入库——无结果配对）。
    """
    from deeparche.core.loop import AgentLoop
    from deeparche.core.context import ContextManager
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.types import CANCELLED_MARKER, StreamEvent

    class SlowLLM:
        """流中产出思考/文本后挂起——等待外部取消。"""

        def stream(self, messages, tools=None, capabilities=None):
            yield StreamEvent(type="reasoning", delta="发现了一个问题")
            yield StreamEvent(type="text", delta="正在检查目录")
            while True:
                yield StreamEvent(type="text", delta="……")

    ctx = ContextManager(system_message="")
    loop = AgentLoop(llm=SlowLLM(), context=ctx, tools=ToolRegistry(),
                     max_turns=3)
    done = []
    for ev in loop.run_stream("任务"):
        if ev.type == "text":
            loop.cancel()  # 流中取消（模拟用户 Ctrl+C）
        if ev.type == "done":
            done.append(ev)
    assert done and done[0].content == CANCELLED_MARKER
    # 中间产物入库
    assert ctx.turns, "取消轮应保留中间产物"
    t = ctx.turns[-1]
    assert t.role == "assistant"
    assert "发现了一个问题" in t.reasoning_text, t.reasoning_text
    assert "正在检查目录" in t.text, t.text
    print("✅ 取消分支入库（思考/部分文本保留——解决方案线索不丢失）")


if __name__ == "__main__":
    test_safety_check()
    test_hook_context()
    test_cancel()
    test_cancel_saves_intermediate()
    test_hook_integration()
    test_max_turns_config()
    test_tool_history_bounded()
    print("\n" + "="*50)
    print("✅ All AgentLoop unit tests passed!")
    print("="*50)
