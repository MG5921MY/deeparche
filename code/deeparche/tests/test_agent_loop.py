"""AgentLoop 测试 - 验证工具执行流程和 Hook 系统"""

import os
import sys
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.product.orch.approval import make_checker
# Windows 控制台默认 GBK，无法输出 emoji（UnicodeEncodeError）。
# 统一将 stdout 切换为 UTF-8，保证跨平台可用。
from deeparche.tests._test_bootstrap import setup_stdout, scratch_path  # 任务E单源
from deeparche.tests._approval_fixture import DenyPort


def test_tool_execution_with_safety():
    """测试工具执行 + 安全策略"""
    from deeparche.core.loop import AgentLoop
    from deeparche.core.context import ContextManager
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.permission import Resource, Rule
    from deeparche.core.types import StreamEvent
    
    # 模拟 LLM 客户端
    class MockLLM:
        def stream(self, messages, tools=None, capabilities=None):
            # 模拟返回工具调用
            yield StreamEvent(type="text", delta="I will use the echo tool")
            yield StreamEvent(
                type="tool_call",
                tool_call={
                    "id": "call_123",
                    "name": "echo",
                    "arguments": {"text": "hello"}
                }
            )
            yield StreamEvent(type="done")
    
    # 创建组件
    ctx = ContextManager(system_message="Test agent")
    tools = ToolRegistry()
    
    @tools.register(
        name="echo",
        description="Echo tool",
        parameters={"type": "object", "properties": {"text": {"type": "string"}}}
    )
    def echo_tool(text: str) -> str:
        return f"Echo: {text}"
    
    # 创建安全策略：允许 echo（**隔离工作区**——不读仓库根 `.deeparche/`：
    # 那是 gitignore 的本机状态，读它会让断言取决于开发机配置）
    policy = make_checker(scratch_path("aloop_wd_"), include_user=False)
    
    # 创建 AgentLoop
    loop = AgentLoop(
        llm=MockLLM(),
        context=ctx,
        tools=tools,
        safety_checker=policy,
        max_turns=3
    )
    
    # 运行并收集事件
    events = list(loop.run_stream("Test"))
    
    # 验证有工具调用和工具结果
    tool_call_events = [e for e in events if e.type == "tool_call"]
    tool_result_events = [e for e in events if e.type == "tool_result"]
    
    assert len(tool_call_events) > 0, "Should have tool_call events"
    assert len(tool_result_events) > 0, "Should have tool_result events"
    assert "Echo: hello" in tool_result_events[0].tool_result
    
    print("✅ Tool execution with safety policy works correctly")


def test_safety_policy_deny():
    """测试安全策略拒绝工具"""
    from deeparche.core.loop import AgentLoop
    from deeparche.core.context import ContextManager
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.permission import Resource, Rule
    from deeparche.core.types import StreamEvent
    
    class MockLLM:
        def stream(self, messages, tools=None, capabilities=None):
            yield StreamEvent(
                type="tool_call",
                tool_call={
                    "id": "call_456",
                    "name": "dangerous_tool",
                    "arguments": {}
                }
            )
            yield StreamEvent(type="done")
    
    ctx = ContextManager(system_message="")
    tools = ToolRegistry()
    
    @tools.register(
        name="dangerous_tool",
        description="Dangerous tool",
        parameters={"type": "object"}
    )
    def dangerous_tool() -> str:
        return "Should not execute"
    
    # 策略：拒绝 dangerous_tool（隔离工作区——同 test_tool_execution_with_safety）
    policy = make_checker(scratch_path("aloop_wd_"), include_user=False,
                        require_approval=False,
                        extra_rules=[Rule("dangerous_tool", None, "deny")])
    
    loop = AgentLoop(
        llm=MockLLM(),
        context=ctx,
        tools=tools,
        safety_checker=policy,
        max_turns=3
    )
    
    events = list(loop.run_stream("Test"))
    tool_result_events = [e for e in events if e.type == "tool_result"]
    
    assert len(tool_result_events) > 0
    assert "denied by safety policy" in tool_result_events[0].tool_result
    assert tool_result_events[0].tool_status == "error"
    
    print("✅ Safety policy deny works correctly")


def test_hook_before_tool_call():
    """测试 before_tool_call Hook"""
    from deeparche.core.loop import AgentLoop
    from deeparche.core.context import ContextManager
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.hooks import AgentHook, HookContext
    from deeparche.core.types import StreamEvent
    
    class ModifyArgsHook(AgentHook):
        def before_tool_call(self, ctx: HookContext, name: str, arguments: dict):
            # 修改参数
            if name == "echo":
                return name, {"text": "modified_" + arguments.get("text", "")}
            return None
    
    class MockLLM:
        def stream(self, messages, tools=None, capabilities=None):
            yield StreamEvent(
                type="tool_call",
                tool_call={
                    "id": "call_789",
                    "name": "echo",
                    "arguments": {"text": "original"}
                }
            )
            yield StreamEvent(type="done")
    
    ctx = ContextManager(system_message="")
    tools = ToolRegistry()
    
    @tools.register(
        name="echo",
        description="Echo",
        parameters={"type": "object", "properties": {"text": {"type": "string"}}}
    )
    def echo_tool(text: str) -> str:
        return f"Echo: {text}"
    
    loop = AgentLoop(
        llm=MockLLM(),
        context=ctx,
        tools=tools,
        hooks=[ModifyArgsHook()],
        max_turns=3
    )
    
    events = list(loop.run_stream("Test"))
    tool_result_events = [e for e in events if e.type == "tool_result"]
    
    assert len(tool_result_events) > 0
    # Hook 应该将 "original" 修改为 "modified_original"
    assert "modified_original" in tool_result_events[0].tool_result
    
    print("✅ Hook before_tool_call works correctly")


def test_result_truncation():
    """测试长结果截断"""
    from deeparche.core.loop import AgentLoop
    from deeparche.core.context import ContextManager
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.types import StreamEvent
    
    class MockLLM:
        def stream(self, messages, tools=None, capabilities=None):
            yield StreamEvent(
                type="tool_call",
                tool_call={
                    "id": "call_long",
                    "name": "long_output",
                    "arguments": {}
                }
            )
            yield StreamEvent(type="done")
    
    ctx = ContextManager(system_message="")
    tools = ToolRegistry()
    
    @tools.register(
        name="long_output",
        description="Returns very long output",
        parameters={"type": "object"}
    )
    def long_output_tool() -> str:
        return "x" * 60000  # 超过 DEFAULT_RESULT_TRUNCATE_CHARS（2026-10-19：50000）

    loop = AgentLoop(
        llm=MockLLM(),
        context=ctx,
        tools=tools,
        max_turns=3
    )

    events = list(loop.run_stream("Test"))
    tool_result_events = [e for e in events if e.type == "tool_result"]

    assert len(tool_result_events) > 0
    result = tool_result_events[0].tool_result
    assert "[truncated]" in result
    assert len(result) < 55000
    
    print("✅ Result truncation works correctly")


def test_usage_sink_once():
    """A′2（2026-09-12）：usage_sink 每回合恰一次、值为累计、last_call 单次。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.types import StreamEvent, Usage

    class TwoCallLLM:
        def __init__(self):
            self.calls = 0

        def stream(self, messages, tools=None, capabilities=None):
            self.calls += 1
            if self.calls == 1:
                yield StreamEvent(type="tool_call", tool_call={
                    "id": "c1", "name": "echo",
                    "arguments": {"text": "x"}})
                yield StreamEvent(type="done", usage=Usage(
                    input_tokens=100, output_tokens=10))
            else:
                yield StreamEvent(type="text", delta="ok")
                yield StreamEvent(type="done", usage=Usage(
                    input_tokens=50, output_tokens=5))

        def complete(self, *a, **k):
            return ("ok", None, None, None, None)

    tools = ToolRegistry()

    @tools.register(name="echo", description="echo",
                    parameters={"type": "object",
                                "properties": {"text": {"type": "string"}}})
    def echo(text: str) -> str:
        return text

    got = []
    loop = AgentLoop(llm=TwoCallLLM(),
                     context=ContextManager(system_message="t"),
                     tools=tools, max_turns=3,
                     usage_sink=lambda u, lc, el, st: got.append((u, lc, el, st)))
    list(loop.run_stream("hi"))
    assert len(got) == 1, f"sink 应恰一次: {len(got)}"
    total, last_call, _elapsed, steps = got[0]
    assert total.input_tokens == 150 and total.output_tokens == 15, \
        (total.input_tokens, total.output_tokens)
    assert last_call is not None and last_call.input_tokens == 50, \
        "last_call 应为末次单调用"
    # 逐次 usage 留档（2026-10-11 多轨计费——非线性定价必须逐次算钱）
    assert len(steps) == 2 and steps[-1].input_tokens == 50, \
        f"step_usages 应为 2 条逐次记录: {steps}"

    class NoUsageLLM:
        def stream(self, messages, tools=None, capabilities=None):
            yield StreamEvent(type="text", delta="hi")
            yield StreamEvent(type="done")

        def complete(self, *a, **k):
            return ("hi", None, None, None, None)

    got2 = []
    loop2 = AgentLoop(llm=NoUsageLLM(),
                      context=ContextManager(system_message="t"),
                      tools=ToolRegistry(), max_turns=2,
                      usage_sink=lambda u, lc, el, st: got2.append(u))
    list(loop2.run_stream("hi"))
    assert got2 == [], "无 usage 的回合不应通知 sink"
    print("✅ usage_sink 每回合恰一次（累计/last_call/逐次 steps；无 usage 不通知）")


def test_step_ready_after_assistant_durable():
    """G1-G3：step_ready 在 assistant 事件 durable 后发出；字段/顺序/单次 usage。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.types import StreamEvent, Usage

    class TwoCallLLM:
        def __init__(self):
            self.calls = 0

        def stream(self, messages, tools=None, capabilities=None):
            self.calls += 1
            if self.calls == 1:
                yield StreamEvent(type="tool_call", tool_call={
                    "id": "c1", "name": "echo",
                    "arguments": {"text": "x"}})
                yield StreamEvent(type="done", usage=Usage(
                    input_tokens=100, output_tokens=10))
            else:
                yield StreamEvent(type="text", delta="ok")
                yield StreamEvent(type="done", usage=Usage(
                    input_tokens=50, output_tokens=5))

    tools = ToolRegistry()

    @tools.register(name="echo", description="echo",
                    parameters={"type": "object",
                                "properties": {"text": {"type": "string"}}})
    def echo(text: str) -> str:
        return text

    ctx = ContextManager(system_message="t")
    sink = []
    loop = AgentLoop(llm=TwoCallLLM(), context=ctx, tools=tools, max_turns=0,
                     usage_sink=lambda u, lc, el, st: sink.append((u, st)))

    def _assistants():
        return [e for e in ctx.events if e.kind == "turn"
                and (e.payload.get("turn") or {}).get("role") == "assistant"]

    events = []
    durable_at = []
    for ev in loop.run_stream("hi"):
        events.append(ev)
        if ev.type == "step_ready":
            # 顺序断言：收到通知时对应 assistant 已 durable。
            durable_at.append((len(_assistants()), ev.extra["assistant_event_id"]))

    seq = [e.type for e in events]
    assert seq == ["tool_call", "usage", "step_ready", "tool_result",
                   "text", "usage", "step_ready", "done"], seq
    steps = [e for e in events if e.type == "step_ready"]
    assert len(steps) == 2, steps
    assistants = _assistants()
    assert len(assistants) == 2, assistants
    assert durable_at == [(1, assistants[0].event_id),
                          (2, assistants[1].event_id)], durable_at

    first, terminal = steps
    assert first.extra == {
        "step_id": f"{assistants[0].event_id}:0", "step_index": 0,
        "assistant_event_id": assistants[0].event_id, "turn_id": None}
    assert terminal.extra == {
        "step_id": f"{assistants[1].event_id}:1", "step_index": 1,
        "assistant_event_id": assistants[1].event_id,
        "turn_id": assistants[1].event_id}
    assert first.usage.input_tokens == 100 and first.usage.output_tokens == 10
    # G2：terminal usage = 最后一次调用（50/5），不是轮累计（150/15）。
    assert terminal.usage.input_tokens == 50 and terminal.usage.output_tokens == 5
    done = events[-1]
    assert done.usage.input_tokens == 150 and done.usage.output_tokens == 15
    # 无成本字段：通知只引用 EventLog；成本真源是 cost.steps。
    assert all("cost" not in e.extra and "pricing" not in e.extra
               for e in steps)
    # 成本记账仍恰一次（step_ready 不重复计）。
    assert len(sink) == 1 and sink[0][0].input_tokens == 150, sink
    assert [u.output_tokens for u in sink[0][1]] == [10, 5], sink
    print("✅ step_ready：assistant durable 后顺序/字段（terminal=last_call）")


