"""功能测试 - 验证核心功能逻辑"""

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


def test_tool_registry():
    """测试工具注册和执行"""
    from deeparche.core.tools import ToolRegistry
    
    registry = ToolRegistry()
    
    # 注册测试工具 (使用装饰器模式)
    @registry.register(
        name="echo",
        description="Echo tool",
        parameters={
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"]
        }
    )
    def echo_tool(text: str) -> str:
        return f"Echo: {text}"
    
    # 测试工具存在性
    assert registry.has("echo")
    assert not registry.has("nonexistent")
    
    # 测试工具执行
    result = registry.execute("echo", {"text": "hello"})
    assert "Echo: hello" in result
    
    print("✅ Tool registry works correctly")


def test_safety_policy():
    """测试安全决策（2026-08-26 最终精简——make_checker 策略闭包）。"""
    from deeparche.core.permission import Resource, Rule

    # 创建决策回调：禁止 file_* 工具操作 .env 文件
    policy = make_checker(scratch_path("func_wd_"), require_approval=False,
                          extra_rules=[Rule("file_*", Resource("fs", "*.env"), "deny")])

    # 测试拒绝规则（fs 资源匹配参数值）
    decision, reason = policy("file_read", [Resource("fs", "test.env")])
    assert decision == "deny", (decision, reason)

    # 测试未匹配 → 默认 allow（开关关——最小语义）
    decision, _ = policy("file_read", [Resource("fs", "test.txt")])
    assert decision == "allow", decision

    print("✅ Safety policy works correctly")


def test_context_manager():
    """测试上下文管理器"""
    from deeparche.core.context import ContextManager
    from deeparche.core.types import Part, Turn
    
    ctx = ContextManager(system_message="You are a helpful assistant")
    
    # 添加用户消息
    ctx.add_user("Hello")
    assert len(ctx.turns) == 1
    
    # 添加助手消息
    assistant_turn = Turn(role="assistant", parts=[
        Part(type="text", text="Hi there!")
    ])
    ctx.add_assistant(assistant_turn)
    assert len(ctx.turns) == 2
    
    # 构建消息
    messages = ctx.build_messages()
    assert messages[0]["role"] == "system"
    assert messages[1]["role"] == "user"
    assert messages[2]["role"] == "assistant"
    
    print("✅ Context manager works correctly")


def test_pricing_tracker():
    """测试定价和成本追踪"""
    from deeparche.llm.pricing import ModelPricing, CostTracker
    from deeparche.core.types import Usage
    
    # 测试 mimo 定价
    pricing = ModelPricing.mimo()
    assert pricing.input_price == 0.8
    assert pricing.output_price == 2.0
    
    # 测试成本追踪
    tracker = CostTracker(pricing)
    usage1 = Usage(input_tokens=1000, output_tokens=500)
    tracker.add(usage1)
    
    assert tracker.total.input_tokens == 1000
    assert tracker.total.output_tokens == 500
    assert tracker.turn_count == 1
    
    # 测试成本计算
    cost = tracker.total_cost
    assert cost > 0
    
    print("✅ Pricing and cost tracker work correctly")


def test_env_details_filter():
    """测试环境信息过滤器"""
    from deeparche.core.filters import EnvDetailsFilter
    
    filter = EnvDetailsFilter()
    
    # 测试正常文本
    result = filter.feed("Hello ")
    assert result == "Hello "
    
    # 测试过滤标签
    result = filter.feed("<environment_details>")
    assert result == "" or result is None
    
    result = filter.feed("secret data")
    assert result == "" or result is None
    
    result = filter.feed("</environment_details>")
    assert result == "" or result is None
    
    # 测试标签后的文本
    result = filter.feed(" World")
    assert result == " World"
    
    print("✅ EnvDetailsFilter works correctly")


def test_hooks():
    """测试 Hook 系统"""
    from deeparche.core.hooks import AgentHook, HookContext, SkipToolExecution
    
    class TestHook(AgentHook):
        def before_tool_call(self, ctx, name, arguments):
            if name == "dangerous_tool":
                raise SkipToolExecution("Tool blocked by hook")
            return None
    
    hook = TestHook()
    ctx = HookContext(turn=1)
    
    # 测试正常工具
    result = hook.before_tool_call(ctx, "safe_tool", {})
    assert result is None
    
    # 测试被阻止的工具
    try:
        hook.before_tool_call(ctx, "dangerous_tool", {})
        assert False, "Should have raised SkipToolExecution"
    except SkipToolExecution as e:
        assert "blocked" in e.result
    
    print("✅ Hook system works correctly")


def test_usage_aggregation():
    """测试 Usage 累加"""
    from deeparche.core.types import Usage
    
    u1 = Usage(input_tokens=100, output_tokens=50, cache_read_tokens=20)
    u2 = Usage(input_tokens=200, output_tokens=100, cache_miss_tokens=50)
    
    u1.add(u2)
    
    assert u1.input_tokens == 300
    assert u1.output_tokens == 150
    assert u1.cache_read_tokens == 20
    assert u1.cache_miss_tokens == 50
    # total_tokens 不包含 cache tokens
    assert u1.total_tokens == 450  # 300 + 150 + 0
    
    print("✅ Usage aggregation works correctly")


if __name__ == "__main__":
    test_tool_registry()
    test_safety_policy()
    test_context_manager()
    test_pricing_tracker()
    test_env_details_filter()
    test_hooks()
    test_usage_aggregation()
    print("\n" + "="*50)
    print("✅ All functionality tests passed!")
    print("="*50)
