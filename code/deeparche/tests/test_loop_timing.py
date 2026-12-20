#!/usr/bin/env python3
"""core Loop step/approval 计时事实（PLAN-000454 T1 / OUT-000739）。

锁定语义（CONTRACT.md「计时与内部操作通知契约」/ DEC-000142 D2/D3）：

- 每次**完成且有真实 usage** 的模型调用产出一个 StepTiming：
  step_index 与 step_usages 下标 / step_ready.extra.step_index 同值；
  generation_ms 由 Loop 用单调时钟实测（模型调用开始→done）；
- 取消/异常/空回复/无 usage 不生成占位 step（缺失 = unknown），
  不伪造 0，不与 turn wall / turn generation_ms 混用；
- approval_wait_ms 记录审批请求→决策的实测累计等待；
  无审批/无决策/中断 = None（unknown），不用 0 伪装；
  请求未到达决策即取消/中断时 approval_wait_incomplete=true
  （已决策段保留实测值，部分等待不被当作完整）；
- 事实只在内存（AgentLoop.last_timing）：不落事件、不进模型消息、
  不改 Usage token/cost；工具耗时唯一源仍是 sys_tool_timing。

运行：python tests/test_loop_timing.py
"""

from __future__ import annotations

import dataclasses
import sys
import time
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

from deeparche.core.approval import APPROVED, ApprovalOutcome  # noqa: E402
from deeparche.core.context import ContextManager  # noqa: E402
from deeparche.core.loop import AgentLoop, LoopTiming, StepTiming  # noqa: E402
from deeparche.core.tools import ToolRegistry  # noqa: E402
from deeparche.core.types import (  # noqa: E402
    CANCELLED_MARKER,
    StreamEvent,
    Usage,
)
from deeparche.tests._approval_fixture import EchoPort  # noqa: E402


def _usage(input_tokens: int = 10, output_tokens: int = 5) -> Usage:
    return Usage(input_tokens=input_tokens, output_tokens=output_tokens,
                 calls=1)


def _tools() -> ToolRegistry:
    tools = ToolRegistry()

    @tools.register(
        name="echo",
        description="Echo tool",
        parameters={"type": "object",
                    "properties": {"text": {"type": "string"}}},
    )
    def echo(text: str) -> str:
        return f"Echo: {text}"

    return tools


def _ask_checker(name: str, resources) -> tuple[str, str]:
    return "ask", "测试需要审批"


class _BrokenPort:
    """request 直接失败的 port（审批请求未建立 → approval_wait unknown）。"""

    def request(self, **kwargs):
        raise RuntimeError("approval request boom")


def test_single_step_generation_and_timing_shape():
    """单 step：generation_ms 实测；LoopTiming 只承载 T1 字段。"""
    class _LLM:
        def stream(self, messages, tools=None, capabilities=None):
            time.sleep(0.03)
            yield StreamEvent(type="text", delta="ok")
            yield StreamEvent(type="done", usage=_usage())

    loop = AgentLoop(llm=_LLM(), context=ContextManager("SYS"),
                     tools=ToolRegistry())
    events = list(loop.run_stream("hi"))

    timing = loop.last_timing
    assert isinstance(timing, LoopTiming), timing
    assert len(timing.steps) == 1, timing.steps
    step = timing.steps[0]
    assert isinstance(step, StepTiming)
    assert step.step_index == 0
    assert isinstance(step.generation_ms, int) and step.generation_ms >= 15, (
        step.generation_ms)
    assert timing.approval_wait_ms is None
    assert timing.approval_wait_incomplete is False
    # 只承载 T1 字段：不得出现 turn wall/generation 副本（D2/D3）。
    assert {f.name for f in dataclasses.fields(LoopTiming)} == {
        "steps", "approval_wait_ms", "approval_wait_incomplete"}
    assert {f.name for f in dataclasses.fields(StepTiming)} == {
        "step_index", "generation_ms"}
    assert not hasattr(timing, "total_ms")
    assert not hasattr(timing, "generation_ms")
    assert not hasattr(timing, "duration_ms")
    assert "done" in [e.type for e in events]
    print("✅ 单 step generation duration 与 LoopTiming 字段形状")