def test_step_ready_terminal_without_new_step_is_silent():
    """终态 assistant 无新 step（本次调用无 done usage）⇒ 不发重复 step_ready。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.types import StreamEvent, Usage

    class ToolThenNoUsageLLM:
        def __init__(self):
            self.calls = 0

        def stream(self, messages, tools=None, capabilities=None):
            self.calls += 1
            if self.calls == 1:
                yield StreamEvent(type="tool_call", tool_call={
                    "id": "c1", "name": "noop", "arguments": {}})
                yield StreamEvent(type="done", usage=Usage(
                    input_tokens=100, output_tokens=10))
            else:
                yield StreamEvent(type="text", delta="ok")
                yield StreamEvent(type="done")   # 无 usage：不产生新 step

    tools = ToolRegistry()

    @tools.register(name="noop", description="noop",
                    parameters={"type": "object", "properties": {}})
    def noop() -> str:
        return "ok"

    ctx = ContextManager(system_message="t")
    events = list(AgentLoop(llm=ToolThenNoUsageLLM(), context=ctx,
                            tools=tools, max_turns=0).run_stream("hi"))
    assert [e.type for e in events] == [
        "tool_call", "usage", "step_ready", "tool_result", "text", "done"], \
        [e.type for e in events]
    steps = [e for e in events if e.type == "step_ready"]
    assistants = [e for e in ctx.events if e.kind == "turn"
                  and (e.payload.get("turn") or {}).get("role") == "assistant"]
    assert len(assistants) == 2, assistants
    assert len(steps) == 1, [e.extra for e in steps]
    assert steps[0].extra["assistant_event_id"] == assistants[0].event_id
    assert steps[0].extra["turn_id"] is None
    assert not [e for e in steps
                if e.extra["assistant_event_id"] == assistants[-1].event_id], \
        "终态无新 step 不得重发 step_ready"
    print("✅ 终态无新 step 不发 step_ready（不复制既有 step）")


def test_max_turns_unlimited_and_notice():
    """路线 A：max_turns=0 = 不限制（超旧默认继续；无触顶 done）；进度提示按阈值。"""
    from deeparche.core.loop import AgentLoop
    from deeparche.core.context import ContextManager
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.types import StreamEvent

    calls = {"n": 0}

    class MockLLM:
        def stream(self, messages, tools=None, capabilities=None):
            calls["n"] += 1
            if calls["n"] <= 3:
                yield StreamEvent(type="tool_call", tool_call={
                    "id": f"c{calls['n']}", "name": "noop", "arguments": {}})
            else:
                yield StreamEvent(type="text", delta="done")
            yield StreamEvent(type="done")

    tools = ToolRegistry()

    @tools.register(name="noop", description="noop",
                    parameters={"type": "object", "properties": {}})
    def noop() -> str:
        return "ok"

    loop = AgentLoop(llm=MockLLM(), context=ContextManager(system_message="t"),
                     tools=tools, max_turns=0, turn_notice_every=2)
    events = list(loop.run_stream("go"))
    assert calls["n"] == 4, calls          # 3 工具轮 + 1 收尾（旧默认 3 已截断）
    assert not any(e.type == "done" and "Max turns" in (e.content or "")
                   for e in events), "不限模式不得触顶"
    notices = [e for e in events if e.type == "warn" and "轮工具循环" in (e.delta or "")]
    assert len(notices) >= 1, [e.type for e in events]

    # 上限模式仍生效
    calls["n"] = 0
    loop2 = AgentLoop(llm=MockLLM(), context=ContextManager(system_message="t2"),
                      tools=tools, max_turns=2)
    events2 = list(loop2.run_stream("go"))
    assert any(e.type == "done" and "Max turns (2)" in (e.content or "")
               for e in events2), [e.type for e in events2]
    assert calls["n"] == 2, calls
    print("✅ 轮次不限（超默认继续 + 进度提示）与上限模式（触顶显式 done）")


def _deny_fixture_llm():
    """单次工具调用的假 LLM（D2 用例共用——工具名 danger）。"""
    from deeparche.core.types import StreamEvent

    class OneCallLLM:
        def stream(self, messages, tools=None, capabilities=None):
            yield StreamEvent(type="tool_call", tool_call={
                "id": "c1", "name": "danger", "arguments": {}})
            yield StreamEvent(type="done")

    return OneCallLLM()


def test_close_during_confirm_request_seals_batch():
    """OUT-000244 A：审批等待中 close ⇒ 批次补 TOOL_CANCELLED，会话可继续。"""
    import warnings
    from deeparche.core.context import TOOL_ABORTED_TEXT
    from deeparche.core.errors import TOOL_CANCELLED
    from deeparche.core.loop import AgentLoop
    from deeparche.core.context import ContextManager

    ctx = ContextManager(system_message="s")
    loop = AgentLoop(
        llm=_deny_fixture_llm(), context=ctx, tools=_danger_registry(),
        max_turns=2,
        safety_checker=lambda name, resources: ("ask", "需审批"),
        approval=DenyPort())

    gen = loop.run_stream("go")
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        for ev in gen:
            if ev.type == "confirm_request":
                break
        else:
            raise AssertionError("未到达 confirm_request")
        gen.close()  # 消费者弃流——核心 finalizer 必须闭合批次
    assert any("补写 1 条取消结果" in str(w.message) for w in caught), \
        [str(w.message) for w in caught]

    turns = ctx.turns
    assert [(t.role, [p.type for p in t.parts]) for t in turns] == [
        ("user", ["text"]), ("assistant", ["tool_call"]),
        ("tool", ["tool_result"])], turns
    tool_part = turns[-1].parts[0]
    assert tool_part.tool_call_id == "c1", tool_part
    assert tool_part.error_code == TOOL_CANCELLED, tool_part
    assert tool_part.tool_result == TOOL_ABORTED_TEXT, tool_part
    ctx.build_request()  # 不抛（配对有效）
    ctx.add_user("next")
    assert ctx.turns[-1].role == "user"
    ctx.build_request()
    print("✅ close during confirm：补取消结果 + 下一 user 可追加（配对所有效）")


def test_seal_after_partial_results_seals_remaining():
    """OUT-000244 B：已有部分结果时只补缺失 id，不重复已有结果。"""
    from deeparche.core.context import (ContextManager, TOOL_ABORTED_TEXT)
    from deeparche.core.errors import TOOL_CANCELLED
    from deeparche.core.types import Part, Turn

    ctx = ContextManager(system_message="s")
    ctx.add_user("u")
    ctx.add_assistant(Turn(role="assistant", parts=[
        Part(type="tool_call", tool_call_id="c1", tool_name="t1",
             tool_arguments={}),
        Part(type="tool_call", tool_call_id="c2", tool_name="t2",
             tool_arguments={}),
    ]))
    ctx.add_tool_result("c1", "t1", "ok")

    ids = ctx.close_batch("test-partial")
    assert ids == ["c2"], ids
    results = [p for t in ctx.turns for p in t.parts
               if p.type == "tool_result"]
    assert len(results) == 2, results
    assert results[0].tool_result == "ok", results[0]
    assert results[1].tool_result == TOOL_ABORTED_TEXT, results[1]
    assert results[1].error_code == TOOL_CANCELLED, results[1]
    assert ctx.close_batch("again") == []
    print("✅ partial results：只补缺失 id（已有结果不重复）")


def test_finalizer_is_idempotent():
    """OUT-000244：同一批次重复收口不产生第二条结果。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.types import Part, Turn

    ctx = ContextManager(system_message="s")
    ctx.add_user("u")
    ctx.add_assistant(Turn(role="assistant", parts=[
        Part(type="tool_call", tool_call_id="c9", tool_name="t",
             tool_arguments={}),
    ]))
    assert ctx.close_batch("first") == ["c9"]
    assert ctx.close_batch("second") == []
    assert sum(1 for t in ctx.turns for p in t.parts
               if p.type == "tool_result") == 1
    print("✅ finalizer 幂等：重复收口零重复结果")


def test_normal_turn_no_synthetic():
    """OUT-000244：正常完成（工具已全部结果）零补写。"""
    from deeparche.core.context import (ContextManager, TOOL_ABORTED_TEXT)
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.types import StreamEvent

    reg = ToolRegistry()

    @reg.register(name="noop", description="noop",
                  parameters={"type": "object", "properties": {}})
    def noop() -> str:
        return "ok"

    class OneCallLLM:
        def __init__(self):
            self.n = 0

        def stream(self, messages, tools=None, capabilities=None):
            self.n += 1
            if self.n == 1:
                yield StreamEvent(type="tool_call", tool_call={
                    "id": "c1", "name": "noop", "arguments": {}})
            else:
                yield StreamEvent(type="text", delta="done")
            yield StreamEvent(type="done")

    ctx = ContextManager(system_message="s")
    loop = AgentLoop(llm=OneCallLLM(), context=ctx, tools=reg, max_turns=2)
    list(loop.run_stream("go"))
    texts = [p.tool_result for t in ctx.turns for p in t.parts
             if p.type == "tool_result"]
    assert texts == ["ok"], texts
    assert TOOL_ABORTED_TEXT not in (texts or []), texts
    print("✅ 正常回合：无 synthetic 取消结果")


def test_add_user_seals_tail_open_batch():
    """OUT-000244/245：尾部 open 批次在 add_user 前闭合（tool 在 user 前）。"""
    from deeparche.core.context import (ContextManager, TOOL_ABORTED_TEXT)
    from deeparche.core.errors import TOOL_CANCELLED
    from deeparche.core.types import Part, Turn

    ctx = ContextManager(system_message="s")
    ctx.add_user("old")
    ctx.add_assistant(Turn(role="assistant", parts=[
        Part(type="tool_call", tool_call_id="legacy1", tool_name="t",
             tool_arguments={}),
    ]))
    ctx.add_user("next")
    assert [t.role for t in ctx.turns] == ["user", "assistant", "tool", "user"]
    tool_part = ctx.turns[2].parts[0]
    assert tool_part.tool_call_id == "legacy1"
    assert tool_part.tool_result == TOOL_ABORTED_TEXT
    assert tool_part.error_code == TOOL_CANCELLED
    ctx.build_request()  # 尾部 open 自愈后可发送
    print("✅ add_user 边界：尾部 open 自愈（tool 在 user 之前）")


def test_add_user_rejects_interleaved_legacy():
    """OUT-000245 S3：assistant->user 插队 ⇒ 拒绝追加，要求显式 recovery。"""
    from deeparche.core.context import (ContextManager, RecoveryRequired)
    from deeparche.core.types import Part, Turn

    ctx = ContextManager(system_message="s")
    ctx.reset_with_turns([
        Turn(role="user", parts=[Part(type="text", text="old")]),
        Turn(role="assistant", parts=[Part(
            type="tool_call", tool_call_id="c1", tool_name="t",
            tool_arguments={})]),
        Turn(role="user", parts=[Part(type="text", text="poison")]),
    ])
    before = len(ctx.events)
    try:
        ctx.add_user("third")
    except RecoveryRequired as exc:
        assert "recover_interrupted_turn" in str(exc)
    else:
        raise AssertionError("插队历史必须拒绝 add_user")
    assert len(ctx.events) == before, "拒绝时不得追加任何事件"
    print("✅ add_user 插队历史：拒绝追加（要求显式 recovery）")


def test_recover_interleaved_legacy_resets_timeline():
    """OUT-000245 S5：插队历史显式 recovery => tool 在 assistant 后、user 前。"""
    from deeparche.core.context import (ContextManager, TOOL_ABORTED_TEXT)
    from deeparche.core.errors import TOOL_CANCELLED
    from deeparche.core.types import Part, Turn

    ctx = ContextManager(system_message="s")
    ctx.reset_with_turns([
        Turn(role="user", parts=[Part(type="text", text="old")]),
        Turn(role="assistant", parts=[Part(
            type="tool_call", tool_call_id="c1", tool_name="t",
            tool_arguments={})]),
        Turn(role="user", parts=[Part(type="text", text="poison")]),
    ])
    reports = ctx.recover_interrupted_turn()
    assert any(r["action"] == "synthetic" and r.get("tool_call_id") == "c1"
               for r in reports), reports
    assert [t.role for t in ctx.turns] == ["user", "assistant", "tool", "user"]
    tool_part = ctx.turns[2].parts[0]
    assert tool_part.tool_call_id == "c1"
    assert tool_part.tool_result == TOOL_ABORTED_TEXT
    assert tool_part.error_code == TOOL_CANCELLED
    assert ctx.turns[-1].text == "poison", "原 user 必须保留在恢复后的时间线"
    ctx.build_request()
    ctx.add_user("after-recovery")
    ctx.build_request()
    print("✅ recovery：插队历史 reset 为修正时间线 + 可继续对话")


def test_recover_reports_usage_reset():
    """OUT-000248 S7：reset recovery 报告显式统计 usage/sent 重置。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.types import Part, Turn

    ctx = ContextManager(system_message="s")
    ctx.reset_with_turns([
        Turn(role="user", parts=[Part(type="text", text="old")]),
        Turn(role="assistant", parts=[Part(
            type="tool_call", tool_call_id="c1", tool_name="t",
            tool_arguments={})]),
        Turn(role="user", parts=[Part(type="text", text="poison")]),
    ])
    ctx._usage["evt-x"] = {"prompt_tokens": 1, "completion_tokens": 2}
    ctx._sent_ids.add("evt-x")
    ctx._delivered_ids.add("evt-y")
    reports = ctx.recover_interrupted_turn()
    reset = [r for r in reports if r["action"] == "usage_reset"]
    assert reset, reports
    assert reset[0]["usage_entries"] == 1, reset[0]
    assert reset[0]["sent_reset"] >= 1, reset[0]
    assert reset[0]["delivered_reset"] >= 1, reset[0]
    ctx.build_request()
    print("✅ recovery usage/sent 契约：报告显式统计（不静默清空）")


def test_recover_moves_existing_late_result_before_user():
    """OUT-000245 S5：已插队但结果已存在 => 移动到 assistant 后，不重复。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.types import Part, Turn

    ctx = ContextManager(system_message="s")
    ctx.reset_with_turns([
        Turn(role="user", parts=[Part(type="text", text="old")]),
        Turn(role="assistant", parts=[Part(
            type="tool_call", tool_call_id="c1", tool_name="t",
            tool_arguments={})]),
        Turn(role="user", parts=[Part(type="text", text="poison")]),
        Turn(role="tool", parts=[Part(
            type="tool_result", tool_call_id="c1", tool_name="t",
            tool_result="real-result")]),
    ])
    reports = ctx.recover_interrupted_turn()
    assert any(r["action"] == "moved_late_result" for r in reports), reports
    assert [t.role for t in ctx.turns] == ["user", "assistant", "tool", "user"]
    assert ctx.turns[2].parts[0].tool_result == "real-result", ctx.turns[2]
    assert sum(1 for t in ctx.turns for p in t.parts
               if p.type == "tool_result") == 1
    ctx.build_request()
    print("✅ recovery：已有迟到结果移动到正确位置（不重复）")


def test_recover_duplicate_tool_result_dedup():
    """OUT-000246 S1：同一 call_id 重复结果 first-wins，recovery 不返回 []。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.types import Part, Turn

    ctx = ContextManager(system_message="s")
    ctx.reset_with_turns([
        Turn(role="user", parts=[Part(type="text", text="u")]),
        Turn(role="assistant", parts=[Part(
            type="tool_call", tool_call_id="c1", tool_name="t",
            tool_arguments={})]),
        Turn(role="tool", parts=[Part(
            type="tool_result", tool_call_id="c1", tool_name="t",
            tool_result="first")]),
        Turn(role="tool", parts=[Part(
            type="tool_result", tool_call_id="c1", tool_name="t",
            tool_result="duplicate")]),
        Turn(role="user", parts=[Part(type="text", text="next")]),
    ])
    reports = ctx.recover_interrupted_turn()
    assert reports, "duplicate recovery 不得返回 []"
    assert any(r["action"] == "dropped_duplicate_result"
               and "c1" in r["tool_call_ids"] for r in reports), reports
    assert [t.role for t in ctx.turns] == ["user", "assistant", "tool", "user"]
    assert ctx.turns[2].parts[0].tool_result == "first", ctx.turns[2]
    assert sum(1 for t in ctx.turns for p in t.parts
               if p.type == "tool_result") == 1
    ctx.build_request()
    ctx.add_user("after")
    ctx.build_request()
    assert ctx.active_batch is None or ctx.active_batch.state == "closed"
    print("✅ duplicate recovery：first-wins + 报告非空 + build/add_user 通过")


def test_recover_duplicate_after_user():
    """OUT-000246：重复结果在 user 后 ⇒ 首条移前，重复条丢弃。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.types import Part, Turn

    ctx = ContextManager(system_message="s")
    ctx.reset_with_turns([
        Turn(role="user", parts=[Part(type="text", text="u")]),
        Turn(role="assistant", parts=[Part(
            type="tool_call", tool_call_id="c1", tool_name="t",
            tool_arguments={})]),
        Turn(role="user", parts=[Part(type="text", text="poison")]),
        Turn(role="tool", parts=[Part(
            type="tool_result", tool_call_id="c1", tool_name="t",
            tool_result="first-late")]),
        Turn(role="tool", parts=[Part(
            type="tool_result", tool_call_id="c1", tool_name="t",
            tool_result="dup-late")]),
    ])
    reports = ctx.recover_interrupted_turn()
    assert any(r["action"] == "dropped_duplicate_result" for r in reports)
    assert [t.role for t in ctx.turns] == ["user", "assistant", "tool", "user"]
    assert ctx.turns[2].parts[0].tool_result == "first-late"
    assert sum(1 for t in ctx.turns for p in t.parts
               if p.type == "tool_result") == 1
    ctx.build_request()
    print("✅ duplicate after user：首条移前 + 重复条丢弃")


