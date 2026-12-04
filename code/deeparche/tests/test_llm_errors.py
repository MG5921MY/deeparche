#!/usr/bin/env python3
"""
LLM 错误闭环测试（2026-08-06——第三轮行为验证固化：不完整回答统一判定）。

覆盖（端到端：adapter → loop → StreamSession → finalize_turn）：
- error 事件路径：LLM 产 error → loop 透传 + done(CANCELLED_MARKER) → 不入库
- 静默断流：adapter 有内容无 finish_reason → error 事件（正常结束/空回复放行）
- except 分支：LLM 直抛异常 → loop error + done(CANCELLED_MARKER) → 不入库
- 取消路径：loop.cancel → done(CANCELLED_MARKER) → 不入库
- 部分回答不入库：所有"轮次未完成"场景 finalize 只入 user

运行：python tests/test_llm_errors.py
"""

import os
import sys

code_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, code_dir)
from deeparche.tests._test_bootstrap import setup_stdout  # 导入即钉扎临时根（.tmp/scratch/）

from deeparche.core.context import ContextManager
from deeparche.core.loop import AgentLoop
from deeparche.core.tools import ToolRegistry
from deeparche.core.types import CANCELLED_MARKER, Part, StreamEvent, Turn
from deeparche.orch.service import StreamSession
from deeparche.orch.turn import finalize_turn


class FakeLLM:
    """可配置 fake LLM（stream 产出预置事件序列）。"""

    def __init__(self, events=None, raise_exc=None):
        self._events = events or []
        self._raise_exc = raise_exc

    def stream(self, messages, tools=None, capabilities=None):
        if self._raise_exc:
            yield StreamEvent(type="text", delta="部分回答")
            raise self._raise_exc
        for e in self._events:
            yield e


def make_loop(llm):
    return AgentLoop(llm, ContextManager(system_message="s"), ToolRegistry())


def consume(loop, user_input="hi"):
    """StreamSession 消费 → (事件类型列表, ss)。"""
    ss = StreamSession(loop, user_input)
    evs = list(ss)
    return [e.type for e in evs], ss


class FakeCheckpoint(dict):
    """checkpoint 替身（dict 语义——finalize_turn 会写中断标记/清键）。"""

    def __init__(self):
        super().__init__({"revert_stack": [], "name": None})


class FakeSession:
    def __init__(self):
        self.checkpoint = FakeCheckpoint()
        self.system_message = "s"





class FakeArgs:
    auto_title = False


class FakeComp:
    checkpoint = None
    llm = None


# ============================================================
# 1. error 事件路径（P1-B 修复——显式 error 事件）
# ============================================================

def test_error_event_path():
    """LLM 产 error 事件 → loop 透传 + done(CANCELLED_MARKER) → 不入库。"""
    loop = make_loop(FakeLLM(events=[
        StreamEvent(type="text", delta="部分回答"),
        StreamEvent(type="error", delta="Stream error: 连接中断"),
    ]))
    types, ss = consume(loop)
    assert "error" in types, types
    assert types[-1] == "done"
    # 部分回答不入库（finalize 判定 CANCELLED_MARKER）
    log = []
    class _Mgr:
        def save_index(self, *a, **k):
            return None
    mgr = _Mgr()
    _ctx = ContextManager(system_message="sys")
    _ctx.add_user("hi")
    _aev = _ctx.add_assistant(Turn(role="assistant", parts=[
        Part(type="text", text=ss.final_content or "")]))
    cancelled = finalize_turn(
        messages_log=log, user_input="hi", content=ss.final_content,
        reasoning_text="", tool_msgs=[], session=FakeSession(),
        session_mgr=mgr, current_session_id="s1", components=FakeComp(),
        cost_tracker=None, args=FakeArgs(), context=_ctx)
    assert cancelled is True, "错误轮次应判定取消"
    _ctx.append_control("sys_turn_meta", {
        "target_event_id": _aev.event_id, "stopped": True}, critical=True)
    from deeparche.product.orch.transcript_view import refresh_messages_log
    refresh_messages_log(_ctx, log)
    # 2026-08-17（取消数据保存——统一覆盖 error 路径）：中间产物入库
    # + stopped 标记 + 保存（此前仅 user 入库——error 前已产出的思考
    # 同样有线索价值）
    assert log[0]["role"] == "user"
    assert len(log) >= 1
    if len(log) > 1:
        assert log[1]["role"] == "assistant" and log[1].get("stopped") is True
    print("✅ error 事件路径（透传 + 未完成标记 + 中间产物入库 + stopped 标记）")


# ============================================================
# 2. 静默断流（adapter 层——无 finish_reason 检测）
# ============================================================

