#!/usr/bin/env python3
"""orch TurnTiming 聚合/持久化（PLAN-000454 T3 / OUT-000740）。

锁定语义（CONTRACT.md「计时与内部操作通知契约」/ DEC-000142 D2/D3）：

- `sys_turn_meta.duration_ms`（run_turn wall）与 `generation_ms`
  （assistant usage.elapsed）继续 canonical；`timing` 只新增
  queue_wait_ms/tool_total_ms/approval_wait_ms/compaction_ms/steps[]，
  不写 total_ms/generation_ms 副本；
- `steps[]` 只承载 timing（step_index/generation_ms/tool_ms），
  step 身份/usage 继续复用 step_usages/step_ready，不复制；
- queue_wait 由产品传入（缺失 = unknown）；tool_total 来自既有
  sys_tool_timing（唯一 canonical，不替代工具事件）；compaction 来自
  sys_internal actual end 的实测 duration_ms（按 operation_id 去重）；
- 缺失 = unknown（字段省略，不补 0）；0 只表示真实测得 0；
- 取消/异常/partial turn 形状稳定：只记录已完成的真实事实；
- 一个 turn 一条 assistant-target sys_turn_meta；timing 不进模型字节。

运行：python tests/test_turn_timing.py
"""

from __future__ import annotations

import dataclasses
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

from deeparche.core.compaction import (  # noqa: E402
    SCHEMA_STATUS_SOFT_FALLBACK,
    CompactionPolicy,
    Summarizer,
    SummaryResult,
)
from deeparche.core.context import ContextManager  # noqa: E402
from deeparche.core.loop import AgentLoop  # noqa: E402
from deeparche.core.tools import ToolRegistry  # noqa: E402
from deeparche.core.types import (  # noqa: E402
    CANCELLED_MARKER,
    Part,
    StreamEvent,
    Turn,
    Usage,
)
from deeparche.orch.turn import (  # noqa: E402
    TurnStepTiming,
    TurnTiming,
    run_turn,
    turn_timing_from_meta,
)
from deeparche.tests._approval_fixture import EchoPort  # noqa: E402

_SUMMARY = (
    "## Goal\n- [GOAL] T3 TurnTiming\n"
    "## Constraints & Preferences\n- [约束] 不改压缩算法\n"
    "## Completed Work\n- [已执行] timing 聚合\n"
    "## Current State\n- [下一步] 验证\n"
    "## Blockers\n- (none)\n"
    "## Key Decisions\n- [决策] sys_turn_meta.timing\n"
    "## Pending User Asks\n- (none)\n"
    "## Critical Context & Files\n- orch/turn.py\n"
)

_ALLOWED_TIMING_KEYS = {
    "queue_wait_ms", "tool_total_ms", "approval_wait_ms",
    "compaction_ms", "steps",
}
_ALLOWED_STEP_KEYS = {"step_index", "generation_ms", "tool_ms"}


class _Store:
    sessions_dir = None

    def __init__(self) -> None:
        self.saved: list[str] = []

    def save_index(self, session_id, **kwargs):
        self.saved.append(session_id)


class _RecordingJournal:
    """最小 EventJournal：记录完整事件 dict（durable replay 证据）。"""

    def __init__(self) -> None:
        self.events: list[dict] = []
        self.flushed = 0

    def sync_existing(self, events):
        self.events.extend(events)

    def append(self, event, *, critical=None):
        self.events.append(event.to_dict())

    def flush(self):
        self.flushed += 1


def _usage(input_tokens: int = 10, output_tokens: int = 5,
           elapsed: float | None = None) -> Usage:
    return Usage(input_tokens=input_tokens, output_tokens=output_tokens,
                 calls=1, elapsed=elapsed)


def _tools(delay: float = 0.0) -> ToolRegistry:
    tools = ToolRegistry()

    @tools.register(
        name="echo",
        description="Echo tool",
        parameters={"type": "object",
                    "properties": {"text": {"type": "string"}}},
    )
    def echo(text: str) -> str:
        if delay:
            time.sleep(delay)
        return f"Echo: {text}"

    return tools


def _ask_checker(name: str, resources) -> tuple[str, str]:
    return "ask", "测试需要审批"