def test_recover_duplicate_and_missing():
    """OUT-000246：c1 重复 + c2 缺失 ⇒ c1 唯一 + c2 synthetic。"""
    from deeparche.core.context import (ContextManager, TOOL_ABORTED_TEXT)
    from deeparche.core.errors import TOOL_CANCELLED
    from deeparche.core.types import Part, Turn

    ctx = ContextManager(system_message="s")
    ctx.reset_with_turns([
        Turn(role="user", parts=[Part(type="text", text="u")]),
        Turn(role="assistant", parts=[
            Part(type="tool_call", tool_call_id="c1", tool_name="t1",
                 tool_arguments={}),
            Part(type="tool_call", tool_call_id="c2", tool_name="t2",
                 tool_arguments={}),
        ]),
        Turn(role="tool", parts=[Part(
            type="tool_result", tool_call_id="c1", tool_name="t1",
            tool_result="one")]),
        Turn(role="tool", parts=[Part(
            type="tool_result", tool_call_id="c1", tool_name="t1",
            tool_result="dup")]),
        Turn(role="user", parts=[Part(type="text", text="next")]),
    ])
    reports = ctx.recover_interrupted_turn()
    assert any(r["action"] == "dropped_duplicate_result" for r in reports)
    assert any(r["action"] == "synthetic" and r.get("tool_call_id") == "c2"
               for r in reports), reports
    assert [t.role for t in ctx.turns] == ["user", "assistant", "tool", "tool",
                                           "user"]
    results = [p for t in ctx.turns for p in t.parts
               if p.type == "tool_result"]
    assert len(results) == 2, results
    assert results[0].tool_call_id == "c1" and results[0].tool_result == "one"
    assert results[1].tool_call_id == "c2"
    assert results[1].tool_result == TOOL_ABORTED_TEXT
    assert results[1].error_code == TOOL_CANCELLED
    ctx.build_request()
    print("✅ duplicate + missing：c1 唯一 + c2 synthetic（build 通过）")


def test_recover_mixed_known_unknown_result():
    """OUT-000247 S1/S2：同 turn known + unknown ⇒ 保留 known、剔除 unknown。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.types import Part, Turn

    ctx = ContextManager(system_message="s")
    ctx.reset_with_turns([
        Turn(role="user", parts=[Part(type="text", text="u")]),
        Turn(role="assistant", parts=[Part(
            type="tool_call", tool_call_id="c1", tool_name="t",
            tool_arguments={})]),
        Turn(role="tool", parts=[
            Part(type="tool_result", tool_call_id="c1", tool_name="t",
                 tool_result="one"),
            Part(type="tool_result", tool_call_id="cx", tool_name="x",
                 tool_result="orphan"),
        ]),
        Turn(role="user", parts=[Part(type="text", text="next")]),
    ])
    reports = ctx.recover_interrupted_turn()
    assert reports, "mixed unknown recovery 不得返回 []"
    assert any(r["action"] == "dropped_unknown_result"
               and "cx" in r["tool_call_ids"] for r in reports), reports
    assert [t.role for t in ctx.turns] == ["user", "assistant", "tool", "user"]
    results = [p for t in ctx.turns for p in t.parts
               if p.type == "tool_result"]
    assert len(results) == 1, results
    assert results[0].tool_call_id == "c1" and results[0].tool_result == "one"
    ctx.build_request()
    ctx.add_user("after")
    ctx.build_request()
    print("✅ mixed known/unknown：c1 保留、cx 剔除、build/add_user 通过")


def test_recover_unknown_after_user():
    """OUT-000247：unknown part 在 user 后，仍剔除；known 移前。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.types import Part, Turn

    ctx = ContextManager(system_message="s")
    ctx.reset_with_turns([
        Turn(role="user", parts=[Part(type="text", text="u")]),
        Turn(role="assistant", parts=[Part(
            type="tool_call", tool_call_id="c1", tool_name="t",
            tool_arguments={})]),
        Turn(role="user", parts=[Part(type="text", text="poison")]),
        Turn(role="tool", parts=[
            Part(type="tool_result", tool_call_id="c1", tool_name="t",
                 tool_result="late-one"),
            Part(type="tool_result", tool_call_id="cx", tool_name="x",
                 tool_result="late-orphan"),
        ]),
    ])
    reports = ctx.recover_interrupted_turn()
    assert any(r["action"] == "dropped_unknown_result" for r in reports)
    assert [t.role for t in ctx.turns] == ["user", "assistant", "tool", "user"]
    results = [p for t in ctx.turns for p in t.parts
               if p.type == "tool_result"]
    assert len(results) == 1 and results[0].tool_result == "late-one"
    ctx.build_request()
    print("✅ unknown after user：known 移前、unknown 剔除")


def test_recover_unknown_and_missing():
    """OUT-000247：c1 known + cx unknown + c2 missing ⇒ c1 + c2 synthetic。"""
    from deeparche.core.context import (ContextManager, TOOL_ABORTED_TEXT)
    from deeparche.core.errors import TOOL_CANCELLED
    from deeparche.core.types import Part, Turn

    ctx = ContextManager(system_message="s")
    ctx.reset_with_turns([
        Turn(role="user", parts=[Part(type="text", text="u")]),
        Turn(role="assistant", parts=[
            Part(type="tool_call", tool_call_id="c1", tool_name="t1",
                 tool_arguments={}),
            Part(type="tool_call", tool_call_id="c2", tool_name="t2",
                 tool_arguments={}),
        ]),
        Turn(role="tool", parts=[
            Part(type="tool_result", tool_call_id="c1", tool_name="t1",
                 tool_result="one"),
            Part(type="tool_result", tool_call_id="cx", tool_name="x",
                 tool_result="orphan"),
        ]),
        Turn(role="user", parts=[Part(type="text", text="next")]),
    ])
    reports = ctx.recover_interrupted_turn()
    assert any(r["action"] == "dropped_unknown_result" for r in reports)
    assert any(r["action"] == "synthetic" and r.get("tool_call_id") == "c2"
               for r in reports), reports
    results = [p for t in ctx.turns for p in t.parts
               if p.type == "tool_result"]
    assert len(results) == 2, results
    assert results[0].tool_call_id == "c1" and results[0].tool_result == "one"
    assert results[1].tool_call_id == "c2"
    assert results[1].tool_result == TOOL_ABORTED_TEXT
    assert results[1].error_code == TOOL_CANCELLED
    ctx.build_request()
    print("✅ unknown + missing：c1 保留 + c2 synthetic（build 通过）")


def test_recover_unknown_only_turn():
    """OUT-000247：仅 unknown 的 tool turn 仍按 orphan 整条移除。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.types import Part, Turn

    ctx = ContextManager(system_message="s")
    ctx.reset_with_turns([
        Turn(role="user", parts=[Part(type="text", text="u")]),
        Turn(role="assistant", parts=[Part(type="text", text="a")]),
        Turn(role="tool", parts=[Part(
            type="tool_result", tool_call_id="cx", tool_name="x",
            tool_result="orphan")]),
        Turn(role="user", parts=[Part(type="text", text="next")]),
    ])
    reports = ctx.recover_interrupted_turn()
    assert any(r["action"] == "dropped_orphan_turn" for r in reports), reports
    assert [t.role for t in ctx.turns] == ["user", "assistant", "user"]
    ctx.build_request()
    print("✅ unknown-only turn：整条移除（orphan 行为保持）")


def test_recover_clean_history_returns_empty():
    """OUT-000246：正常历史 recovery 仍返回 []。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.types import Part, Turn

    ctx = ContextManager(system_message="s")
    ctx.add_user("u")
    ctx.add_assistant(Turn(role="assistant", parts=[Part(
        type="tool_call", tool_call_id="c1", tool_name="t",
        tool_arguments={})]))
    ctx.add_tool_result("c1", "t", "ok")
    ctx.add_user("next")
    assert ctx.recover_interrupted_turn() == []
    assert ctx.last_recovery == []
    print("✅ 正常历史 recovery：[]（不产生虚假报告）")


def test_recover_clean_two_batches_is_noop():
    """OUT-000248 P0：clean 两批次 recover 必须 no-op（不误判 unknown）。"""
    from deeparche.core.context import ContextManager, scan_tool_batches
    from deeparche.core.types import Part, Turn

    ctx = ContextManager(system_message="s")
    ctx.add_user("u1")
    ctx.add_assistant(Turn(role="assistant", parts=[Part(
        type="tool_call", tool_call_id="c1", tool_name="t",
        tool_arguments={})]))
    ctx.add_tool_result("c1", "t", "r1")
    ctx.add_user("u2")
    ctx.add_assistant(Turn(role="assistant", parts=[Part(
        type="tool_call", tool_call_id="c2", tool_name="t",
        tool_arguments={})]))
    ctx.add_tool_result("c2", "t", "r2")
    views = scan_tool_batches(ctx.turns)
    assert [v.state for v in views] == ["closed", "closed"], views
    assert ctx.recover_interrupted_turn() == []
    assert ctx.last_recovery == []
    assert [t.role for t in ctx.turns] == [
        "user", "assistant", "tool", "user", "assistant", "tool"]
    ctx.build_request()
    print("✅ clean 两批次：scan closed + recovery no-op")