def test_multi_step_indexes_align_with_step_usages_and_step_ready():
    """多 step：timing 下标与 step_usages / step_ready 同值（不复制 usage）。"""
    class _LLM:
        def __init__(self) -> None:
            self.turn = 0

        def stream(self, messages, tools=None, capabilities=None):
            self.turn += 1
            if self.turn == 1:
                yield StreamEvent(type="tool_call", tool_call={
                    "id": "c1", "name": "echo",
                    "arguments": {"text": "x"}})
                yield StreamEvent(type="done", usage=_usage())
            else:
                yield StreamEvent(type="text", delta="done")
                yield StreamEvent(type="done", usage=_usage())

    loop = AgentLoop(llm=_LLM(), context=ContextManager("SYS"),
                     tools=_tools())
    events = list(loop.run_stream("go"))
    timing = loop.last_timing

    assert [s.step_index for s in timing.steps] == [0, 1], timing.steps
    assert all(isinstance(s.generation_ms, int) for s in timing.steps)
    usage_events = [e for e in events if e.type == "usage"]
    ready = [e for e in events if e.type == "step_ready"]
    assert len(usage_events) == 2, len(usage_events)
    assert [e.extra["step_index"] for e in ready] == [0, 1], [
        e.extra for e in ready]
    # 不复制 usage/身份：StepTiming 只有 timing 字段。
    assert not hasattr(timing.steps[0], "usage")
    print("✅ 多 step timing 与 step_usages/step_ready 下标对齐")


def test_no_approval_turn_approval_wait_unknown():
    """无审批 = unknown（None），不用 0 伪装。"""
    class _LLM:
        def stream(self, messages, tools=None, capabilities=None):
            yield StreamEvent(type="text", delta="ok")
            yield StreamEvent(type="done", usage=_usage())

    loop = AgentLoop(llm=_LLM(), context=ContextManager("SYS"),
                     tools=ToolRegistry())
    list(loop.run_stream("hi"))
    assert loop.last_timing is not None
    assert loop.last_timing.approval_wait_ms is None
    print("✅ 无审批 approval_wait 保持 unknown（None）")


def test_approval_wait_measured():
    """审批请求→决策的等待实测；多 step 下 timing 与 approval 并行记录。"""
    class _LLM:
        def __init__(self) -> None:
            self.turn = 0

        def stream(self, messages, tools=None, capabilities=None):
            self.turn += 1
            if self.turn == 1:
                yield StreamEvent(type="tool_call", tool_call={
                    "id": "c1", "name": "echo",
                    "arguments": {"text": "approved"}})
                yield StreamEvent(type="done", usage=_usage())
            else:
                yield StreamEvent(type="text", delta="done")
                yield StreamEvent(type="done", usage=_usage())

    loop = AgentLoop(llm=_LLM(), context=ContextManager("SYS"),
                     tools=_tools(), safety_checker=_ask_checker,
                     approval=EchoPort())
    events = []
    for ev in loop.run_stream("go"):
        events.append(ev)
        if ev.type == "confirm_request":
            time.sleep(0.03)
            loop.resolve_confirm("approve")

    timing = loop.last_timing
    assert isinstance(timing.approval_wait_ms, int), timing.approval_wait_ms
    assert timing.approval_wait_ms >= 15, timing.approval_wait_ms
    assert timing.approval_wait_incomplete is False
    assert [s.step_index for s in timing.steps] == [0, 1], timing.steps
    tool_results = [e for e in events if e.type == "tool_result"]
    assert tool_results and "Echo: approved" in tool_results[0].tool_result
    print(f"✅ approval_wait 实测（{timing.approval_wait_ms}ms）")