def _consume_run(loop, user_input, media_parts=None, subagent_mgr=None,
                 cost_tracker=None, messages_log=None):
    """真实 loop.run_stream 消费：正文 + 取消终态（done.content）。"""
    parts: list[str] = []
    reasoning: list[str] = []
    tool_msgs: list[dict] = []
    done_content = None
    for ev in loop.run_stream(user_input):
        if ev.type == "text":
            parts.append(ev.delta or "")
        elif ev.type == "reasoning":
            reasoning.append(ev.delta or "")
        elif ev.type == "tool_result":
            tool_msgs.append({"id": ev.tool_call_id, "name": ev.tool_name,
                              "result": ev.tool_result})
        elif ev.type == "done":
            done_content = ev.content
    content = done_content if done_content is not None else "".join(parts)
    return (content, tool_msgs, "".join(reasoning), {})


def _drive(loop, ctx, *, queue_wait_ms=None, consume=None, session_mgr=None):
    """最小 run_turn 驱动（真实 loop/context；会话存储为内存 fake）。"""
    return run_turn(
        loop=loop, user_input="hi", messages_log=[],
        session=SimpleNamespace(checkpoint={}, system_message="SYS"),
        session_mgr=session_mgr or _Store(), current_session_id="sid-t3",
        components=SimpleNamespace(), cost_tracker=None,
        args=SimpleNamespace(), consume=consume or _consume_run,
        context=ctx, user_ts="2026-12-16T00:00:00Z",
        queue_wait_ms=queue_wait_ms)


def _assistant_meta(ctx, start_seq: int):
    assistant_eid = None
    for ev in ctx.events:
        if int(ev.seq) <= start_seq or ev.kind != "turn":
            continue
        turn = ev.payload.get("turn") or {}
        if turn.get("role") == "assistant":
            assistant_eid = ev.event_id
    assert assistant_eid, "回合内没有 assistant 事件"
    metas = [ev.payload for ev in ctx.events
             if ev.kind == "sys_turn_meta"
             and ev.payload.get("target_event_id") == assistant_eid]
    assert len(metas) == 1, f"assistant-target sys_turn_meta 应恰一条: {metas}"
    return assistant_eid, metas[0]


def _after_seq(ctx) -> int:
    return int(ctx.events[-1].seq) if ctx.events else 0


class _TextLLM:
    def stream(self, messages, tools=None, capabilities=None):
        yield StreamEvent(type="text", delta="ok")
        yield StreamEvent(type="done", usage=_usage(elapsed=0.25))


def test_single_step_timing_shape_and_canonical_top_level():
    """正常单 step：顶层 canonical；timing 只新增阶段，无 total/生成副本。"""
    ctx = ContextManager("SYS")
    loop = AgentLoop(llm=_TextLLM(), context=ctx, tools=ToolRegistry())
    start = _after_seq(ctx)
    result = _drive(loop, ctx, queue_wait_ms=123)

    _, meta = _assistant_meta(ctx, start)
    assert isinstance(meta["duration_ms"], int) and meta["duration_ms"] >= 0
    # 生成耗时由 loop 实测写入 usage.elapsed（TG1 同源；快 fake 可为 0）；
    # T3 只做搬运，不改变顶层 canonical 语义。
    assert isinstance(meta["generation_ms"], int)
    assert result.display_meta["duration_ms"] == meta["duration_ms"]
    assert result.display_meta["generation_ms"] == meta["generation_ms"]

    timing_raw = meta["timing"]
    assert set(timing_raw) <= _ALLOWED_TIMING_KEYS, timing_raw
    assert "total_ms" not in timing_raw
    assert "generation_ms" not in timing_raw
    timing = turn_timing_from_meta(meta)
    assert isinstance(timing, TurnTiming)
    assert timing.queue_wait_ms == 123
    assert timing.tool_total_ms == 0          # 无工具 = 真实测得 0
    assert timing.approval_wait_ms is None    # 无审批 = unknown
    assert timing.compaction_ms is None       # 无压缩 = unknown
    assert len(timing.steps) == 1, timing.steps
    step = timing.steps[0]
    assert step.step_index == 0
    assert isinstance(step.generation_ms, int) and step.generation_ms >= 0
    assert step.tool_ms == 0
    assert set(step.to_dict()) == _ALLOWED_STEP_KEYS

    # typed 投影只承载 timing 字段；无 usage/身份/总耗时副本。
    assert {f.name for f in dataclasses.fields(TurnTiming)} == {
        "queue_wait_ms", "tool_total_ms", "approval_wait_ms",
        "compaction_ms", "steps"}
    assert {f.name for f in dataclasses.fields(TurnStepTiming)} == {
        "step_index", "generation_ms", "tool_ms"}
    print("✅ 单 step：顶层 canonical + timing 仅新增阶段（无副本）")