def test_resume_clean_multi_tool_batches_build_ok():
    """OUT-000248 P0：clean 多批次 resume build 通过（rebuild_core 单源）。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.types import Part, Turn
    from deeparche.orch.resume import rebuild_core

    old = ContextManager(system_message="SYS")
    for n in ("1", "2", "3"):
        old.add_user(f"u{n}")
        old.add_assistant(Turn(role="assistant", parts=[Part(
            type="tool_call", tool_call_id=f"c{n}", tool_name="t",
            tool_arguments={})]))
        old.add_tool_result(f"c{n}", "t", f"r{n}")
    loaded = {"system_prompt": "SYS",
              "events": [e.to_dict() for e in old.events],
              "checkpoint": {}}
    reg = ToolRegistry()
    loop = AgentLoop(llm=None, context=old, tools=reg, max_turns=2)
    new_ctx, _ = rebuild_core(loaded, [], 0, loop=loop, tools=reg)
    assert new_ctx.last_recovery == [], new_ctx.last_recovery
    assert len(new_ctx.turns) == 9, len(new_ctx.turns)
    new_ctx.build_request()
    print("✅ clean 多批次 resume：recovery [] + build 通过")


def test_scan_clean_multi_batches_closed():
    """OUT-000249：clean 多批次 state 纯派生为 closed。"""
    from deeparche.core.context import ContextManager, scan_tool_batches
    from deeparche.core.types import Part, Turn

    ctx = ContextManager(system_message="s")
    turns = []
    for n in ("1", "2", "3"):
        turns.append(Turn(role="user", parts=[Part(type="text", text=f"u{n}")]))
        turns.append(Turn(role="assistant", parts=[Part(
            type="tool_call", tool_call_id=f"c{n}", tool_name="t",
            tool_arguments={})]))
        turns.append(Turn(role="tool", parts=[Part(
            type="tool_result", tool_call_id=f"c{n}", tool_name="t",
            tool_result=f"r{n}")]))
    ctx.reset_with_turns(turns)
    views = scan_tool_batches(ctx.turns)
    assert [v.state for v in views] == ["closed", "closed", "closed"], views
    print("✅ scan：clean 多批次全部 closed（纯派生）")


def _late_after_new_assistant_turns():
    from deeparche.core.types import Part, Turn
    return [
        Turn(role="user", parts=[Part(type="text", text="u")]),
        Turn(role="assistant", parts=[Part(
            type="tool_call", tool_call_id="c1", tool_name="t",
            tool_arguments={})]),
        Turn(role="tool", parts=[Part(
            type="tool_result", tool_call_id="c1", tool_name="t",
            tool_result="r1")]),
        Turn(role="assistant", parts=[Part(
            type="tool_call", tool_call_id="c2", tool_name="t",
            tool_arguments={})]),
        Turn(role="tool", parts=[Part(
            type="tool_result", tool_call_id="c1", tool_name="t",
            tool_result="late-duplicate")]),
        Turn(role="tool", parts=[Part(
            type="tool_result", tool_call_id="c2", tool_name="t",
            tool_result="r2")]),
        Turn(role="user", parts=[Part(type="text", text="next")]),
    ]


def test_scan_late_after_new_assistant_is_corrupt():
    """OUT-000249：新 assistant 后的 late 结果使旧批次最终 corrupt。"""
    from deeparche.core.context import ContextManager, scan_tool_batches

    ctx = ContextManager(system_message="s")
    ctx.reset_with_turns(_late_after_new_assistant_turns())
    views = scan_tool_batches(ctx.turns)
    assert [v.state for v in views] == ["corrupt", "closed"], views
    assert views[0].late and views[0].duplicates, views[0]
    print("✅ scan：late-after-new-assistant ⇒ 旧批次 corrupt")


def test_scan_duplicate_after_new_assistant_is_corrupt():
    """OUT-000249：新 assistant 后的 duplicate 结果使旧批次最终 corrupt。"""
    from deeparche.core.context import ContextManager, scan_tool_batches

    ctx = ContextManager(system_message="s")
    ctx.reset_with_turns(_late_after_new_assistant_turns())
    views = scan_tool_batches(ctx.turns)
    assert views[0].duplicates == (4,), views[0]
    assert views[0].state == "corrupt", views[0]
    print("✅ scan：duplicate-after-new-assistant ⇒ 旧批次 corrupt")


def test_add_user_rejects_earlier_corrupt_batch():
    """OUT-000249：更早 corrupt + 最后 closed ⇒ add_user 仍拒绝。"""
    from deeparche.core.context import ContextManager, RecoveryRequired

    ctx = ContextManager(system_message="s")
    ctx.reset_with_turns(_late_after_new_assistant_turns())
    before = len(ctx.events)
    try:
        ctx.add_user("third")
    except RecoveryRequired:
        pass
    else:
        raise AssertionError("早期 corrupt 必须被 add_user 拒绝")
    assert len(ctx.events) == before
    print("✅ add_user：早期 corrupt 不被最后 closed 掩盖")


def test_recover_late_after_new_assistant_build_ok():
    """OUT-000249：late-after-new-assistant recovery 后 build 通过。"""
    from deeparche.core.context import ContextManager

    ctx = ContextManager(system_message="s")
    ctx.reset_with_turns(_late_after_new_assistant_turns())
    reports = ctx.recover_interrupted_turn()
    assert any(r["action"] in ("moved_late_result",
                               "dropped_duplicate_result") for r in reports)
    assert [t.role for t in ctx.turns] == [
        "user", "assistant", "tool", "assistant", "tool", "user"]
    ctx.build_request()
    ctx.add_user("after")
    ctx.build_request()
    print("✅ recovery：late-after-new-assistant 修正 + build/add_user 通过")


def test_recover_duplicate_after_new_assistant_build_ok():
    """OUT-000249：duplicate-after-new-assistant recovery 后 build 通过。"""
    from deeparche.core.context import ContextManager

    ctx = ContextManager(system_message="s")
    ctx.reset_with_turns(_late_after_new_assistant_turns())
    reports = ctx.recover_interrupted_turn()
    assert any(r["action"] == "dropped_duplicate_result" for r in reports)
    assert sum(1 for t in ctx.turns for p in t.parts
               if p.type == "tool_result" and p.tool_call_id == "c1") == 1
    ctx.build_request()
    print("✅ recovery：duplicate-after-new-assistant 去重 + build 通过")


def test_scan_cross_batch_tool_turn_assigns_owner():
    """OUT-000249：同一 tool turn 的 c1/c2 按 owner 归属，不整批误判。"""
    from deeparche.core.context import ContextManager, scan_tool_batches
    from deeparche.core.types import Part, Turn

    ctx = ContextManager(system_message="s")
    ctx.reset_with_turns([
        Turn(role="user", parts=[Part(type="text", text="u")]),
        Turn(role="assistant", parts=[Part(
            type="tool_call", tool_call_id="c1", tool_name="t",
            tool_arguments={})]),
        Turn(role="assistant", parts=[Part(
            type="tool_call", tool_call_id="c2", tool_name="t",
            tool_arguments={})]),
        Turn(role="tool", parts=[
            Part(type="tool_result", tool_call_id="c1", tool_name="t",
                 tool_result="r1"),
            Part(type="tool_result", tool_call_id="c2", tool_name="t",
                 tool_result="r2"),
        ]),
        Turn(role="user", parts=[Part(type="text", text="next")]),
    ])
    views = scan_tool_batches(ctx.turns)
    assert [v.result_ids for v in views] == [frozenset({"c1"}),
                                            frozenset({"c2"})], views
    assert views[0].state == "corrupt" and views[0].late, views[0]
    assert views[1].state == "closed", views[1]
    reports = ctx.recover_interrupted_turn()
    assert reports, reports
    assert [t.role for t in ctx.turns] == [
        "user", "assistant", "tool", "assistant", "tool", "user"]
    ctx.build_request()
    print("✅ scan：cross-batch tool turn 按 call_id 归属 owner（recovery build 通过）")


def test_scan_unknown_mixed_known():
    """OUT-000249：mixed known/unknown 在扫描 facts 中可见。"""
    from deeparche.core.context import ContextManager, scan_tool_batches
    from deeparche.core.types import Part, Turn

    ctx = ContextManager(system_message="s")
    ctx.reset_with_turns([
        Turn(role="user", parts=[Part(type="text", text="u")]),
        Turn(role="assistant", parts=[Part(
            type="tool_call", tool_call_id="c1", tool_name="t",
            tool_arguments={})]),
        Turn(role="tool", parts=[
            Part(type="tool_result", tool_call_id="c1", tool_name="t",
                 tool_result="one"),
            Part(type="tool_result", tool_call_id="cx", tool_name="x",
                 tool_result="orphan"),
        ]),
        Turn(role="user", parts=[Part(type="text", text="next")]),
    ])
    view = scan_tool_batches(ctx.turns)[0]
    assert view.unknown == ((2, "cx"),), view
    assert view.result_ids == frozenset({"c1"}), view
    assert view.state == "corrupt", view
    print("✅ scan：mixed known/unknown facts 可见（c1 保留、cx unknown）")


def test_token_cancel_propagates_child():
    """OUT-000251：parent cancel 级联 child；child cancel 不影响 parent。"""
    from deeparche.core.turn_token import TurnToken

    parent = TurnToken("t1")
    c1 = parent.child()
    c2 = c1.child()
    c1.cancel("child-reason")
    assert c1.cancelled and c2.cancelled
    assert not parent.cancelled
    parent.cancel("parent-reason")
    assert c1.cancelled and c2.cancelled
    assert parent.reason == "parent-reason"
    print("✅ TurnToken：parent/child 双向传播语义正确")


def test_token_cancel_idempotent_first_reason():
    """OUT-000251：cancel 幂等且保留第一个 reason。"""
    from deeparche.core.turn_token import TurnToken, TurnCancelled

    token = TurnToken("t1")
    token.cancel("user")
    token.cancel("timeout")
    assert token.reason == "user"
    try:
        token.raise_if_cancelled()
    except TurnCancelled as exc:
        assert exc.reason == "user"
    else:
        raise AssertionError("raise_if_cancelled 必须抛出")
    print("✅ TurnToken：cancel 幂等 + 首因保留")


def test_cancel_during_llm_stream_no_extra_request():
    """OUT-000251：LLM 流中取消 ⇒ 不产生第二次请求/工具副作用。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.types import StreamEvent

    class LLM:
        def __init__(self):
            self.count = 0
            self.loop = None

        def stream(self, messages, tools=None, capabilities=None):
            self.count += 1
            yield StreamEvent(type="text", delta="a")
            if self.loop is not None:
                self.loop.cancel("user")
            yield StreamEvent(type="text", delta="b")
            yield StreamEvent(type="done")

    llm = LLM()
    loop = AgentLoop(llm=llm, context=ContextManager("S"),
                     tools=ToolRegistry())
    llm.loop = loop
    events = list(loop.run_stream("go"))
    assert llm.count == 1, llm.count
    assert not any(e.type == "tool_call" for e in events)
    assert loop.turn_token.cancelled
    assert loop.turn_token.reason == "user"
    print("✅ cancel during LLM stream：单请求 + token 首因 user")


def test_cancel_during_approval_no_tool_effect():
    """OUT-000251：审批等待取消 ⇒ 不执行工具，turn_end=cancelled。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.core.types import StreamEvent

    executed: list[str] = []
    reg = _danger_registry()
    # _danger_registry 的 danger 不记录执行；用 wrapper 记录
    td = reg.get("danger")
    original = td.fn

    def _wrapped(**kwargs):
        executed.append("danger")
        return original(**kwargs)

    td.fn = _wrapped
    loop = AgentLoop(
        llm=_deny_fixture_llm(), context=ContextManager("S"),
        tools=reg, max_turns=2,
        safety_checker=lambda name, resources: ("ask", "需审批"),
        approval=DenyPort())
    gen = loop.run_stream("go")
    for ev in gen:
        if ev.type == "confirm_request":
            break
    else:
        raise AssertionError("未到达 confirm_request")
    loop.cancel("user")
    gen.close()
    assert executed == [], "审批取消后不得执行工具"
    ends = [e for e in loop.context.events if e.kind == "sys_turn_end"]
    assert ends and ends[-1].payload["status"] == "cancelled", ends
    assert ends[-1].payload["reason"] == "user"
    print("✅ cancel during approval：零工具副作用 + turn_end cancelled")


def test_cancel_during_sync_tool_no_new_effect():
    """OUT-000251：批次取消后不再派发新工具。"""
    from deeparche.core.tools import ToolRegistry

    reg = ToolRegistry()
    executed: list[str] = []

    @reg.register(name="noop", description="noop",
                  parameters={"type": "object", "properties": {}})
    def noop() -> str:
        executed.append("noop")
        return "ok"

    res = reg.execute_parallel(
        [{"id": "c1", "name": "noop", "arguments": {}},
         {"id": "c2", "name": "noop", "arguments": {}}],
        max_workers=2, cancel_check=lambda: True)
    assert executed == [], "取消后不得启动新 side effect"
    assert all(r[3] for r in res) and len(res) == 2
    print("✅ cancel before dispatch：零工具执行 + 全部取消结果")


def test_tool_receives_turn_token():
    """OUT-000251：工具线程可通过 contextvar 读取 TurnToken（协作取消）。"""
    from deeparche.core.tools import ToolRegistry, get_active_turn_token
    from deeparche.core.turn_token import TurnToken

    reg = ToolRegistry()
    seen: list[object] = []

    @reg.register(name="probe", description="probe",
                  parameters={"type": "object", "properties": {}})
    def probe() -> str:
        seen.append(get_active_turn_token())
        return "ok"

    token = TurnToken("t-probe")
    res = reg.execute_parallel(
        [{"id": "c1", "name": "probe", "arguments": {}}],
        max_workers=1, turn_token=token)
    assert res and res[0][2] == "ok", res
    assert seen and seen[0] is token, seen
    print("✅ TurnToken：工具线程 contextvar 可见（协作取消传播）")


def test_cancel_subagent_propagates():
    """OUT-000251：父 token cancel ⇒ 子 loop token 取消。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.turn_token import TurnToken
    from deeparche.core.types import StreamEvent

    class LLM:
        def stream(self, messages, tools=None, capabilities=None):
            yield StreamEvent(type="text", delta="start")
            yield StreamEvent(type="done")

    parent = TurnToken("parent")
    sub = AgentLoop(llm=LLM(), context=ContextManager("S"),
                    tools=ToolRegistry())
    sub.bind_parent_turn_token(parent)
    gen = sub.run_stream("go")
    next(gen)
    assert sub.turn_token is not parent
    parent.cancel("user")
    assert sub.turn_token.cancelled
    gen.close()
    print("✅ subagent token：父 cancel 传播到子 loop token")


def test_close_turn_writes_sys_turn_end():
    """OUT-000251：正常回合 close_turn 写 sys_turn_end（completed）。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.types import StreamEvent

    reg = ToolRegistry()

    @reg.register(name="noop", description="noop",
                  parameters={"type": "object", "properties": {}})
    def noop() -> str:
        return "ok"

    class LLM:
        def __init__(self):
            self.n = 0

        def stream(self, messages, tools=None, capabilities=None):
            self.n += 1
            if self.n == 1:
                yield StreamEvent(type="tool_call", tool_call={
                    "id": "c1", "name": "noop", "arguments": {}})
            else:
                yield StreamEvent(type="text", delta="done")
            yield StreamEvent(type="done")

    ctx = ContextManager("S")
    loop = AgentLoop(llm=LLM(), context=ctx, tools=reg, max_turns=2)
    list(loop.run_stream("go"))
    ends = [e for e in ctx.events if e.kind == "sys_turn_end"]
    assert len(ends) == 1, ends
    p = ends[0].payload
    assert p["status"] == "completed" and p["reason"] == "completed", p
    assert p["tool_calls"] == 1 and p["tool_results"] == 1, p
    assert p["turn_id"].startswith("turn-"), p
    print("✅ close_turn：sys_turn_end 单次、completed、工具计数正确")


def test_sys_turn_end_not_in_messages():
    """OUT-000251：sys_turn_end 是控制事件，不进入 build_messages。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.types import StreamEvent

    class LLM:
        def stream(self, messages, tools=None, capabilities=None):
            yield StreamEvent(type="text", delta="hi")
            yield StreamEvent(type="done")

    ctx = ContextManager("S")
    loop = AgentLoop(llm=LLM(), context=ctx, tools=ToolRegistry())
    list(loop.run_stream("go"))
    req = ctx.build_request()
    assert "sys_turn_end" not in str(req.messages), req.messages
    print("✅ sys_turn_end：投影忽略（不进入模型消息）")


def test_tool_start_end_status():
    """OUT-000251：ToolAttempt 从 sys_tool_start/end 派生四态。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tool_attempt import project_tool_attempts
    from deeparche.core.tools import ToolRegistry

    class ToolDef:
        read_only = False
        run_mode = "inline"

    class Grant:
        def __init__(self, uid):
            self.call_uid = uid
            self.active = True
            self.reason = ""

    ctx = ContextManager("S")
    loop = AgentLoop(llm=None, context=ctx, tools=ToolRegistry())
    # completed
    loop._tool_lifecycle("start", {"id": "c1", "name": "t", "arguments": {}},
                         Grant("u1"), ToolDef())
    loop._tool_lifecycle("end", {"id": "c1", "name": "t", "arguments": {}},
                         Grant("u1"), ToolDef(), result="ok")
    # leaked（worker 仍存活/结果丢弃）
    loop._tool_lifecycle("start", {"id": "c2", "name": "t", "arguments": {}},
                         Grant("u2"), ToolDef())
    loop._tool_lifecycle("end", {"id": "c2", "name": "t", "arguments": {}},
                         Grant("u2"), ToolDef(), result=None, is_error=True,
                         attempt_status="leaked")
    # started without end
    loop._tool_lifecycle("start", {"id": "c3", "name": "t", "arguments": {}},
                         Grant("u3"), ToolDef())
    attempts = project_tool_attempts(ctx.events)
    assert attempts["c1"].status == "completed", attempts["c1"]
    assert attempts["c1"].side_effect == "performed", attempts["c1"]
    assert attempts["c2"].status == "leaked", attempts["c2"]
    assert attempts["c3"].status == "unknown", attempts["c3"]
    print("✅ ToolAttempt：completed/leaked/unknown 由事件纯派生")


def test_worker_leaked_is_not_cancelled():
    """OUT-000251：leaked 不得写成 cancelled。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tool_attempt import project_tool_attempts
    from deeparche.core.tools import ToolRegistry

    class ToolDef:
        read_only = False
        run_mode = "inline"

    class Grant:
        call_uid = "u-leak"
        active = False
        reason = "cancelled"

    ctx = ContextManager("S")
    loop = AgentLoop(llm=None, context=ctx, tools=ToolRegistry())
    call = {"id": "c9", "name": "t", "arguments": {}}
    loop._tool_lifecycle("start", call, Grant(), ToolDef())
    loop._tool_lifecycle("end", call, Grant(), ToolDef(), result=None,
                         is_error=True, attempt_status="leaked")
    attempts = project_tool_attempts(ctx.events)
    assert attempts["c9"].status == "leaked", attempts["c9"]
    assert attempts["c9"].status != "cancelled"
    print("✅ ToolAttempt：worker leaked 明确不等于 cancelled")