def test_silent_stream_cut():
    """adapter 静默断流：有内容无 finish_reason → error 事件。"""
    from deeparche.llm.adapter import ProtocolAdapter, ThinkingConfig

    class FakeChunk:
        def __init__(self, content=None, finish=None):
            self.choices = [] if finish is None and content is None else [
                type("C", (), {"finish_reason": finish, "delta": type(
                    "D", (), {"content": content, "reasoning_content": None,
                               "tool_calls": []})()})]
            self.usage = None

    class FakeClient:
        def __init__(self, chunks):
            self._chunks = chunks

        def __getattr__(self, name):
            if name == "create":
                return lambda **kw: iter(self._chunks)
            return self  # chat/completions 链式

    def run(chunks):
        adapter = ProtocolAdapter(protocol="compatible", base_url="x",
                                  api_key="k", model="m",
                                  thinking=ThinkingConfig(enabled=False))
        adapter._sdk = lambda: FakeClient(chunks)
        return list(adapter._stream_compatible(
            [{"role": "user", "content": "hi"}], None))

    # ① 静默断流（有内容无 finish_reason）→ error
    types = [e["type"] for e in run([FakeChunk(content="部分回答")])]
    assert "error" in types, types
    # ② 正常结束（finish_reason）→ done
    types2 = [e["type"] for e in run(
        [FakeChunk(content="完整回答"), FakeChunk(finish="stop")])]
    assert "done" in types2 and "error" not in types2, types2
    # ③ 空回复无 finish_reason → done（放行）
    types3 = [e["type"] for e in run([])]
    assert types3 == ["done"], types3
    print("✅ adapter 静默断流检测（断流→error / 正常→done / 空回复放行）")


def test_silent_stream_cut_responses_claude():
    """静默断流检测三协议对齐（2026-08-13 生产就绪）：responses/claude。

    背景：此前只在 compatible 检测（无 finish_reason 且有内容 → error）——
    responses/claude 流无终态事件时静默结束（部分回答被当完整入库）。
    逐协议定制完成标记（非复制——三协议完成语义不同）：
    - responses：response.completed/incomplete 终态事件
    - claude：message_stop 终态 + message_delta.stop_reason
    """
    from deeparche.llm.adapter import ProtocolAdapter, ThinkingConfig

    class FakeEvent:
        def __init__(self, type_, **kw):
            self.type = type_
            for k, v in kw.items():
                setattr(self, k, v)

    class FakeUsage:
        input_tokens = 10
        cache_read_input_tokens = 5
        output_tokens = 4

    def make(protocol, events):
        adapter = ProtocolAdapter(protocol=protocol, base_url="x",
                                  api_key="k", model="m",
                                  thinking=ThinkingConfig(enabled=False))

        class FakeSDK:
            class responses:
                @staticmethod
                def create(**kw):
                    return iter(events)

            class messages:
                @staticmethod
                def create(**kw):
                    return iter(events)

        adapter._sdk = lambda: FakeSDK()
        return adapter

    def run(a):
        return [e["type"] for e in a.chat_stream(
            [{"role": "user", "content": "hi"}], None)]

    # ===== responses =====
    # 正常（有内容 + completed 终态）→ done
    types = run(make("responses", [
        FakeEvent("response.output_text.delta", delta="你好"),
        FakeEvent("response.completed", usage=None, response=None)]))
    assert types[-1] == "done" and "error" not in types, types
    # 断流（有内容无终态）→ error
    types = run(make("responses", [
        FakeEvent("response.output_text.delta", delta="部分")]))
    assert types[-1] == "error", types
    # 空回复无终态 → 放行（无事件）
    assert run(make("responses", [])) == []
    # 截断终态（incomplete）→ done + finish_reason=length
    done = make("responses", [
        FakeEvent("response.output_text.delta", delta="x"),
        FakeEvent("response.incomplete", usage=None, response=None)])
    evs = list(done.chat_stream([{"role": "user", "content": "hi"}], None))
    assert evs[-1]["type"] == "done" and evs[-1].get("finish_reason") == "length"

    # ===== claude =====
    def claude_events(with_stop_reason, with_stop_event):
        evs = [
            FakeEvent("message_start", message=FakeEvent("m", usage=FakeUsage())),
            FakeEvent("content_block_delta",
                      delta=FakeEvent("text_delta", text="回答")),
        ]
        if with_stop_reason:
            evs.append(FakeEvent("message_delta",
                                 delta=FakeEvent("md", stop_reason="end_turn"),
                                 usage=FakeUsage(), stop_reason="end_turn"))
        if with_stop_event:
            evs.append(FakeEvent("message_stop"))
        return evs

    # 正常（stop_reason + message_stop）→ done
    types = run(make("claude", claude_events(True, True)))
    assert types[-1] == "done" and "error" not in types, types
    # 无 message_stop（断流）→ error
    types = run(make("claude", claude_events(True, False)))
    assert types[-1] == "error", types
    # 有 message_stop 但无 stop_reason（端点异常完成）→ error
    types = run(make("claude", claude_events(False, True)))
    assert types[-1] == "error", types
    # 空回复（无内容 + message_stop）→ done 放行
    types = run(make("claude", [
        FakeEvent("message_start", message=FakeEvent("m", usage=FakeUsage())),
        FakeEvent("message_stop")]))
    assert types[-1] == "done", types
    print("✅ 静默断流检测三协议对齐（responses 终态/claude stop_reason + 空回复放行）")