def test_approval_request_failure_unknown_not_fabricated():
    """请求建立失败/无决策：approval_wait 保持 unknown，不补 0。"""
    class _LLM:
        def __init__(self) -> None:
            self.turn = 0

        def stream(self, messages, tools=None, capabilities=None):
            self.turn += 1
            if self.turn == 1:
                yield StreamEvent(type="tool_call", tool_call={
                    "id": "c1", "name": "echo", "arguments": {"text": "x"}})
                yield StreamEvent(type="done", usage=_usage())
            else:
                yield StreamEvent(type="text", delta="denied")
                yield StreamEvent(type="done", usage=_usage())

    loop = AgentLoop(llm=_LLM(), context=ContextManager("SYS"),
                     tools=_tools(), safety_checker=_ask_checker,
                     approval=_BrokenPort())
    events = list(loop.run_stream("go"))
    timing = loop.last_timing
    assert timing.approval_wait_ms is None, timing.approval_wait_ms
    assert timing.approval_wait_incomplete is False
    assert not [e for e in events if e.type == "confirm_request"]
    results = [e for e in events if e.type == "tool_result"]
    assert results and results[0].tool_status == "error"
    print("✅ 审批请求失败 approval_wait unknown（不伪造 0）")


def test_no_usage_done_no_step_timing():
    """done 无 usage：无 step 身份 → 不生成 step timing（不伪造）。"""
    class _LLM:
        def stream(self, messages, tools=None, capabilities=None):
            yield StreamEvent(type="text", delta="ok")
            yield StreamEvent(type="done")

    loop = AgentLoop(llm=_LLM(), context=ContextManager("SYS"),
                     tools=ToolRegistry())
    list(loop.run_stream("hi"))
    assert loop.last_timing is not None
    assert loop.last_timing.steps == [], loop.last_timing.steps
    assert loop.last_timing.approval_wait_ms is None
    print("✅ 无 usage 的 done 不生成占位 step timing")


def test_empty_reply_step_timing_recorded():
    """空回复（有 done+usage、无内容）仍是真实 step：记录 generation。"""
    class _LLM:
        def stream(self, messages, tools=None, capabilities=None):
            time.sleep(0.02)
            yield StreamEvent(type="done", usage=_usage())

    loop = AgentLoop(llm=_LLM(), context=ContextManager("SYS"),
                     tools=ToolRegistry())
    list(loop.run_stream("hi"))
    timing = loop.last_timing
    assert len(timing.steps) == 1, timing.steps
    assert timing.steps[0].step_index == 0
    assert isinstance(timing.steps[0].generation_ms, int)
    print("✅ 空回复的 step generation 记录（不伪造/不丢弃）")


def test_cancel_during_stream_no_fabricated_step():
    """取消中断：未完成调用不生成 step timing。"""
    class _LLM:
        def stream(self, messages, tools=None, capabilities=None):
            yield StreamEvent(type="text", delta="partial")
            yield StreamEvent(type="done", usage=_usage())

    loop = AgentLoop(llm=_LLM(), context=ContextManager("SYS"),
                     tools=ToolRegistry())
    events = []
    for ev in loop.run_stream("hi"):
        events.append(ev)
        if ev.type == "text":
            loop.cancel()

    timing = loop.last_timing
    assert timing is not None
    assert timing.steps == [], timing.steps
    assert timing.approval_wait_ms is None
    done = [e for e in events if e.type == "done"]
    assert done and done[-1].content == CANCELLED_MARKER
    print("✅ 取消中断不伪造 step/approval timing")


def test_consumer_close_during_approval_unknown():
    """消费方在 confirm_request 处关闭：无决策 → approval_wait unknown。"""
    class _LLM:
        def stream(self, messages, tools=None, capabilities=None):
            yield StreamEvent(type="tool_call", tool_call={
                "id": "c1", "name": "echo", "arguments": {"text": "x"}})
            yield StreamEvent(type="done", usage=_usage())

    loop = AgentLoop(llm=_LLM(), context=ContextManager("SYS"),
                     tools=_tools(), safety_checker=_ask_checker,
                     approval=EchoPort())
    gen = loop.run_stream("go")
    for ev in gen:
        if ev.type == "confirm_request":
            gen.close()
            break
    timing = loop.last_timing
    assert timing is not None
    assert timing.approval_wait_ms is None
    assert timing.approval_wait_incomplete is True
    # 已完成的模型调用仍保留真实 generation 事实；只有未决审批是 unknown。
    assert [s.step_index for s in timing.steps] == [0], timing.steps
    assert isinstance(timing.steps[0].generation_ms, int)
    print("✅ 审批中关闭：approval_wait unknown（不悬挂/不伪造）")