def test_multi_step_parallel_tools_step_and_total():
    """多 step + 并行工具：step tool_ms 与 turn tool_total 同源可解释。"""
    class _LLM:
        def __init__(self) -> None:
            self.turn = 0

        def stream(self, messages, tools=None, capabilities=None):
            self.turn += 1
            if self.turn == 1:
                yield StreamEvent(type="tool_call", tool_call={
                    "id": "c1", "name": "echo", "arguments": {"text": "a"}})
                yield StreamEvent(type="tool_call", tool_call={
                    "id": "c2", "name": "echo", "arguments": {"text": "b"}})
                yield StreamEvent(type="done", usage=_usage())
            else:
                yield StreamEvent(type="text", delta="done")
                yield StreamEvent(type="done", usage=_usage())

    ctx = ContextManager("SYS")
    loop = AgentLoop(llm=_LLM(), context=ctx, tools=_tools(delay=0.01))
    start = _after_seq(ctx)
    _drive(loop, ctx)

    _, meta = _assistant_meta(ctx, start)
    assert "queue_wait_ms" not in meta["timing"], meta["timing"]  # 无队列
    timing = turn_timing_from_meta(meta)
    assert [s.step_index for s in timing.steps] == [0, 1], timing.steps
    assert all(isinstance(s.generation_ms, int) for s in timing.steps)
    assert timing.steps[0].tool_ms is not None
    assert timing.steps[0].tool_ms >= 15, timing.steps[0].tool_ms
    assert timing.steps[1].tool_ms == 0
    assert timing.tool_total_ms == (timing.steps[0].tool_ms
                                    + timing.steps[1].tool_ms)
    # 工具耗时唯一 canonical 仍是 sys_tool_timing；本聚合不复制事件。
    tool_events = [ev for ev in ctx.events if ev.kind == "sys_tool_timing"]
    assert len(tool_events) == 2, len(tool_events)
    print(f"✅ 多 step/并行工具 tool_total={timing.tool_total_ms}ms"
          "（= step 之和）")


def test_approval_wait_written_when_complete():
    """审批实测：approval_wait_ms 写入（完整决策段）。"""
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
                yield StreamEvent(type="text", delta="ok")
                yield StreamEvent(type="done", usage=_usage())

    def _consume(loop, user_input, media_parts=None, subagent_mgr=None,
                 cost_tracker=None, messages_log=None):
        parts = []
        for ev in loop.run_stream(user_input):
            if ev.type == "text":
                parts.append(ev.delta or "")
            elif ev.type == "confirm_request":
                time.sleep(0.03)
                loop.resolve_confirm("approve")
        return ("".join(parts), [], "", {})

    ctx = ContextManager("SYS")
    loop = AgentLoop(llm=_LLM(), context=ctx, tools=_tools(),
                     safety_checker=_ask_checker, approval=EchoPort())
    start = _after_seq(ctx)
    _drive(loop, ctx, consume=_consume)

    _, meta = _assistant_meta(ctx, start)
    timing = turn_timing_from_meta(meta)
    assert isinstance(timing.approval_wait_ms, int), timing
    assert timing.approval_wait_ms >= 15, timing.approval_wait_ms
    print(f"✅ 审批完成段 approval_wait={timing.approval_wait_ms}ms")