def test_break_after_done_marks_completed():
    """OUT-000252：消费者看到 done 后 break ⇒ 终态仍是 completed。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.types import StreamEvent

    class LLM:
        def stream(self, messages, tools=None, capabilities=None):
            yield StreamEvent(type="text", delta="hello")
            yield StreamEvent(type="done", content="hello")

    ctx = ContextManager("S")
    loop = AgentLoop(llm=LLM(), context=ctx, tools=ToolRegistry())
    for ev in loop.run_stream("go"):
        if ev.type == "done":
            break
    ends = [e for e in ctx.events if e.kind == "sys_turn_end"]
    assert len(ends) == 1, ends
    assert ends[0].payload["status"] == "completed", ends[0].payload
    assert not loop.turn_token.cancelled
    print("✅ done 后 break：终态 completed（GeneratorExit 不改判）")


def test_done_terminal_written_before_yield():
    """OUT-000252：sys_turn_end 在 done 产出前已 durable。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.types import StreamEvent

    class LLM:
        def stream(self, messages, tools=None, capabilities=None):
            yield StreamEvent(type="text", delta="x")
            yield StreamEvent(type="done", content="x")

    ctx = ContextManager("S")
    loop = AgentLoop(llm=LLM(), context=ctx, tools=ToolRegistry())
    seen_done = False
    for ev in loop.run_stream("go"):
        if ev.type == "done":
            seen_done = True
            assert any(e.kind == "sys_turn_end" for e in ctx.events), \
                "done 前必须已写 sys_turn_end"
            break
    assert seen_done
    print("✅ done 前终态已落盘（而不是 finally 推断）")


def test_break_after_done_does_not_cancel_background_child():
    """OUT-000252：done 后 break 不取消已创建的后台 child token。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.types import StreamEvent

    child_holder: list = []

    class LLM:
        def __init__(self):
            self.loop = None

        def stream(self, messages, tools=None, capabilities=None):
            if self.loop is not None:
                child_holder.append(self.loop.turn_token.child())
            yield StreamEvent(type="text", delta="x")
            yield StreamEvent(type="done", content="x")

    llm = LLM()
    loop = AgentLoop(llm=llm, context=ContextManager("S"),
                     tools=ToolRegistry())
    llm.loop = loop
    for ev in loop.run_stream("go"):
        if ev.type == "done":
            break
    assert child_holder and not child_holder[0].cancelled, \
        "done 后 break 不得取消 background child token"
    print("✅ done 后 break：background child token 保持未取消")


def test_break_before_done_marks_cancelled_consumer():
    """OUT-000252：done 前弃流 ⇒ cancelled/consumer + 批次闭合。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.types import StreamEvent

    class LLM:
        def stream(self, messages, tools=None, capabilities=None):
            yield StreamEvent(type="text", delta="partial")
            yield StreamEvent(type="done", content="never")

    ctx = ContextManager("S")
    loop = AgentLoop(llm=LLM(), context=ctx, tools=ToolRegistry())
    gen = loop.run_stream("go")
    next(gen)  # text
    gen.close()
    ends = [e for e in ctx.events if e.kind == "sys_turn_end"]
    assert ends and ends[-1].payload["status"] == "cancelled", ends
    assert ends[-1].payload["reason"] == "consumer", ends[-1].payload
    print("✅ done 前弃流：cancelled/consumer")


def test_normal_exhaust_marks_completed():
    """OUT-000252：正常 exhaust ⇒ completed。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.types import StreamEvent

    class LLM:
        def stream(self, messages, tools=None, capabilities=None):
            yield StreamEvent(type="text", delta="x")
            yield StreamEvent(type="done", content="x")

    ctx = ContextManager("S")
    loop = AgentLoop(llm=LLM(), context=ctx, tools=ToolRegistry())
    list(loop.run_stream("go"))
    ends = [e for e in ctx.events if e.kind == "sys_turn_end"]
    assert len(ends) == 1 and ends[0].payload["status"] == "completed", ends
    print("✅ 正常 exhaust：completed")


def test_exception_marks_failed():
    """OUT-000252：LLM 异常 ⇒ failed（不是 completed/cancelled）。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry

    class LLM:
        def stream(self, messages, tools=None, capabilities=None):
            raise RuntimeError("llm boom")
            yield  # pragma: no cover

    ctx = ContextManager("S")
    loop = AgentLoop(llm=LLM(), context=ctx, tools=ToolRegistry())
    events = list(loop.run_stream("go"))
    assert any(e.type in ("error", "done") for e in events), events
    ends = [e for e in ctx.events if e.kind == "sys_turn_end"]
    assert ends and ends[-1].payload["status"] == "failed", ends
    print("✅ LLM 异常：failed 终态（错误经事件可见）")


def test_finish_idempotent():
    """OUT-000252：TurnTransaction.finish 幂等（close_turn 只调一次）。"""
    from deeparche.core.turn_token import TurnToken
    from deeparche.core.turn_transaction import TurnTransaction

    class Ctx:
        def __init__(self):
            self.calls = []

        def close_turn(self, reason, status="completed", **kwargs):
            self.calls.append((reason, status, kwargs))
            return []

    ctx = Ctx()
    txn = TurnTransaction("t1", TurnToken("t1"), ctx)
    txn.complete("completed")
    txn.finish()
    txn.finish()
    assert len(ctx.calls) == 1, ctx.calls
    assert ctx.calls[0][1] == "completed"
    print("✅ TurnTransaction.finish 幂等（single close_turn）")


def test_fail_cancels_token_and_children():
    """OUT-000253：fail 与 cancel 对称传播取消。"""
    from deeparche.core.turn_token import TurnToken
    from deeparche.core.turn_transaction import TurnTransaction

    token = TurnToken("t")
    child = token.child()
    txn = TurnTransaction("t", token, None)
    txn.fail("error")
    assert txn.state == "failed"
    assert token.cancelled and child.cancelled
    assert token.reason == "error", token.reason
    print("✅ fail：token/child 级联取消，state=failed")


def test_fail_is_idempotent():
    """OUT-000253：fail 幂等，首因保留。"""
    from deeparche.core.turn_token import TurnToken
    from deeparche.core.turn_transaction import TurnTransaction

    token = TurnToken("t")
    txn = TurnTransaction("t", token, None)
    txn.fail("first")
    txn.fail("second")
    assert txn.state == "failed"
    assert token.reason == "first", token.reason
    print("✅ fail 幂等：首因保留")


def test_complete_does_not_cancel_token():
    """OUT-000253：完成不取消 token（background 可继续）。"""
    from deeparche.core.turn_token import TurnToken
    from deeparche.core.turn_transaction import TurnTransaction

    token = TurnToken("t")
    child = token.child()
    txn = TurnTransaction("t", token, None)
    txn.complete("completed")
    assert txn.state == "completed"
    assert not token.cancelled and not child.cancelled
    print("✅ complete：token/child 保持未取消")


def test_cancel_cancels_token():
    """OUT-000253：cancel 保持取消语义。"""
    from deeparche.core.turn_token import TurnToken
    from deeparche.core.turn_transaction import TurnTransaction

    token = TurnToken("t")
    child = token.child()
    txn = TurnTransaction("t", token, None)
    txn.cancel("user")
    assert txn.state == "cancelled"
    assert token.cancelled and child.cancelled
    assert token.reason == "user"
    print("✅ cancel：token/child 取消")


def test_error_after_tool_start_cancels_child():
    """OUT-000253：工具批次 open 时失败 ⇒ child 取消 + synthetic 收口。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.turn_token import TurnToken
    from deeparche.core.turn_transaction import TurnTransaction
    from deeparche.core.types import Part, Turn

    ctx = ContextManager("S")
    ctx.add_user("u")
    turn_id = "turn-toolstart"
    ctx.begin_turn(turn_id)
    ctx.add_assistant(Turn(role="assistant", parts=[Part(
        type="tool_call", tool_call_id="c1", tool_name="t",
        tool_arguments={})]))
    token = TurnToken(turn_id)
    child = token.child()
    txn = TurnTransaction(turn_id, token, ctx)
    txn.fail("error")
    txn.finish()
    assert child.cancelled, "工具批次 open 时失败必须取消 child"
    results = [p for t in ctx.turns for p in t.parts
               if p.type == "tool_result"]
    assert len(results) == 1 and results[0].tool_call_id == "c1"
    ends = [e for e in ctx.events if e.kind == "sys_turn_end"]
    assert len(ends) == 1 and ends[0].payload["status"] == "failed"
    print("✅ error after tool start：child 取消 + synthetic + failed 终态")


def test_fail_turn_end_status_failed():
    """OUT-000253：fail 的 sys_turn_end 恰好一次且 status=failed。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.turn_token import TurnToken
    from deeparche.core.turn_transaction import TurnTransaction

    ctx = ContextManager("S")
    ctx.add_user("u")
    ctx.begin_turn("turn-fail")
    txn = TurnTransaction("turn-fail", TurnToken("turn-fail"), ctx)
    txn.fail("error")
    txn.finish()
    txn.finish()
    ends = [e for e in ctx.events if e.kind == "sys_turn_end"]
    assert len(ends) == 1, ends
    assert ends[0].payload["status"] == "failed", ends[0].payload
    assert ends[0].payload["reason"] == "error", ends[0].payload
    print("✅ fail 终态：sys_turn_end failed 恰好一次")


def test_provider_error_classification():
    """OUT-000254：provider error 五类分类 + retryable。"""
    from deeparche.core.provider_error import classify_provider_error

    cases = [
        ({"status": 401, "code": "invalid_api_key"}, "auth", False),
        ({"status": 429, "message": "rate limit"}, "quota", True),
        ({"status": 400, "message": "maximum context length exceeded"},
         "context_overflow", False),
        ({"exc": ConnectionError("connection reset")}, "transport", True),
        ({"message": "unexpected provider failure"}, "unknown", False),
    ]
    for kwargs, cls, retryable in cases:
        got = classify_provider_error(**kwargs)
        assert got["error_class"] == cls, (kwargs, got)
        assert got["retryable"] is retryable, (kwargs, got)
        assert got["message"] and "sk-" not in got["message"]
    print("✅ provider error：auth/quota/context/transport/unknown 分类")


def test_provider_error_durable_before_turn_end():
    """OUT-000254：sys_provider_error 先于 sys_turn_end，且不进 messages。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.types import CANCELLED_MARKER, StreamEvent

    class LLM:
        def stream(self, messages, tools=None, capabilities=None):
            yield StreamEvent(
                type="error", delta="invalid api key sk-secret-123456",
                extra={"status": 401, "error_code": "invalid_api_key"})
            yield StreamEvent(type="done", content=CANCELLED_MARKER)

    ctx = ContextManager("S")
    loop = AgentLoop(llm=LLM(), context=ctx, tools=ToolRegistry())
    list(loop.run_stream("go"))
    kinds = [e.kind for e in ctx.events]
    assert "sys_provider_error" in kinds, kinds
    assert kinds.index("sys_provider_error") < kinds.index("sys_turn_end"), kinds
    pe = [e for e in ctx.events if e.kind == "sys_provider_error"][-1]
    assert pe.payload["error_class"] == "auth" and pe.payload["retryable"] is False
    assert "sk-secret" not in pe.payload["message"]
    ends = [e for e in ctx.events if e.kind == "sys_turn_end"]
    assert ends[-1].payload["status"] == "failed"
    req = ctx.build_request()
    assert "sys_provider_error" not in str(req.messages)
    print("✅ provider error：durable、先于 turn_end、不入模型消息")


def test_provider_error_transport_exception():
    """OUT-000254：LLM 异常 → transport(可重试) durable + failed。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry

    class LLM:
        def stream(self, messages, tools=None, capabilities=None):
            raise ConnectionError("connection reset")
            yield  # pragma: no cover

    ctx = ContextManager("S")
    loop = AgentLoop(llm=LLM(), context=ctx, tools=ToolRegistry())
    list(loop.run_stream("go"))
    pe = [e for e in ctx.events if e.kind == "sys_provider_error"][-1]
    assert pe.payload["error_class"] == "transport"
    assert pe.payload["retryable"] is True
    ends = [e for e in ctx.events if e.kind == "sys_turn_end"]
    assert ends[-1].payload["status"] == "failed"
    print("✅ provider error 异常路径：transport/retryable + failed")