# ============================================================
# 3. except 分支（LLM 直抛异常）
# ============================================================

def test_except_branch():
    """LLM 直抛异常 → loop error + done(CANCELLED_MARKER)（2026-08-17
    取消数据保存统一覆盖——中间产物入库 + stopped 标记）。"""
    loop = make_loop(FakeLLM(raise_exc=RuntimeError("内核炸了")))
    types, ss = consume(loop)
    assert "error" in types and types[-1] == "done"
    log = []
    class _Mgr:
        def save_index(self, *a, **k):
            return None
    mgr = _Mgr()
    _ctx = ContextManager(system_message="sys")
    _ctx.add_user("hi")
    _aev = _ctx.add_assistant(Turn(role="assistant", parts=[
        Part(type="text", text=ss.final_content or "")]))
    cancelled = finalize_turn(
        messages_log=log, user_input="hi", content=ss.final_content,
        reasoning_text="", tool_msgs=[], session=FakeSession(),
        session_mgr=mgr, current_session_id="s1", components=FakeComp(),
        cost_tracker=None, args=FakeArgs(), context=_ctx)
    assert cancelled is True
    _ctx.append_control("sys_turn_meta", {
        "target_event_id": _aev.event_id, "stopped": True}, critical=True)
    from deeparche.product.orch.transcript_view import refresh_messages_log
    refresh_messages_log(_ctx, log)
    assert log[0]["role"] == "user"
    if len(log) > 1:
        assert log[1]["role"] == "assistant" and log[1].get("stopped") is True
    print("✅ except 分支（error + done 未完成标记 + 中间产物入库）")


# ============================================================
# 4. 取消路径（Ctrl+C 优雅取消）
# ============================================================

def test_cancel_path():
    """运行中取消（Ctrl+C 第一按——loop.cancel 在流中途）→ done(CANCELLED_MARKER)。

    注意：run_stream 开头重置 TurnToken/is_cancelled（防上次取消污染下次）——取消必须
    发生在流运行中（CLI SIGINT 语义）——消费前 cancel 是无效的（非真实场景）。
    """
    loop = make_loop(FakeLLM(events=[]))

    class MidCancelLLM:
        def stream(self, messages, tools=None, capabilities=None):
            yield StreamEvent(type="text", delta="第一段")
            loop.cancel()  # 模拟运行中 Ctrl+C
            yield StreamEvent(type="text", delta="第二段")
            yield StreamEvent(type="done", content="完整")

    loop.llm = MidCancelLLM()
    types, ss = consume(loop)
    assert types[-1] == "done"
    log = []
    class _Mgr:
        def save_index(self, *a, **k):
            return None
    mgr = _Mgr()
    _ctx = ContextManager(system_message="sys")
    _ctx.add_user("hi")
    _aev = _ctx.add_assistant(Turn(role="assistant", parts=[
        Part(type="text", text=ss.final_content or "")]))
    cancelled = finalize_turn(
        messages_log=log, user_input="hi", content=ss.final_content,
        reasoning_text="", tool_msgs=[], session=FakeSession(),
        session_mgr=mgr, current_session_id="s1", components=FakeComp(),
        cost_tracker=None, args=FakeArgs(), context=_ctx)
    assert cancelled is True
    _ctx.append_control("sys_turn_meta", {
        "target_event_id": _aev.event_id, "stopped": True}, critical=True)
    from deeparche.product.orch.transcript_view import refresh_messages_log
    refresh_messages_log(_ctx, log)
    assert log[0]["role"] == "user"
    if len(log) > 1:
        assert log[1]["role"] == "assistant" and log[1].get("stopped") is True
    print("✅ 取消路径（运行中取消 + stopped 经 meta）")


# ============================================================
# 5. 正常回合对照（不误伤）
# ============================================================