def test_approval_incomplete_omitted_unknown():
    """审批未决（消费方关闭）：approval_wait 缺失 = unknown（不冒充完整）。"""
    class _LLM:
        def stream(self, messages, tools=None, capabilities=None):
            yield StreamEvent(type="tool_call", tool_call={
                "id": "c1", "name": "echo", "arguments": {"text": "x"}})
            yield StreamEvent(type="done", usage=_usage())

    def _consume(loop, user_input, media_parts=None, subagent_mgr=None,
                 cost_tracker=None, messages_log=None):
        gen = loop.run_stream(user_input)
        for ev in gen:
            if ev.type == "confirm_request":
                gen.close()
                break
        return ("", [], "", {})

    ctx = ContextManager("SYS")
    loop = AgentLoop(llm=_LLM(), context=ctx, tools=_tools(),
                     safety_checker=_ask_checker, approval=EchoPort())
    start = _after_seq(ctx)
    _drive(loop, ctx, consume=_consume)

    _, meta = _assistant_meta(ctx, start)
    timing = turn_timing_from_meta(meta)
    assert timing is not None
    assert timing.approval_wait_ms is None, timing
    assert "approval_wait_ms" not in meta["timing"], meta["timing"]
    assert [s.step_index for s in timing.steps] == [0], timing.steps
    print("✅ 审批未决 approval_wait 缺失（unknown，不冒充完整）")


def test_cancelled_turn_records_only_completed_steps():
    """取消：只保留已完成 step 的 timing；未完成调用不伪造。"""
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
                yield StreamEvent(type="text", delta="partial")
                yield StreamEvent(type="done", usage=_usage())

    def _consume(loop, user_input, media_parts=None, subagent_mgr=None,
                 cost_tracker=None, messages_log=None):
        for ev in loop.run_stream(user_input):
            if ev.type == "text":
                loop.cancel()
        return (CANCELLED_MARKER, [], "", {})

    ctx = ContextManager("SYS")
    loop = AgentLoop(llm=_LLM(), context=ctx, tools=_tools())
    start = _after_seq(ctx)
    result = _drive(loop, ctx, consume=_consume)
    assert result.cancelled is True

    _, meta = _assistant_meta(ctx, start)
    assert meta.get("stopped") is True
    timing = turn_timing_from_meta(meta)
    assert timing is not None
    assert [s.step_index for s in timing.steps] == [0], timing.steps
    raw = meta["timing"]
    assert set(raw) <= _ALLOWED_TIMING_KEYS, raw
    for step in raw["steps"]:
        assert set(step) <= _ALLOWED_STEP_KEYS, step
    print("✅ 取消回合：只记录已完成 step（形状稳定，不伪造）")


def test_early_cancel_no_timing_meta_absent():
    """首调用即取消且无已完成 step：无 timing 事实 -> 不写 timing 键。"""
    class _LLM:
        def stream(self, messages, tools=None, capabilities=None):
            yield StreamEvent(type="text", delta="partial")
            yield StreamEvent(type="done", usage=_usage())

    def _consume(loop, user_input, media_parts=None, subagent_mgr=None,
                 cost_tracker=None, messages_log=None):
        for ev in loop.run_stream(user_input):
            if ev.type == "text":
                loop.cancel()
        return (CANCELLED_MARKER, [], "", {})

    ctx = ContextManager("SYS")
    loop = AgentLoop(llm=_LLM(), context=ctx, tools=ToolRegistry())
    start = _after_seq(ctx)
    result = _drive(loop, ctx, consume=_consume)
    assert result.cancelled is True
    _, meta = _assistant_meta(ctx, start)
    assert "timing" not in meta, meta
    print("✅ 首调用取消：timing 键缺失（unknown，不伪造）")


def test_llm_exception_no_assistant_meta():
    """异常终止且无 assistant 事件：不写 assistant timing（诚实缺失）。"""
    class _LLM:
        def stream(self, messages, tools=None, capabilities=None):
            raise RuntimeError("stream boom")
            yield StreamEvent(type="done")  # pragma: no cover

    ctx = ContextManager("SYS")
    loop = AgentLoop(llm=_LLM(), context=ctx, tools=ToolRegistry())
    start = _after_seq(ctx)
    _drive(loop, ctx)
    metas = [ev.payload for ev in ctx.events
             if ev.kind == "sys_turn_meta" and int(ev.seq) > start]
    assert all("timing" not in meta for meta in metas), metas
    print("✅ 异常无 assistant：不伪造 timing（缺失 = unknown）")