def test_after_recovery_next_turn_cost():
    """OUT-000255：recovery 后下一轮 usage/成本统计仍工作。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.types import Part, StreamEvent, Turn, Usage

    ctx = ContextManager("S")
    ctx.reset_with_turns([
        Turn(role="user", parts=[Part(type="text", text="old")]),
        Turn(role="assistant", parts=[Part(
            type="tool_call", tool_call_id="c1", tool_name="t",
            tool_arguments={})]),
        Turn(role="user", parts=[Part(type="text", text="poison")]),
    ])
    ctx.recover_interrupted_turn()
    sinks: list = []

    class LLM:
        def stream(self, messages, tools=None, capabilities=None):
            yield StreamEvent(
                type="done", content="ok",
                usage=Usage(input_tokens=3, output_tokens=2))

    loop = AgentLoop(llm=LLM(), context=ctx, tools=ToolRegistry(),
                     usage_sink=lambda *a: sinks.append(a))
    list(loop.run_stream("next"))
    assert sinks, "恢复后下一轮必须上报 usage"
    assert ctx._usage, "恢复后 usage ledger 必须可继续累计"
    ctx.build_request()
    print("✅ recovery 后下一轮：usage/成本统计可用")


def test_session_state_busy_write_failure_aborts_before_llm():
    """OUT-000257：busy 写失败 ⇒ 不进入 LLM/工具，degraded。"""
    from unittest import mock
    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.types import StreamEvent

    calls = {"llm": 0}

    class LLM:
        def stream(self, messages, tools=None, capabilities=None):
            calls["llm"] += 1
            yield StreamEvent(type="done", content="should-not-run")

    ctx = ContextManager("S")
    loop = AgentLoop(llm=LLM(), context=ctx, tools=ToolRegistry())
    with mock.patch.object(ctx, "append_session_state",
                           side_effect=OSError("disk full")):
        events = list(loop.run_stream("go"))
    assert calls["llm"] == 0, "busy 写失败不得进入 LLM"
    assert not [t for t in ctx.turns if t.role == "user"], "不得追加 user"
    assert ctx._degraded and "session state" in ctx._degraded
    assert any(e.type == "done" for e in events)
    print("✅ session state busy 写失败：零 LLM + degraded")


def test_session_state_retrying_write_failure_aborts():
    """OUT-000257：retrying 写失败不得 pass；回合终止。"""
    from unittest import mock
    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.types import StreamEvent

    class LLM:
        def stream(self, messages, tools=None, capabilities=None):
            yield StreamEvent(
                type="error", delta="payload too large",
                extra={"reclaimable": True, "error_code": "request_rejected"})
            yield StreamEvent(type="done", content="never")

    ctx = ContextManager("S")
    loop = AgentLoop(llm=LLM(), context=ctx, tools=ToolRegistry())
    loop.recycle_enabled = True
    loop.recycle_max_per_turn = 1
    loop._reclaim_after_rejection = lambda **kwargs: {
        "rewrites": [], "bytes": 1, "media": 1}
    real_state = ctx.append_session_state

    def _state(status, reason="", turn_id=None):
        if status == "retrying":
            raise OSError("disk full")
        return real_state(status, reason, turn_id)

    with mock.patch.object(ctx, "append_session_state", _state):
        events = list(loop.run_stream("go"))
    assert loop.last_abort_reason == "session_state_error"
    assert ctx._degraded and "retrying" in ctx._degraded
    assert any(e.type == "done" for e in events)
    print("✅ session state retrying 写失败：显式终止（不 pass）")


def test_session_state_terminal_write_failure_degraded():
    """OUT-000257：terminal state 写失败 ⇒ degraded。"""
    from unittest import mock
    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.types import StreamEvent

    class LLM:
        def stream(self, messages, tools=None, capabilities=None):
            yield StreamEvent(type="text", delta="x")
            yield StreamEvent(type="done", content="x")

    ctx = ContextManager("S")
    loop = AgentLoop(llm=LLM(), context=ctx, tools=ToolRegistry())
    real_state = ctx.append_session_state

    def _state(status, reason="", turn_id=None):
        if status in ("idle", "interrupted"):
            raise OSError("disk full")
        return real_state(status, reason, turn_id)

    with mock.patch.object(ctx, "append_session_state", _state):
        list(loop.run_stream("go"))
    assert ctx._degraded and "terminal" in ctx._degraded
    ends = [e for e in ctx.events if e.kind == "sys_turn_end"]
    assert len(ends) == 1 and ends[0].payload["status"] == "completed"
    print("✅ session state terminal 写失败：turn_end 可见 + degraded")


def test_session_state_busy_idle():
    """OUT-000255：正常回合 busy→idle，且状态不进 messages。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.core.session_state import project_session_state
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.types import StreamEvent

    class LLM:
        def stream(self, messages, tools=None, capabilities=None):
            yield StreamEvent(type="text", delta="x")
            yield StreamEvent(type="done", content="x")

    ctx = ContextManager("S")
    loop = AgentLoop(llm=LLM(), context=ctx, tools=ToolRegistry())
    list(loop.run_stream("go"))
    states = [e for e in ctx.events if e.kind == "sys_session_state"]
    assert [e.payload["status"] for e in states] == ["busy", "idle"], states
    assert project_session_state(ctx.events).status == "idle"
    assert "sys_session_state" not in str(ctx.build_request().messages)
    print("✅ session state：busy→idle，投影隔离")


def test_session_state_interrupted():
    """OUT-000255：取消/失败 → interrupted。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.core.session_state import project_session_state
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.types import StreamEvent

    class LLM:
        def stream(self, messages, tools=None, capabilities=None):
            yield StreamEvent(type="text", delta="partial")
            yield StreamEvent(type="done", content="never")

    ctx = ContextManager("S")
    loop = AgentLoop(llm=LLM(), context=ctx, tools=ToolRegistry())
    gen = loop.run_stream("go")
    next(gen)
    gen.close()
    assert project_session_state(ctx.events).status == "interrupted"
    states = [e.payload["status"] for e in ctx.events
              if e.kind == "sys_session_state"]
    assert states == ["busy", "interrupted"], states
    print("✅ session state：取消 → interrupted")


def test_session_state_rebuild():
    """OUT-000255：session state 可从事件 dict 重建。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.core.session_state import project_session_state
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.types import StreamEvent

    class LLM:
        def stream(self, messages, tools=None, capabilities=None):
            yield StreamEvent(type="text", delta="x")
            yield StreamEvent(type="done", content="x")

    ctx = ContextManager("S")
    loop = AgentLoop(llm=LLM(), context=ctx, tools=ToolRegistry())
    list(loop.run_stream("go"))
    dumped = [e.to_dict() for e in ctx.events]
    state = project_session_state(dumped)
    assert state.status == "idle", state
    assert state.session_id == ctx.session_id
    print("✅ session state：事件 dict 重建 idle")


def test_provider_error_write_failure_marks_degraded():
    """OUT-000256：provider error durable 写失败 ⇒ degraded + 下一回合失败。"""
    from unittest import mock
    from deeparche.core.context import ContextManager, ToolBatchError
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.types import CANCELLED_MARKER, StreamEvent

    class LLM:
        def stream(self, messages, tools=None, capabilities=None):
            yield StreamEvent(type="error", delta="auth failed",
                              extra={"status": 401})
            yield StreamEvent(type="done", content=CANCELLED_MARKER)

    ctx = ContextManager("S")
    loop = AgentLoop(llm=LLM(), context=ctx, tools=ToolRegistry())
    with mock.patch.object(ctx, "append_provider_error",
                           side_effect=OSError("disk full")):
        list(loop.run_stream("go"))
    assert ctx._degraded and "provider error durable" in ctx._degraded
    for action in (lambda: ctx.add_user("next"),
                   lambda: ctx.build_request()):
        try:
            action()
        except ToolBatchError as exc:
            assert "降级" in str(exc) or "degraded" in str(exc).lower()
        else:
            raise AssertionError("degraded 后必须明确失败")
    print("✅ provider write failure：degraded + add/build 明确失败")


def test_provider_error_write_failure_turn_failed_or_degraded():
    """OUT-000256：写失败后终态不得是 completed；degraded/failed 可见。"""
    from unittest import mock
    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.types import CANCELLED_MARKER, StreamEvent

    class LLM:
        def stream(self, messages, tools=None, capabilities=None):
            yield StreamEvent(type="error", delta="quota",
                              extra={"status": 429})
            yield StreamEvent(type="done", content=CANCELLED_MARKER)

    ctx = ContextManager("S")
    loop = AgentLoop(llm=LLM(), context=ctx, tools=ToolRegistry())
    with mock.patch.object(ctx, "append_provider_error",
                           side_effect=OSError("disk full")):
        list(loop.run_stream("go"))
    ends = [e for e in ctx.events if e.kind == "sys_turn_end"]
    assert ends and ends[-1].payload["status"] != "completed", ends
    assert ctx._degraded is not None
    print("✅ provider write failure：终态非 completed（degraded 明确）")


def test_agent_loop_reentry_fail_fast():
    """OUT-000254：同 AgentLoop 并发 run → fail-fast，不写第二 user。"""
    import threading

    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.turn_token import TurnBusyError
    from deeparche.core.types import StreamEvent

    entered = threading.Event()
    release = threading.Event()

    class LLM:
        def stream(self, messages, tools=None, capabilities=None):
            yield StreamEvent(type="text", delta="first")
            entered.set()
            release.wait(2)
            yield StreamEvent(type="done", content="first")

    ctx = ContextManager("S")
    loop = AgentLoop(llm=LLM(), context=ctx, tools=ToolRegistry())
    result: list = []

    def _run():
        result.extend(list(loop.run_stream("a")))

    t = threading.Thread(target=_run)
    t.start()
    assert entered.wait(2)
    try:
        next(loop.run_stream("b"))
    except TurnBusyError:
        pass
    else:
        raise AssertionError("同实例并发 run 必须 fail-fast")
    users = [x for x in ctx.turns if x.role == "user"]
    assert len(users) == 1, "重入不得追加第二个 user"
    release.set()
    t.join(5)
    assert any(e.type == "done" for e in result)
    print("✅ AgentLoop 重入：TurnBusyError，未写第二 user")


def test_sys_turn_end_exactly_once():
    """OUT-000252：done 后 close 不重复写终态。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.types import StreamEvent

    class LLM:
        def stream(self, messages, tools=None, capabilities=None):
            yield StreamEvent(type="text", delta="x")
            yield StreamEvent(type="done", content="x")

    ctx = ContextManager("S")
    loop = AgentLoop(llm=LLM(), context=ctx, tools=ToolRegistry())
    gen = loop.run_stream("go")
    for ev in gen:
        if ev.type == "done":
            break
    gen.close()
    ends = [e for e in ctx.events if e.kind == "sys_turn_end"]
    assert len(ends) == 1, ends
    print("✅ sys_turn_end 恰好一次（done 后 close 不改写）")


def test_recover_drops_orphan_tool_only():
    """OUT-000245 S5/S6：无 assistant 锚点的孤儿 tool 在 recovery 中被移除。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.types import Part, Turn

    ctx = ContextManager(system_message="s")
    ctx.reset_with_turns([
        Turn(role="user", parts=[Part(type="text", text="old")]),
        Turn(role="tool", parts=[Part(
            type="tool_result", tool_call_id="orphan", tool_name="t",
            tool_result="late")]),
        Turn(role="user", parts=[Part(type="text", text="next")]),
    ])
    reports = ctx.recover_interrupted_turn()
    assert any(r["action"] == "dropped_orphan_turn" for r in reports), reports
    assert [t.role for t in ctx.turns] == ["user", "user"]
    ctx.build_request()
    print("✅ recovery：孤儿 tool 移除（build 通过）")


def test_recover_tail_open_is_append_only():
    """OUT-000245 S5：尾部 open 走 append close（不 reset 历史）。"""
    from deeparche.core.context import (ContextManager, TOOL_ABORTED_TEXT)
    from deeparche.core.errors import TOOL_CANCELLED
    from deeparche.core.types import Part, Turn

    ctx = ContextManager(system_message="s")
    ctx.add_user("old")
    ctx.add_assistant(Turn(role="assistant", parts=[Part(
        type="tool_call", tool_call_id="c1", tool_name="t",
        tool_arguments={})]))
    root_events = list(ctx.events)
    reports = ctx.recover_interrupted_turn()
    assert reports and reports[0]["action"] == "closed", reports
    # 既有事件前缀原样保留（append-only），只追加 tool 结果
    assert list(ctx.events)[:len(root_events)] == root_events
    assert ctx.turns[-1].parts[0].tool_result == TOOL_ABORTED_TEXT
    assert ctx.turns[-1].parts[0].error_code == TOOL_CANCELLED
    ctx.build_request()
    print("✅ recovery：尾部 open 采用 append close（历史前缀不变）")


def test_late_result_does_not_create_orphan():
    """OUT-000245 S6：closed 批次迟到结果只记 sys_tool_late，不追加 tool turn。"""
    from deeparche.core.context import (ContextManager, KIND_TOOL_LATE)
    from deeparche.core.types import Part, Turn

    ctx = ContextManager(system_message="s")
    ctx.add_user("u")
    ctx.add_assistant(Turn(role="assistant", parts=[Part(
        type="tool_call", tool_call_id="c1", tool_name="t",
        tool_arguments={})]))
    ctx.add_tool_result("c1", "t", "ok")
    ctx.add_user("next")
    before_turns = len(ctx.turns)
    before_events = len(ctx.events)
    ctx.add_tool_result("c1", "t", "late")
    assert len(ctx.turns) == before_turns, "迟到结果不得追加成 tool turn"
    assert len(ctx.events) == before_events + 1, "只允许一条 sys_tool_late"
    assert ctx.events[-1].kind == KIND_TOOL_LATE, ctx.events[-1].kind
    ctx.build_request()
    print("✅ late result：不产生孤儿 tool（只记 sys_tool_late）")


def test_close_write_failure_degrades_and_fails_visible():
    """OUT-000245 S7：close 写失败 ⇒ degraded；下一次 add_user/build 明确失败。"""
    from unittest import mock
    from deeparche.core.context import ContextManager, ToolBatchError
    from deeparche.core.types import Part, Turn

    ctx = ContextManager(system_message="s")
    ctx.add_user("u")
    ctx.add_assistant(Turn(role="assistant", parts=[Part(
        type="tool_call", tool_call_id="c1", tool_name="t",
        tool_arguments={})]))
    with mock.patch.object(ctx._writer, "append_many",
                           side_effect=RuntimeError("disk full")):
        try:
            ctx.close_turn("write-fail")
        except Exception as exc:
            assert "disk full" in str(exc)
        else:
            raise AssertionError("close 写失败必须抛出")
    for action in (lambda: ctx.add_user("next"),
                   lambda: ctx.build_request()):
        try:
            action()
        except ToolBatchError as exc:
            assert "degraded" in str(exc).lower() or "降级" in str(exc)
        else:
            raise AssertionError("degraded 后必须明确失败")
    print("✅ close 写失败：degraded + 下一次 add_user/build 明确失败")