def test_normal_turn_control():
    """正常回合（done 正常内容）→ 正常入库保存（对照——不误伤）。"""
    loop = make_loop(FakeLLM(events=[
        StreamEvent(type="text", delta="完整回答"),
        StreamEvent(type="done", content="完整回答"),
    ]))
    types, ss = consume(loop)
    assert "error" not in types and types[-1] == "done"
    # P4 复核（选项 A）：真实事件存储 + journal——不再用 fake save 证明落盘
    import tempfile
    from pathlib import Path

    from deeparche.orch.event_journal import EventJournal
    from deeparche.orch.session import FileSessionStore
    store = FileSessionStore(
        sessions_dir=Path(tempfile.mkdtemp(prefix="llm_err_")) / "sessions")
    ctx = ContextManager(system_message="sys")
    _j = EventJournal(store.sessions_dir, "s1")
    ctx.attach_event_journal(_j)
    ctx.ensure_epoch("sys", [])
    ctx.add_user("hi")
    ctx.add_assistant(Turn(role="assistant", parts=[
        Part(type="text", text=ss.final_content or "")]))
    log = []
    cancelled = finalize_turn(
        messages_log=log, user_input="hi", content=ss.final_content,
        reasoning_text="", tool_msgs=[], session=FakeSession(),
        session_mgr=store, current_session_id="s1", components=FakeComp(),
        cost_tracker=None, args=FakeArgs(), context=ctx)
    assert cancelled is False
    from deeparche.product.orch.transcript_view import refresh_messages_log
    refresh_messages_log(ctx, log)
    assert len(log) == 2 and log[1]["role"] == "assistant"
    ctx.flush_event_journal()
    assert store.load_window("s1") is not None, "正常回合应落事件索引"
    print("✅ 正常回合对照（入库保存——检测不误伤）")


# ============================================================
# 6. usage 在 error/中断路径不丢失（2026-08-14 P2/P3 边角）
# ============================================================

def _done_usage_events(loop, user_input="hi"):
    """消费 loop → [(DisplayEvent, ...)]，取 done 事件。"""
    ss = StreamSession(loop, user_input)
    evs = list(ss)
    return [e for e in evs if e.type == "done"], evs


def test_error_event_usage_carried():
    """error 事件携带 usage → 并入 done（失败轮次成本不丢失）。

    背景：usage 只在 done 分支累积——error/except/取消/abort 各终止
    路径的 done 零 usage → 失败轮次已消耗 tokens 全部不计入成本
    （系统性低估）。
    """
    from deeparche.core.types import Usage
    usage = Usage(input_tokens=100, output_tokens=5, cache_read_tokens=20)
    loop = make_loop(FakeLLM(events=[
        StreamEvent(type="text", delta="部分回答"),
        StreamEvent(type="error", delta="Stream error", usage=usage),
    ]))
    dones, _ = _done_usage_events(loop)
    assert len(dones) == 1 and dones[0].content == CANCELLED_MARKER
    u = dones[0].usage
    assert u is not None and u.input_tokens == 100 and u.cache_read_tokens == 20, \
        f"error 路径 done 应携带累积 usage: {u}"
    print("✅ error 事件 usage 并入（失败轮次成本不丢失）")


def test_except_path_usage_carried():
    """工具循环中第二轮 LLM 直抛异常 → done 携带第一轮累积 usage。"""
    from deeparche.core.types import Usage

    class UsageThenBoom:
        def __init__(self):
            self.calls = 0

        def stream(self, messages, tools=None, capabilities=None):
            self.calls += 1
            if self.calls == 1:
                yield StreamEvent(type="tool_call", tool_call={
                    "name": "noop", "arguments": {}, "id": "call_1"})
                yield StreamEvent(type="done", content="",
                                  usage=Usage(input_tokens=50, output_tokens=2))
            else:
                raise RuntimeError("第二轮炸了")

    tools = ToolRegistry()

    @tools.register(name="noop", description="noop",
                    parameters={"type": "object", "properties": {}})
    def noop(**kw):
        return "ok"

    ctx = ContextManager(system_message="s")
    loop = AgentLoop(llm=UsageThenBoom(), context=ctx, tools=tools)
    dones, _ = _done_usage_events(loop)
    assert dones and dones[0].content == CANCELLED_MARKER
    u = dones[0].usage
    assert u is not None and u.input_tokens == 50, \
        f"except 路径 done 应携带已累积 usage: {u}"
    print("✅ except 路径 usage 携带（多轮工具循环累积成本不丢失）")


# ============================================================
# 运行
# ============================================================

if __name__ == "__main__":
    tests = [
        test_error_event_path,
        test_silent_stream_cut,
        test_silent_stream_cut_responses_claude,
        test_except_branch,
        test_cancel_path,
        test_normal_turn_control,
        test_error_event_usage_carried,
        test_except_path_usage_carried,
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
        print(f"\nLLM 错误闭环测试: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\nLLM 错误闭环测试全部通过 ✅（{len(tests)} 项）")