def test_compaction_ms_from_actual_end_events():
    """compaction_ms 来自 sys_internal actual end 实测 duration（去重/求和）。"""
    def _consume(loop, user_input, media_parts=None, subagent_mgr=None,
                 cost_tracker=None, messages_log=None):
        parts = []
        for ev in loop.run_stream(user_input):
            if ev.type == "text":
                parts.append(ev.delta or "")
        ctx = loop.context
        ctx.append_control("sys_internal", {
            "kind": "compaction", "operation_id": "op-1",
            "phase": "start", "status": "running"}, critical=True)
        ctx.append_control("sys_internal", {
            "kind": "compaction", "operation_id": "op-1", "phase": "end",
            "status": "succeeded", "duration_ms": 40}, critical=True)
        ctx.append_control("sys_internal", {
            "kind": "compaction", "operation_id": "op-2", "phase": "end",
            "status": "failed", "stage": "persist", "duration_ms": 60},
            critical=True)
        ctx.append_control("sys_internal", {
            "kind": "compaction", "operation_id": "op-1", "phase": "end",
            "status": "succeeded", "duration_ms": 40}, critical=True)
        return ("".join(parts), [], "", {})

    ctx = ContextManager("SYS")
    loop = AgentLoop(llm=_TextLLM(), context=ctx, tools=ToolRegistry())
    start = _after_seq(ctx)
    _drive(loop, ctx, consume=_consume)

    _, meta = _assistant_meta(ctx, start)
    timing = turn_timing_from_meta(meta)
    assert timing.compaction_ms == 100, timing.compaction_ms
    print("✅ compaction_ms = 100（end 实测求和；start/重复被忽略）")


class _FixedSummarizer(Summarizer):
    def summarize(self, messages, instructions="", **kwargs):
        return SummaryResult(_SUMMARY, SCHEMA_STATUS_SOFT_FALLBACK)


def test_mid_turn_compaction_keeps_early_tool_unknown():
    """真实回合内压缩 evict 热窗口：边界前 step 的 tool_ms 保持 unknown。"""
    ctx = ContextManager("SYS")
    for i in range(6):
        ctx.add_user(f"用户问题 {i}（历史内容）" * 2)
        ctx.add_assistant(Turn(role="assistant", parts=[
            Part(type="text", text=f"助手回答 {i}" + "内容" * 40)]))
    journal = _RecordingJournal()
    ctx.attach_event_journal(journal)
    policy = CompactionPolicy(
        max_tokens=1000, tail_turns=2, tail_tokens=0,
        pinned_user_policy="none", summarizer=_FixedSummarizer())
    policy.api_input = 500           # 首次检查未越 hard（0.8×1000）
    assert policy.maybe_compact(list(ctx.turns)) is None

    class _LLM:
        def __init__(self) -> None:
            self.turn = 0

        def stream(self, messages, tools=None, capabilities=None):
            self.turn += 1
            usage = Usage(input_tokens=850, output_tokens=5, calls=1)
            if self.turn == 1:
                yield StreamEvent(type="tool_call", tool_call={
                    "id": "c1", "name": "echo", "arguments": {"text": "x"}})
                yield StreamEvent(type="done", usage=usage)
            else:
                yield StreamEvent(type="text", delta="ok")
                yield StreamEvent(type="done", usage=usage)

    loop = AgentLoop(llm=_LLM(), context=ctx, tools=_tools(delay=0.005),
                     compaction=policy, max_turns=3)
    start = _after_seq(ctx)
    _drive(loop, ctx)

    assert any(ev.kind == "sys_compaction" and int(ev.seq) > start
               for ev in ctx.events), "测试前提：回合内必须发生压缩"
    _, meta = _assistant_meta(ctx, start)
    timing = turn_timing_from_meta(meta)
    assert [s.step_index for s in timing.steps] == [0, 1], timing.steps
    # 压缩边界前的 sys_tool_timing 已被 evict（durable 仍在）：
    # 不能低报为 0，保持 unknown；边界后 step 无工具 = 真实 0。
    assert timing.steps[0].tool_ms is None, timing.steps[0]
    assert timing.steps[1].tool_ms == 0, timing.steps[1]
    assert timing.tool_total_ms is None, timing.tool_total_ms
    print("✅ 真实回合内压缩：evict 边界前 tool_ms 保持 unknown")