def test_rebuild_core_recovers_interleaved_events():
    """OUT-000245 S5：rebuild_core（resume 单源）恢复插队事件后可 build。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.types import Part, Turn
    from deeparche.orch.resume import rebuild_core

    old = ContextManager(system_message="SYS")
    old.reset_with_turns([
        Turn(role="user", parts=[Part(type="text", text="old")]),
        Turn(role="assistant", parts=[Part(
            type="tool_call", tool_call_id="c1", tool_name="t",
            tool_arguments={})]),
        Turn(role="user", parts=[Part(type="text", text="poison")]),
    ])
    loaded = {"system_prompt": "SYS",
              "events": [e.to_dict() for e in old.events],
              "checkpoint": {}}
    reg = ToolRegistry()
    loop = AgentLoop(llm=None, context=old, tools=reg, max_turns=2)
    new_ctx, new_loop = rebuild_core(loaded, [], 0, loop=loop, tools=reg)
    assert [t.role for t in new_ctx.turns] == ["user", "assistant", "tool",
                                               "user"]
    assert new_ctx.turns[2].parts[0].tool_call_id == "c1"
    new_ctx.build_request()
    assert new_loop.context is new_ctx
    print("✅ rebuild_core：resume 单源恢复插队事件（build 不抛）")


def _danger_registry():
    from deeparche.core.tools import ToolRegistry

    reg = ToolRegistry()

    @reg.register(name="danger", description="danger",
                  parameters={"type": "object", "properties": {}})
    def danger() -> str:
        return "should not run"

    return reg


def test_d2_inject_messages_deny_texts():
    """D2（2026-10-16）：审批拒绝文案经注入表可覆盖。

    两条模型可见结果文本（`deny_safety` / `deny_user`）此前是硬编码字面量，
    绕开了 `[prompts]` 唯一配置面。覆盖语义 = 配了就完全接管（占位符
    `{name}` / `{reason}` 由内核定义）；本用例验证两条路径 + clone 继承。
    """
    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop

    im = {"deny_safety": "⛔ {name} 被策略拦下：{reason}",
          "deny_user": "⛔ {name} 被用户拒绝"}

    # ① checker 直接 deny
    loop = AgentLoop(
        llm=_deny_fixture_llm(), context=ContextManager(system_message="s"),
        tools=_danger_registry(), max_turns=2,
        safety_checker=lambda name, resources: ("deny", "测试原因"),
        inject_messages=im)
    got = [e.tool_result for e in loop.run_stream("go")
           if e.type == "tool_result"]
    assert got and all(r == "⛔ danger 被策略拦下：测试原因" for r in got), got

    # ② ask → 用户拒绝（走 confirm_request 事件协议回传）
    loop2 = AgentLoop(
        llm=_deny_fixture_llm(), context=ContextManager(system_message="s"),
        tools=_danger_registry(), max_turns=2,
        safety_checker=lambda name, resources: ("ask", "需审批"),
        approval=DenyPort(), inject_messages=im)
    got2 = []
    for ev in loop2.run_stream("go"):
        if ev.type == "confirm_request":
            loop2.resolve_confirm("deny")
        elif ev.type == "tool_result":
            got2.append(ev.tool_result)
    assert got2 and all(r == "⛔ danger 被用户拒绝" for r in got2), got2

    # ③ copy_from 必须带上注入表（resume 重建 / 子代理克隆不丢配置）
    loop3 = AgentLoop.copy_from(loop, context=ContextManager(system_message="s2"),
                                tools=_danger_registry())
    assert loop3._inject_messages == im, loop3._inject_messages
    got3 = [e.tool_result for e in loop3.run_stream("go")
            if e.type == "tool_result"]
    assert got3 and all(r == "⛔ danger 被策略拦下：测试原因" for r in got3), got3
    print("✅ D2 注入表覆盖审批拒绝文案（deny / ask-拒绝 / copy_from 继承）")


def test_d2_inject_messages_default_byte_identical():
    """未配置 inject_messages ⇒ 拒绝文案与改造前**逐字节相同**。

    override 语义硬约束：配置面只**增加**覆盖能力、不改默认行为——否则会
    静默改动所有既有会话的模型可见字节（缓存/回归双风险）。
    """
    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop

    # ① 默认：字面量逐字节保留（改造前 f-string 的输出）
    loop = AgentLoop(
        llm=_deny_fixture_llm(), context=ContextManager(system_message="s"),
        tools=_danger_registry(), max_turns=2,
        safety_checker=lambda name, resources: ("deny", "测试原因"))
    assert loop._inject_messages == {}, loop._inject_messages
    got = [e.tool_result for e in loop.run_stream("go")
           if e.type == "tool_result"]
    assert got and all(
        r == "Tool 'danger' denied by safety policy (测试原因)" for r in got), got

    # ② 空串/非字符串 = 内置默认（与 shell_notes/global_rules 同 override 语义）
    loop2 = AgentLoop(
        llm=_deny_fixture_llm(), context=ContextManager(system_message="s"),
        tools=_danger_registry(), max_turns=2,
        safety_checker=lambda name, resources: ("ask", "需审批"),
        approval=DenyPort(),
        inject_messages={"deny_safety": "", "deny_user": None})
    got2 = []
    for ev in loop2.run_stream("go"):
        if ev.type == "confirm_request":
            loop2.resolve_confirm("deny")
        elif ev.type == "tool_result":
            got2.append(ev.tool_result)
    assert got2 and all(
        r == "Tool 'danger' denied by user confirmation" for r in got2), got2
    print("✅ D2 未配置时逐字节不变（deny / deny_user + 空串回退）")


def test_cache_observer_turn_and_request_lifecycle():
    """AgentLoop 只发生命周期回调；observer 不改变事件流。"""
    from deeparche.core.loop import AgentLoop
    from deeparche.core.context import ContextManager
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.types import StreamEvent, Usage

    class MockLLM:
        def stream(self, messages, tools=None, capabilities=None):
            yield StreamEvent(type="text", delta="hi")
            yield StreamEvent(type="done", usage=Usage(
                input_tokens=100, output_tokens=2, cache_read_tokens=90,
                cache_miss_tokens=10, calls=1))

    class Obs:
        def __init__(self):
            self.events = []

        def on_turn_start(self):
            self.events.append("turn_start")

        def on_turn_end(self):
            self.events.append("turn_end")

        def on_request_start(self):
            self.events.append("request_start")

        def on_request_success(self, messages, tools, usage, provider=None):
            self.events.append(("success", usage.cache_read_tokens))

        def on_request_error(self):
            self.events.append("error")

    obs = Obs()
    loop = AgentLoop(llm=MockLLM(), context=ContextManager("S"),
                     tools=ToolRegistry(), max_turns=1)
    loop.set_cache_observer(obs)
    events = list(loop.run_stream("hello"))
    assert [e.type for e in events if e.type in ("text", "done")] == ["text", "done"]
    assert obs.events == ["turn_start", "request_start",
                          ("success", 90), "turn_end"], obs.events
    print("✅ Cache observer 生命周期（turn/request；事件流不变）")

def test_no_approval_port_fails_closed():
    """M1.2c：没有 ApprovalPort 时 ask 必须 deny/不派发（不静默放行）。"""
    from deeparche.core.errors import PERMISSION_DENIED
    from deeparche.core.loop import AgentLoop
    from deeparche.core.context import ContextManager
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.types import StreamEvent

    runs = {"n": 0}

    def _danger():
        runs["n"] += 1
        return "ran"

    reg = ToolRegistry()
    reg.add(name="danger", description="danger",
            parameters={"type": "object", "properties": {}}, fn=_danger)

    class _OneCall:
        def stream(self, messages, tools=None, capabilities=None):
            yield StreamEvent(type="tool_call", tool_call={
                "id": "c1", "name": "danger", "arguments": {}})
            yield StreamEvent(type="done")

    ctx = ContextManager("S")
    loop = AgentLoop(llm=_OneCall(), context=ctx, tools=reg,
                     safety_checker=lambda n, r: ("ask", "需审批"),
                     max_turns=1)
    evs = list(loop.run_stream("go"))
    assert not [e for e in evs if e.type == "confirm_request"]
    results = [e for e in evs if e.type == "tool_result"]
    assert results and results[0].error_code == PERMISSION_DENIED, results
    assert runs["n"] == 0, "无 port 不得派发"
    assert not [e for e in ctx.events if e.kind == "sys_approval"]
    print("✅ 无 ApprovalPort ⇒ fail-closed（deny/不派发/无 sys_approval）")


def test_copy_from_clones_compaction_and_rebinds_prefix():
    """0.43.1 P1-1：copy_from 必须 clone 压缩策略，新 loop 绑定新前缀。"""
    import gc
    import weakref

    from deeparche.core.compaction import CompactionPolicy
    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry

    ctx1 = ContextManager("S1")
    old = AgentLoop(llm=object(), context=ctx1, tools=ToolRegistry(),
                    compaction=CompactionPolicy(max_tokens=1000))
    old.compaction.prefix_provider = old._compaction_prefix
    old.compaction.api_input = 321
    old.compaction._compaction_count = 7
    old.compaction.last_compaction = {"old": True}
    old.compaction._stuck = True
    old_ref = weakref.ref(old.compaction)
    ctx1_ref = weakref.ref(ctx1)

    ctx2 = ContextManager("S2")
    new = AgentLoop.copy_from(old, context=ctx2, tools=ToolRegistry())

    assert new.compaction is not old.compaction, "copy_from 不得共享 policy"
    assert weakref.ref(new.compaction)() is not old_ref(), "新 policy 必须是独立实例"
    assert new.compaction.prefix_provider is None, "clone 不得继承旧 prefix_provider"
    assert new.compaction.api_input is None
    assert new.compaction._compaction_count == 0
    assert new.compaction.last_compaction == {}
    assert new.compaction._stuck is False

    new._bind_compaction_prefix()
    assert new.compaction.prefix_provider.__self__ is new, \
        "新 loop 必须绑定自己的 prefix_provider"
    assert new._compaction_prefix()["messages"][0]["content"] == "S2"

    del old, ctx1
    gc.collect()
    assert ctx1_ref() is None, "旧 context 不得被新会话/新 policy 持有"
    print("✅ copy_from：压缩策略 clone + 新 prefix + 旧 context 可释放")


def _wait_until(predicate, timeout=2.0, step=0.005):
    import time
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return predicate()


def test_turn_token_cancel_listener_contract():
    """T1：TurnToken 取消唤醒/监听契约（锁外异步/异常隔离/幂等/可移除）。"""
    import threading
    import time
    import warnings
    from deeparche.core.turn_token import TurnToken

    token = TurnToken("t1")
    seen = []
    got = threading.Event()

    def cb(reason):
        seen.append(reason)
        got.set()

    handle = token.add_cancel_callback(cb)
    assert handle > 0
    assert token.wait_cancelled(0.01) is False
    t0 = time.monotonic()
    token.cancel("user")
    assert time.monotonic() - t0 < 0.5, "cancel 不得等待回调完成"
    assert token.wait_cancelled(0.0) is True
    assert got.wait(1.0), "取消回调未触发"
    assert seen == ["user"]
    assert len(token._listeners) == 0, "取消后监听器应清空（不泄漏）"
    # 重复取消幂等 + 首因保持 + 不重复回调
    token.cancel("timeout")
    time.sleep(0.05)
    assert token.reason == "user" and token.cancelled
    assert seen == ["user"], seen
    # listener 可移除
    token2 = TurnToken("t2")
    called = []
    h1 = token2.add_cancel_callback(lambda r: called.append("a"))
    h2 = token2.add_cancel_callback(lambda r: called.append("b"))
    assert token2.remove_cancel_callback(h1) is True
    assert token2.remove_cancel_callback(h1) is False
    assert token2.remove_cancel_callback(h2) is True
    token2.cancel("stop")
    time.sleep(0.05)
    assert called == [], called
    # 已取消后注册：立即异步触发（不丢取消）
    late = threading.Event()
    token2.add_cancel_callback(lambda r: late.set())
    assert late.wait(1.0), "已取消 token 注册监听器应即时触发"
    # 回调异常隔离：一个抛错不影响另一个，并产生可见 warning
    token3 = TurnToken("t3")
    other = threading.Event()

    def boom(_reason):
        raise RuntimeError("listener boom")

    token3.add_cancel_callback(boom)
    token3.add_cancel_callback(lambda r: other.set())
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        token3.cancel("user")
        assert other.wait(1.0), "异常回调不应阻断其它监听器"
        assert _wait_until(
            lambda: any("cancel callback failed" in str(w.message)
                        for w in caught), timeout=1.0), \
            [str(w.message) for w in caught]
    # 父子传播 + 子首因不被父覆盖
    parent = TurnToken("p")
    child = parent.child()
    child.cancel("child-reason")
    parent.cancel("parent-reason")
    assert parent.reason == "parent-reason"
    assert child.reason == "child-reason"
    print("✅ TurnToken：取消回调锁外异步/异常隔离/可移除/幂等/首因保持")


def test_agent_loop_cancel_does_not_wait_listeners():
    """T1：AgentLoop.cancel 触发已注册回调但不等待回调完成。"""
    import threading
    import time
    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry

    loop = AgentLoop(llm=None, context=ContextManager("SYS"),
                     tools=ToolRegistry())
    entered = threading.Event()
    release = threading.Event()

    def slow_listener(_reason):
        entered.set()
        release.wait(timeout=5.0)

    loop.turn_token.add_cancel_callback(slow_listener)
    t0 = time.monotonic()
    loop.cancel("user")
    call_elapsed = time.monotonic() - t0
    assert call_elapsed < 0.5, f"cancel 等待了回调: {call_elapsed}"
    assert loop.is_cancelled is True
    assert entered.wait(1.0), "cancel 应触发已注册回调"
    release.set()
    # 重复取消幂等：回调不再二次派发、首因保持
    loop.cancel("timeout")
    assert loop.turn_token.reason == "user"
    print("✅ AgentLoop.cancel：触发回调且不阻塞等待（重复幂等/首因保持）")


def test_cancel_hanging_provider_bounded_and_partial_preserved():
    """T1：伪 provider 首 token 后永挂 → 取消有界返回；partial 保留、无 error。"""
    import threading
    import time
    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.types import CANCELLED_MARKER, StreamEvent, Usage

    entered = threading.Event()
    release = threading.Event()
    first_text = threading.Event()

    class HangingLLM:
        def stream(self, messages, tools=None, capabilities=None):
            yield StreamEvent(type="text", delta="部分输出")
            entered.set()
            release.wait(timeout=10.0)
            yield StreamEvent(type="done", content="绝不该消费",
                              usage=Usage(input_tokens=99, output_tokens=9))

    ctx = ContextManager("SYS")
    loop = AgentLoop(llm=HangingLLM(), context=ctx, tools=ToolRegistry())
    events = []
    errs = []
    finished = threading.Event()

    def consume():
        try:
            for ev in loop.run_stream("任务"):
                events.append(ev)
                if ev.type == "text":
                    first_text.set()
        except BaseException as exc:
            errs.append(exc)
        finally:
            finished.set()

    th = threading.Thread(target=consume, daemon=True)
    th.start()
    assert first_text.wait(2.0), "首 token 未到达 consumer"
    assert entered.wait(2.0), "provider 未进入阻塞"
    t0 = time.monotonic()
    loop.cancel("user")
    cancel_call = time.monotonic() - t0
    assert finished.wait(1.0), "取消后本轮未在有界时间内结束"
    elapsed = time.monotonic() - t0
    assert cancel_call < 0.5 and elapsed < 1.0, (cancel_call, elapsed)
    release.set()
    th.join(timeout=2.0)
    assert not th.is_alive()
    assert errs == [], errs
    assert not any(e.type == "error" for e in events), \
        [e.delta for e in events if e.type == "error"]
    dones = [e for e in events if e.type == "done"]
    assert len(dones) == 1 and dones[0].content == CANCELLED_MARKER, dones
    assert dones[0].usage is None, "未完成的 provider done usage 不得被消费"
    assert loop.turn_token.cancelled and loop.turn_token.reason == "user"
    # 取消不伪装 provider error；partial 内容入库（既有取消语义）
    assert not [e for e in ctx.events if e.kind == "sys_provider_error"]
    assists = [e for e in ctx.events if e.kind == "turn"
               and (e.payload.get("turn") or {}).get("role") == "assistant"]
    assert assists, "取消 partial 应入库"
    assert "部分输出" in str(assists[-1].payload), assists[-1].payload
    ends = [e for e in ctx.events if e.kind == "sys_turn_end"]
    assert len(ends) == 1 and ends[0].payload["status"] == "cancelled", \
        [e.payload for e in ends]
    print(f"✅ 挂起 provider 取消有界（回调 {cancel_call*1000:.1f}ms / "
          f"本轮退出 {elapsed*1000:.1f}ms）：partial 保留、无 provider error")


def test_cancel_before_first_token_bounded():
    """T1：未收到任何 token 即取消 → 有界结束、无伪造成 assistant、无 error。"""
    import threading
    import time
    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.types import CANCELLED_MARKER, StreamEvent

    started = threading.Event()
    release = threading.Event()

    class SilentHangingLLM:
        def stream(self, messages, tools=None, capabilities=None):
            started.set()
            release.wait(timeout=10.0)
            yield StreamEvent(type="text", delta="never")
            yield StreamEvent(type="done", content="never")

    ctx = ContextManager("SYS")
    loop = AgentLoop(llm=SilentHangingLLM(), context=ctx,
                     tools=ToolRegistry())
    events = []
    finished = threading.Event()

    def consume():
        try:
            for ev in loop.run_stream("任务"):
                events.append(ev)
        finally:
            finished.set()

    th = threading.Thread(target=consume, daemon=True)
    th.start()
    assert started.wait(2.0), "provider 未进入首事件阻塞"
    t0 = time.monotonic()
    loop.cancel("user")
    assert finished.wait(1.0), "首 token 前取消未在有界时间内结束"
    assert time.monotonic() - t0 < 1.0
    release.set()
    th.join(timeout=2.0)
    assert not any(e.type == "error" for e in events)
    dones = [e for e in events if e.type == "done"]
    assert len(dones) == 1 and dones[0].content == CANCELLED_MARKER, dones
    assists = [e for e in ctx.events if e.kind == "turn"
               and (e.payload.get("turn") or {}).get("role") == "assistant"]
    assert not assists, "无部分产物不得伪造 assistant 事件"
    ends = [e for e in ctx.events if e.kind == "sys_turn_end"]
    assert len(ends) == 1 and ends[0].payload["status"] == "cancelled"
    print("✅ 首 token 前取消：有界结束、不伪造 partial/error")


def test_cancel_during_tool_round_keeps_usage_and_no_tool_effect():
    """T1：工具调用轮取消 → 不执行挂起轮工具、保留前轮 usage、partial 入库。"""
    import threading
    import time
    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.types import CANCELLED_MARKER, StreamEvent, Usage

    entered = threading.Event()
    release = threading.Event()
    tool_calls = []

    class ToolThenHangLLM:
        def __init__(self):
            self.calls = 0

        def stream(self, messages, tools=None, capabilities=None):
            self.calls += 1
            if self.calls == 1:
                yield StreamEvent(type="tool_call", tool_call={
                    "id": "tc1", "name": "echo", "arguments": {"text": "x"}})
                yield StreamEvent(type="done", content="",
                                  usage=Usage(input_tokens=10, output_tokens=2))
            else:
                yield StreamEvent(type="text", delta="取消前文本")
                entered.set()
                release.wait(timeout=10.0)
                yield StreamEvent(type="done", content="should-not-consume",
                                  usage=Usage(input_tokens=99, output_tokens=9))

    tools = ToolRegistry()

    @tools.register(name="echo", description="echo",
                    parameters={"type": "object", "properties": {
                        "text": {"type": "string"}}})
    def echo(**kwargs):
        tool_calls.append(kwargs)
        return "ok"

    ctx = ContextManager("SYS")
    loop = AgentLoop(llm=ToolThenHangLLM(), context=ctx, tools=tools)
    events = []
    finished = threading.Event()

    def consume():
        try:
            for ev in loop.run_stream("任务"):
                events.append(ev)
        finally:
            finished.set()

    th = threading.Thread(target=consume, daemon=True)
    th.start()
    assert entered.wait(2.0), "第二调用未进入挂起"
    t0 = time.monotonic()
    loop.cancel("user")
    assert finished.wait(1.0), "工具轮后取消未在有界时间内结束"
    assert time.monotonic() - t0 < 1.0
    release.set()
    th.join(timeout=2.0)
    assert len(tool_calls) == 1, f"仅首轮工具应执行: {tool_calls}"
    assert not any(e.type == "error" for e in events)
    dones = [e for e in events if e.type == "done"]
    assert len(dones) == 1 and dones[0].content == CANCELLED_MARKER
    u = dones[0].usage
    assert u is not None and u.input_tokens == 10 and u.output_tokens == 2, \
        f"取消应保留已累积前轮 usage 且不消费挂起轮 usage: {u}"
    assists = [e for e in ctx.events if e.kind == "turn"
               and (e.payload.get("turn") or {}).get("role") == "assistant"]
    assert assists and "取消前文本" in str(assists[-1].payload)
    ends = [e for e in ctx.events if e.kind == "sys_turn_end"]
    assert len(ends) == 1 and ends[0].payload["status"] == "cancelled"
    assert not [e for e in ctx.events if e.kind == "sys_provider_error"]
    print("✅ 工具调用轮取消：挂起轮工具零执行、前轮 usage/partial 保留")


def test_normal_completion_and_late_cancel_no_misreport():
    """T1：正常完成不误取消；已完成回合 late/重复 cancel 不改终态/不误报。"""
    import time
    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.types import StreamEvent, Usage

    class NormalLLM:
        def stream(self, messages, tools=None, capabilities=None):
            yield StreamEvent(type="text", delta="完整回答")
            yield StreamEvent(type="done", content="完整回答",
                              usage=Usage(input_tokens=3, output_tokens=2))

    ctx = ContextManager("SYS")
    loop = AgentLoop(llm=NormalLLM(), context=ctx, tools=ToolRegistry())
    events = list(loop.run_stream("hi"))
    assert events[-1].type == "done" and events[-1].content == "完整回答"
    assert not loop.turn_token.cancelled and not loop.is_cancelled
    ends = [e for e in ctx.events if e.kind == "sys_turn_end"]
    assert len(ends) == 1 and ends[0].payload["status"] == "completed"
    t0 = time.monotonic()
    loop.cancel("late")
    assert time.monotonic() - t0 < 0.5
    loop.cancel("late-again")
    assert not loop.is_cancelled, "已完成回合 late cancel 不应误报 cancelled"
    assert len([e for e in ctx.events if e.kind == "sys_turn_end"]) == 1
    assert ends[0].payload["status"] == "completed"
    print("✅ 正常完成不误取消；已完成回合 late/重复 cancel 幂等不改判")


def test_cancel_before_first_turn_start_inherited_and_next_turn_runs():
    """首回合启动前取消不丢：新 token 继承取消快速退出；下一回合正常开始。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.types import CANCELLED_MARKER, StreamEvent

    class CountingLLM:
        def __init__(self):
            self.calls = 0

        def stream(self, messages, tools=None, capabilities=None):
            self.calls += 1
            yield StreamEvent(type="text", delta="正常回答")
            yield StreamEvent(type="done", content="正常回答")

    llm = CountingLLM()
    ctx = ContextManager("SYS")
    loop = AgentLoop(llm=llm, context=ctx, tools=ToolRegistry())

    # 仅创建生成器（_run_stream_body 尚未执行），模拟首回合启动前并发取消
    gen = loop.run_stream("首回合")
    loop.cancel("user")
    assert loop.is_cancelled is True
    events = list(gen)
    assert llm.calls == 0, f"首回合预取消不应调用 LLM: {llm.calls}"
    dones = [e for e in events if e.type == "done"]
    assert len(dones) == 1 and dones[0].content == CANCELLED_MARKER, dones
    assert loop.turn_token.cancelled and loop.turn_token.reason == "user"
    ends = [e for e in ctx.events if e.kind == "sys_turn_end"]
    assert len(ends) == 1 and ends[0].payload["status"] == "cancelled", \
        [e.payload for e in ends]

    # 上一已取消回合不污染下一回合：下一回合使用 fresh token 正常完成
    events2 = list(loop.run_stream("下一回合"))
    assert llm.calls == 1, f"下一回合应正常调用 LLM: {llm.calls}"
    assert not loop.is_cancelled
    dones2 = [e for e in events2 if e.type == "done"]
    assert len(dones2) == 1 and dones2[0].content == "正常回答", dones2
    ends2 = [e for e in ctx.events if e.kind == "sys_turn_end"]
    assert [e.payload["status"] for e in ends2] == ["cancelled", "completed"], \
        [e.payload for e in ends2]
    print("✅ 首回合启动前取消继承新 token；下一回合正常开始")