def test_partial_approval_wait_marked_incomplete():
    """多审批中取消：已决策段保留实测值，但显式标记 incomplete。"""
    class _LLM:
        def stream(self, messages, tools=None, capabilities=None):
            yield StreamEvent(type="tool_call", tool_call={
                "id": "c1", "name": "echo", "arguments": {"text": "a"}})
            yield StreamEvent(type="tool_call", tool_call={
                "id": "c2", "name": "echo", "arguments": {"text": "b"}})
            yield StreamEvent(type="done", usage=_usage())

    loop = AgentLoop(llm=_LLM(), context=ContextManager("SYS"),
                     tools=_tools(), safety_checker=_ask_checker,
                     approval=EchoPort())
    gen = loop.run_stream("go")
    resolved = 0
    for ev in gen:
        if ev.type == "confirm_request":
            if resolved == 0:
                resolved += 1
                time.sleep(0.03)
                loop.resolve_confirm("approve")
            else:
                gen.close()
                break
    timing = loop.last_timing
    assert timing is not None
    assert isinstance(timing.approval_wait_ms, int)
    assert timing.approval_wait_ms >= 15
    assert timing.approval_wait_incomplete is True
    assert [s.step_index for s in timing.steps] == [0], timing.steps
    print("✅ 多审批取消：已决策段实测 + incomplete 标记")


def test_llm_exception_no_fabricated_step():
    """LLM 异常终止：无完成 usage → 不生成 step timing。"""
    class _LLM:
        def stream(self, messages, tools=None, capabilities=None):
            yield StreamEvent(type="text", delta="partial")
            raise RuntimeError("stream boom")

    loop = AgentLoop(llm=_LLM(), context=ContextManager("SYS"),
                     tools=ToolRegistry())
    events = list(loop.run_stream("hi"))
    timing = loop.last_timing
    assert timing is not None
    assert timing.steps == [], timing.steps
    assert timing.approval_wait_ms is None
    assert [e for e in events if e.type == "error"]
    print("✅ LLM 异常不伪造 step/approval timing")


def test_timing_reset_per_turn_no_stale():
    """每次回合替换 LoopTiming——不残留上一回合事实。"""
    class _LLM:
        def stream(self, messages, tools=None, capabilities=None):
            yield StreamEvent(type="text", delta="ok")
            yield StreamEvent(type="done", usage=_usage())

    loop = AgentLoop(llm=_LLM(), context=ContextManager("SYS"),
                     tools=ToolRegistry())
    list(loop.run_stream("first"))
    first = loop.last_timing
    assert first is not None and len(first.steps) == 1
    list(loop.run_stream("second"))
    second = loop.last_timing
    assert second is not None and second is not first
    assert len(second.steps) == 1, second.steps
    print("✅ 跨回合 LoopTiming 重置（无 stale）")


def main() -> int:
    tests = [
        test_single_step_generation_and_timing_shape,
        test_multi_step_indexes_align_with_step_usages_and_step_ready,
        test_no_approval_turn_approval_wait_unknown,
        test_approval_wait_measured,
        test_approval_request_failure_unknown_not_fabricated,
        test_no_usage_done_no_step_timing,
        test_empty_reply_step_timing_recorded,
        test_cancel_during_stream_no_fabricated_step,
        test_consumer_close_during_approval_unknown,
        test_partial_approval_wait_marked_incomplete,
        test_llm_exception_no_fabricated_step,
        test_timing_reset_per_turn_no_stale,
    ]
    for test in tests:
        test()
    print(f"✅ all {len(tests)} loop timing tests passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