def test_read_projection_legacy_invalid_and_queue_validation():
    """读取投影：缺失/非法 = None；bool/负数/字符串不当作 ms。"""
    assert turn_timing_from_meta(None) is None
    assert turn_timing_from_meta({}) is None
    assert turn_timing_from_meta({"timing": None}) is None
    assert turn_timing_from_meta({"timing": {}}) is None
    assert turn_timing_from_meta({"timing": {"total_ms": 5}}) is None
    assert turn_timing_from_meta({"timing": {"queue_wait_ms": True}}) is None
    assert turn_timing_from_meta({"timing": {"queue_wait_ms": -1}}) is None
    assert turn_timing_from_meta({"timing": {"queue_wait_ms": "9"}}) is None

    timing = turn_timing_from_meta({"timing": {
        "queue_wait_ms": 0,
        "tool_total_ms": 12,
        "steps": [
            {"step_index": 0, "generation_ms": 30, "tool_ms": 12},
            {"step_index": True, "generation_ms": 1},
            {"step_index": 1, "generation_ms": -5},
            "not-a-step",
        ]}})
    assert isinstance(timing, TurnTiming)
    assert timing.queue_wait_ms == 0
    assert timing.tool_total_ms == 12
    assert [s.step_index for s in timing.steps] == [0, 1]
    assert timing.steps[0].to_dict() == {
        "step_index": 0, "generation_ms": 30, "tool_ms": 12}
    assert timing.steps[1].to_dict() == {"step_index": 1}

    # 旧会话：sys_turn_meta 无 timing 仍可读（返回 None，不迁移/不补写）。
    ctx = ContextManager("SYS")
    ctx.append_control("sys_turn_meta", {
        "target_event_id": "ev-old", "duration_ms": 100}, critical=True)
    old_meta = [ev.payload for ev in ctx.events
                if ev.kind == "sys_turn_meta"][0]
    assert turn_timing_from_meta(old_meta) is None
    print("✅ 读取投影：缺失/旧会话 = None；非法值不伪造")


def test_timing_not_in_model_bytes():
    """timing 只进控制事件；模型消息字节零变化。"""
    ctx = ContextManager("SYS")
    loop = AgentLoop(llm=_TextLLM(), context=ctx, tools=ToolRegistry())
    _drive(loop, ctx, queue_wait_ms=42)

    messages = ctx.build_messages()
    blob = json.dumps(messages, ensure_ascii=False)
    for needle in ("queue_wait_ms", "tool_total_ms",
                   "approval_wait_ms", "compaction_ms"):
        assert needle not in blob, f"timing 字段进入模型字节: {needle}"
    turns_text = json.dumps(
        [t.to_dict() for t in ctx.turns], ensure_ascii=False)
    assert "queue_wait_ms" not in turns_text
    assert "tool_total_ms" not in turns_text
    assert any(ev.kind == "sys_turn_meta" for ev in ctx.events)
    print("✅ timing 不进模型字节（build_messages/turns 均无）")


def test_durable_replay_roundtrip():
    """sys_turn_meta.timing durable 写入后可 replay（round-trip 稳定）。"""
    journal = _RecordingJournal()
    ctx = ContextManager("SYS")
    ctx.attach_event_journal(journal)
    loop = AgentLoop(llm=_TextLLM(), context=ctx, tools=ToolRegistry())
    _drive(loop, ctx, queue_wait_ms=7, session_mgr=_Store())

    metas = [ev for ev in journal.events
             if ev.get("kind") == "sys_turn_meta"
             and isinstance(ev.get("payload", {}).get("timing"), dict)]
    assert len(metas) == 1, metas
    raw = metas[0]["payload"]["timing"]
    replayed = TurnTiming.from_dict(raw)
    assert isinstance(replayed, TurnTiming)
    assert replayed.to_dict() == raw
    assert replayed.queue_wait_ms == 7
    assert replayed.steps and replayed.steps[0].step_index == 0
    print("✅ durable sys_turn_meta.timing replay round-trip")


def main() -> int:
    tests = [
        test_single_step_timing_shape_and_canonical_top_level,
        test_multi_step_parallel_tools_step_and_total,
        test_approval_wait_written_when_complete,
        test_approval_incomplete_omitted_unknown,
        test_cancelled_turn_records_only_completed_steps,
        test_early_cancel_no_timing_meta_absent,
        test_llm_exception_no_assistant_meta,
        test_compaction_ms_from_actual_end_events,
        test_mid_turn_compaction_keeps_early_tool_unknown,
        test_read_projection_legacy_invalid_and_queue_validation,
        test_timing_not_in_model_bytes,
        test_durable_replay_roundtrip,
    ]
    for test in tests:
        test()
    print(f"✅ all {len(tests)} turn timing tests passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