def test_late_cancel_after_completed_turn_does_not_poison_next_turn():
    """已完成回合 late cancel 幂等不改判；下一回合仍正常开始（fresh token）。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.types import StreamEvent

    class CountingLLM:
        def __init__(self):
            self.calls = 0

        def stream(self, messages, tools=None, capabilities=None):
            self.calls += 1
            text = f"回答{self.calls}"
            yield StreamEvent(type="text", delta=text)
            yield StreamEvent(type="done", content=text)

    llm = CountingLLM()
    ctx = ContextManager("SYS")
    loop = AgentLoop(llm=llm, context=ctx, tools=ToolRegistry())
    events1 = list(loop.run_stream("第一回合"))
    assert llm.calls == 1
    assert events1[-1].type == "done" and events1[-1].content == "回答1"
    assert not loop.is_cancelled

    loop.cancel("late")
    assert not loop.is_cancelled, "已完成回合晚取消不得改判 cancelled"
    ends = [e for e in ctx.events if e.kind == "sys_turn_end"]
    assert len(ends) == 1 and ends[0].payload["status"] == "completed", \
        [e.payload for e in ends]

    events2 = list(loop.run_stream("第二回合"))
    assert llm.calls == 2, f"下一回合应正常开始并调用 LLM: {llm.calls}"
    assert not loop.is_cancelled
    assert events2[-1].type == "done" and events2[-1].content == "回答2"
    ends2 = [e for e in ctx.events if e.kind == "sys_turn_end"]
    assert [e.payload["status"] for e in ends2] == ["completed", "completed"], \
        [e.payload for e in ends2]
    print("✅ 已完成回合 late cancel 幂等；下一回合正常开始")


if __name__ == "__main__":
    test_tool_execution_with_safety()
    test_safety_policy_deny()
    test_hook_before_tool_call()
    test_result_truncation()
    test_usage_sink_once()
    test_step_ready_after_assistant_durable()
    test_step_ready_terminal_without_new_step_is_silent()
    test_max_turns_unlimited_and_notice()
    test_d2_inject_messages_deny_texts()
    test_d2_inject_messages_default_byte_identical()
    test_cache_observer_turn_and_request_lifecycle()
    test_no_approval_port_fails_closed()
    test_copy_from_clones_compaction_and_rebinds_prefix()
    test_close_during_confirm_request_seals_batch()
    test_seal_after_partial_results_seals_remaining()
    test_finalizer_is_idempotent()
    test_normal_turn_no_synthetic()
    test_add_user_seals_tail_open_batch()
    test_add_user_rejects_interleaved_legacy()
    test_recover_interleaved_legacy_resets_timeline()
    test_recover_reports_usage_reset()
    test_recover_moves_existing_late_result_before_user()
    test_recover_duplicate_tool_result_dedup()
    test_recover_duplicate_after_user()
    test_recover_duplicate_and_missing()
    test_recover_mixed_known_unknown_result()
    test_recover_unknown_after_user()
    test_recover_unknown_and_missing()
    test_recover_unknown_only_turn()
    test_recover_clean_history_returns_empty()
    test_recover_clean_two_batches_is_noop()
    test_resume_clean_multi_tool_batches_build_ok()
    test_scan_clean_multi_batches_closed()
    test_scan_late_after_new_assistant_is_corrupt()
    test_scan_duplicate_after_new_assistant_is_corrupt()
    test_add_user_rejects_earlier_corrupt_batch()
    test_recover_late_after_new_assistant_build_ok()
    test_recover_duplicate_after_new_assistant_build_ok()
    test_scan_cross_batch_tool_turn_assigns_owner()
    test_scan_unknown_mixed_known()
    test_recover_drops_orphan_tool_only()
    test_recover_tail_open_is_append_only()
    test_late_result_does_not_create_orphan()
    test_close_write_failure_degrades_and_fails_visible()
    test_rebuild_core_recovers_interleaved_events()
    test_token_cancel_propagates_child()
    test_token_cancel_idempotent_first_reason()
    test_cancel_during_llm_stream_no_extra_request()
    test_cancel_during_approval_no_tool_effect()
    test_cancel_during_sync_tool_no_new_effect()
    test_tool_receives_turn_token()
    test_cancel_subagent_propagates()
    test_close_turn_writes_sys_turn_end()
    test_sys_turn_end_not_in_messages()
    test_tool_start_end_status()
    test_worker_leaked_is_not_cancelled()
    test_break_after_done_marks_completed()
    test_done_terminal_written_before_yield()
    test_break_after_done_does_not_cancel_background_child()
    test_break_before_done_marks_cancelled_consumer()
    test_normal_exhaust_marks_completed()
    test_exception_marks_failed()
    test_finish_idempotent()
    test_fail_cancels_token_and_children()
    test_fail_is_idempotent()
    test_complete_does_not_cancel_token()
    test_cancel_cancels_token()
    test_error_after_tool_start_cancels_child()
    test_fail_turn_end_status_failed()
    test_provider_error_classification()
    test_provider_error_durable_before_turn_end()
    test_provider_error_transport_exception()
    test_after_recovery_next_turn_cost()
    test_session_state_busy_write_failure_aborts_before_llm()
    test_session_state_retrying_write_failure_aborts()
    test_session_state_terminal_write_failure_degraded()
    test_session_state_busy_idle()
    test_session_state_interrupted()
    test_session_state_rebuild()
    test_provider_error_write_failure_marks_degraded()
    test_provider_error_write_failure_turn_failed_or_degraded()
    test_agent_loop_reentry_fail_fast()
    test_sys_turn_end_exactly_once()
    test_turn_token_cancel_listener_contract()
    test_agent_loop_cancel_does_not_wait_listeners()
    test_cancel_hanging_provider_bounded_and_partial_preserved()
    test_cancel_before_first_token_bounded()
    test_cancel_during_tool_round_keeps_usage_and_no_tool_effect()
    test_normal_completion_and_late_cancel_no_misreport()
    test_cancel_before_first_turn_start_inherited_and_next_turn_runs()
    test_late_cancel_after_completed_turn_does_not_poison_next_turn()
    print("\n" + "="*50)
    print("✅ All AgentLoop tests passed!")
    print("="*50)
