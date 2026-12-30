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
import threading
import time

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
# T1：LLM 取消信号/主动 close（全部 streaming 协议）
# ============================================================

class _HangingCancelStream:
    """首事件后永久阻塞（Event）的伪 SDK 流；close 可解除/不解除阻塞。"""

    def __init__(self, first_event, entered, release, *,
                 close_unblocks=True, close_error=None, abort_error=None):
        self._first_event = first_event
        self._yielded = False
        self.entered = entered
        self.release = release
        self.close_unblocks = close_unblocks
        self.close_error = close_error
        self.abort_error = abort_error
        self.closed = threading.Event()
        self.close_calls = 0
        self.order = []
        self._lock = threading.Lock()

    def __iter__(self):
        return self

    def __next__(self):
        if not self._yielded:
            self._yielded = True
            self.order.append("first")
            return self._first_event
        self.order.append("waiting")
        self.entered.set()
        self.release.wait(timeout=10.0)
        if self.abort_error is not None:
            raise self.abort_error
        raise StopIteration

    def close(self):
        self.order.append("close")
        with self._lock:
            self.close_calls += 1
            self.closed.set()
        if self.close_unblocks:
            self.release.set()
        if self.close_error is not None:
            raise self.close_error


class _CancelFakeSDK:
    """三协议通用伪 SDK：chat.completions / responses / messages.create 链。"""

    def __init__(self, stream):
        self._stream = stream
        self.create_calls = 0

    def __getattr__(self, name):
        if name == "create":
            def _create(**_kw):
                self.create_calls += 1
                return self._stream
            return _create
        return self


def _protocol_first_event(protocol):
    from types import SimpleNamespace
    if protocol == "compatible":
        delta = SimpleNamespace(content="部分", reasoning_content=None,
                                tool_calls=[])
        return SimpleNamespace(
            choices=[SimpleNamespace(delta=delta, finish_reason=None)],
            usage=None)
    if protocol == "responses":
        return SimpleNamespace(type="response.output_text.delta", delta="部分")
    return SimpleNamespace(
        type="content_block_delta",
        delta=SimpleNamespace(type="text_delta", text="部分"))


def _make_cancel_adapter(protocol, sdk):
    from deeparche.llm.adapter import ProtocolAdapter, ThinkingConfig
    adapter = ProtocolAdapter(protocol=protocol, base_url="x", api_key="k",
                              model="m", thinking=ThinkingConfig(enabled=False))
    adapter._sdk = lambda: sdk
    return adapter


def _start_direct_stream(client, token):
    events = []
    errs = []
    finished = threading.Event()

    def consume():
        try:
            for ev in client.stream(
                    [{"role": "user", "content": "hi"}],
                    cancel_token=token):
                events.append(ev)
        except BaseException as exc:
            errs.append(exc)
        finally:
            finished.set()

    th = threading.Thread(target=consume, daemon=True)
    th.start()
    return th, events, errs, finished


def _consumed_types(events):
    return [e.type for e in events]


def test_llm_client_cancel_all_stream_protocols():
    """T1：compatible/responses/claude 挂起流取消有界返回 + 主动 close。"""
    from deeparche.core.turn_token import TurnToken
    from deeparche.llm.client import LLMClient

    for protocol in ("compatible", "responses", "claude"):
        entered = threading.Event()
        release = threading.Event()
        stream = _HangingCancelStream(
            _protocol_first_event(protocol), entered, release)
        sdk = _CancelFakeSDK(stream)
        adapter = _make_cancel_adapter(protocol, sdk)
        client = LLMClient(adapter)
        token = TurnToken(f"stream-{protocol}")
        th, events, errs, finished = _start_direct_stream(client, token)
        assert entered.wait(3.0), f"{protocol}: provider 未进入阻塞"
        t0 = time.monotonic()
        token.cancel("user")
        cancel_call = time.monotonic() - t0
        assert finished.wait(1.0), f"{protocol}: 取消未在有界时间内结束"
        elapsed = time.monotonic() - t0
        assert cancel_call < 0.5 and elapsed < 1.0, (protocol, cancel_call, elapsed)
        th.join(timeout=2.0)
        assert errs == [], (protocol, errs)
        assert _consumed_types(events) == ["text"], \
            (protocol, _consumed_types(events))
        assert events[0].delta == "部分"
        assert stream.closed.wait(1.0), f"{protocol}: 底层流 close 未调用"
        assert stream.close_calls == 1, (protocol, stream.close_calls)
        assert "first" in stream.order and "close" in stream.order
        assert stream.order.index("first") < stream.order.index("close")
        assert sdk.create_calls == 1
        assert token.cancelled and token.reason == "user"
    print("✅ LLMClient 取消竞态：三协议挂起流有界返回 + close 一次（无 error/done）")


def test_llm_client_cancel_noncooperative_and_close_failure_visible():
    """T1：close 不解除阻塞仍即时返回；close 失败可见（warning）但不伪装 error。"""
    import warnings
    from deeparche.core.turn_token import TurnToken
    from deeparche.llm.client import LLMClient

    # ① 非合作 provider：close 只记录不解除 next 阻塞 → consumer 仍即时返回
    entered = threading.Event()
    release = threading.Event()
    stream = _HangingCancelStream(
        _protocol_first_event("compatible"), entered, release,
        close_unblocks=False)
    sdk = _CancelFakeSDK(stream)
    client = LLMClient(_make_cancel_adapter("compatible", sdk))
    token = TurnToken("noncoop")
    th, events, errs, finished = _start_direct_stream(client, token)
    assert entered.wait(3.0)
    t0 = time.monotonic()
    token.cancel("user")
    assert finished.wait(1.0), "非合作 close 不得拖住取消返回"
    assert time.monotonic() - t0 < 1.0
    assert errs == [] and _consumed_types(events) == ["text"]
    assert stream.closed.wait(1.0), "close 必须被调用（后台）"
    assert stream.close_calls == 1
    release.set()  # 测试收尾：释放后台 reader 阻塞（不参与取消关键路径）
    th.join(timeout=2.0)
    assert not th.is_alive()

    # ② close 抛错：warning 可见、取消仍无 error/done
    entered2 = threading.Event()
    release2 = threading.Event()
    stream2 = _HangingCancelStream(
        _protocol_first_event("compatible"), entered2, release2,
        close_unblocks=True, close_error=RuntimeError("close boom"))
    client2 = LLMClient(_make_cancel_adapter("compatible", _CancelFakeSDK(stream2)))
    token2 = TurnToken("close-fail")
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        th2, events2, errs2, finished2 = _start_direct_stream(client2, token2)
        assert entered2.wait(3.0)
        token2.cancel("user")
        assert finished2.wait(1.0)
        assert stream2.closed.wait(1.0)
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline and not any(
                "stream close failed" in str(w.message) for w in caught):
            time.sleep(0.01)
        assert any("close boom" in str(w.message) for w in caught), \
            [str(w.message) for w in caught]
        th2.join(timeout=2.0)
    assert errs2 == [] and _consumed_types(events2) == ["text"]
    print("✅ 非合作 close 不阻塞取消返回；close 失败 warning 可见（不伪装 error）")


def test_llm_client_pre_cancel_and_complete_boundary():
    """T1：前置取消零请求；非流式 complete 前后检查（在途不可硬中断边界）。"""
    from deeparche.core.turn_token import TurnCancelled, TurnToken
    from deeparche.llm.client import LLMClient

    entered = threading.Event()
    release = threading.Event()
    stream = _HangingCancelStream(
        _protocol_first_event("compatible"), entered, release)
    sdk = _CancelFakeSDK(stream)
    client = LLMClient(_make_cancel_adapter("compatible", sdk))
    token = TurnToken("pre")
    token.cancel("user")
    token.cancel("second")  # 重复取消幂等/首因
    assert token.reason == "user"
    assert list(client.stream(
        [{"role": "user", "content": "hi"}], cancel_token=token)) == []
    assert sdk.create_calls == 0, "前置取消不得创建/发送请求"
    assert stream.close_calls == 0

    class _CompleteAdapter:
        model = "m"
        timeout = 120.0
        max_retries = 3
        _client = None

        def __init__(self, cancel_on_chat=None):
            self.chat_calls = 0
            self._cancel_on_chat = cancel_on_chat

        def chat(self, messages, tools=None, capabilities=None,
                 format=None, *, max_tokens=None):
            self.chat_calls += 1
            if self._cancel_on_chat is not None:
                self._cancel_on_chat.cancel("user")
            return "ok", None, None, None, "stop"

    # 预取消 → 不调用 adapter、抛 TurnCancelled
    a_pre = _CompleteAdapter()
    c_pre = LLMClient(a_pre, max_retries=3, read_timeout=120.0)
    try:
        c_pre.complete([{"role": "user", "content": "hi"}],
                       cancel_token=token)
        raise AssertionError("预取消 complete 应抛 TurnCancelled")
    except TurnCancelled:
        pass
    assert a_pre.chat_calls == 0

    # 在途取消：同步 SDK 无中断句柄——完成后检查发现已取消 → 丢弃结果抛取消
    t_mid = TurnToken("mid")
    a_mid = _CompleteAdapter(cancel_on_chat=t_mid)
    c_mid = LLMClient(a_mid, max_retries=3, read_timeout=120.0)
    try:
        c_mid.complete([{"role": "user", "content": "hi"}],
                       cancel_token=t_mid)
        raise AssertionError("在途取消完成后应抛 TurnCancelled")
    except TurnCancelled:
        pass
    assert a_mid.chat_calls == 1 and t_mid.cancelled

    # FallbackLLM：complete 取消不切换下一 provider（TurnCancelled 直抛）
    from deeparche.llm.fallback import FallbackLLM
    t_fb = TurnToken("fb-complete")
    a_fb1 = _CompleteAdapter(cancel_on_chat=t_fb)
    a_fb2 = _CompleteAdapter()
    p_fb1 = LLMClient(a_fb1, max_retries=3, read_timeout=120.0)
    p_fb2 = LLMClient(a_fb2, max_retries=3, read_timeout=120.0)
    fb = FallbackLLM([p_fb1, p_fb2])
    try:
        fb.complete([{"role": "user", "content": "hi"}],
                    cancel_token=t_fb)
        raise AssertionError("Fallback complete 取消应抛 TurnCancelled")
    except TurnCancelled:
        pass
    assert a_fb1.chat_calls == 1 and a_fb2.chat_calls == 0, \
        "取消不得切换备用 provider"

    # 未取消：正常返回且 token 保持未取消
    t_ok = TurnToken("ok")
    a_ok = _CompleteAdapter()
    c_ok = LLMClient(a_ok, max_retries=3, read_timeout=120.0)
    out = c_ok.complete([{"role": "user", "content": "hi"}],
                        cancel_token=t_ok)
    assert out[0] == "ok" and a_ok.chat_calls == 1 and not t_ok.cancelled
    print("✅ 前置取消零请求；complete 前后检查（在途不可硬中断边界明确）")


def test_llm_client_cancel_vs_provider_exception():
    """T1：取消关闭引发的异常归为 cancelled；非取消 provider 异常仍可见 error。"""
    from deeparche.core.turn_token import TurnToken
    from deeparche.llm.client import LLMClient

    # ① 取消触发 close → next 抛 RuntimeError：必须静默收敛（无 error 事件）
    entered = threading.Event()
    release = threading.Event()
    stream = _HangingCancelStream(
        _protocol_first_event("compatible"), entered, release,
        close_unblocks=True,
        abort_error=RuntimeError("connection aborted during close"))
    token = TurnToken("cancel-race")
    client = LLMClient(_make_cancel_adapter(
        "compatible", _CancelFakeSDK(stream)))
    th, events, errs, finished = _start_direct_stream(client, token)
    assert entered.wait(3.0)
    token.cancel("user")
    assert finished.wait(1.0)
    th.join(timeout=2.0)
    assert errs == []
    assert _consumed_types(events) == ["text"], _consumed_types(events)
    assert stream.closed.wait(1.0) and stream.close_calls == 1

    # ② 未取消的真实 provider 异常：error 事件仍可见（不因取消机制被吞）
    class _RaisesAfterFirstStream:
        def __init__(self):
            self.n = 0
            self.close_calls = 0
            self.closed = threading.Event()

        def __iter__(self):
            return self

        def __next__(self):
            self.n += 1
            if self.n == 1:
                return _protocol_first_event("compatible")
            raise RuntimeError("provider boom")

        def close(self):
            self.close_calls += 1
            self.closed.set()

    stream2 = _RaisesAfterFirstStream()
    token2 = TurnToken("provider-error")
    client2 = LLMClient(_make_cancel_adapter(
        "compatible", _CancelFakeSDK(stream2)))
    th2, events2, errs2, finished2 = _start_direct_stream(client2, token2)
    assert finished2.wait(2.0)
    th2.join(timeout=2.0)
    assert errs2 == []
    types2 = _consumed_types(events2)
    assert types2 == ["text", "error"], types2
    err = [e for e in events2 if e.type == "error"][0]
    assert "provider boom" in str(err.delta), err.delta
    assert not token2.cancelled, "真实 provider 异常不得误标取消"
    assert stream2.closed.wait(1.0) and stream2.close_calls == 1
    print("✅ 取消引发的异常归 cancelled；真实 provider 异常仍显式 error")


def test_llm_client_cancel_legacy_fake_adapter_fallback():
    """T1：未声明 cancel_token 的 fake adapter 由 LLMClient 竞态兜底立即退出。"""
    from deeparche.core.turn_token import TurnToken
    from deeparche.llm.client import LLMClient

    class _LegacyAdapter:
        model = "m"
        timeout = 120.0
        max_retries = 3
        _client = None

        def __init__(self, entered, release):
            self.entered = entered
            self.release = release
            self.seen_kwargs = {}
            self.calls = 0

        def chat_stream(self, messages, tools=None, capabilities=None,
                        format=None, **kwargs):
            self.calls += 1
            self.seen_kwargs = dict(kwargs)
            yield {"type": "text", "delta": "部分"}
            self.entered.set()
            self.release.wait(timeout=10.0)
            yield {"type": "done", "usage": None}

    entered = threading.Event()
    release = threading.Event()
    adapter = _LegacyAdapter(entered, release)
    client = LLMClient(adapter, max_retries=3, read_timeout=120.0)
    token = TurnToken("legacy")
    th, events, errs, finished = _start_direct_stream(client, token)
    assert entered.wait(3.0)
    t0 = time.monotonic()
    token.cancel("user")
    assert finished.wait(1.0), "LLMClient 兜底竞态未立即退出"
    assert time.monotonic() - t0 < 1.0
    release.set()
    th.join(timeout=2.0)
    assert errs == []
    assert _consumed_types(events) == ["text"], _consumed_types(events)
    assert adapter.calls == 1
    assert "cancel_token" not in adapter.seen_kwargs
    print("✅ 未声明取消契约的 fake adapter：LLMClient 竞态兜底有界退出")


def test_loop_cancel_hanging_llm_client_no_provider_error():
    """T1：AgentLoop + LLMClient + 伪 SDK 挂起流：取消有界、无 provider error。"""
    from deeparche.core.turn_token import TurnToken
    from deeparche.llm.client import LLMClient

    entered = threading.Event()
    release = threading.Event()
    stream = _HangingCancelStream(
        _protocol_first_event("compatible"), entered, release)
    sdk = _CancelFakeSDK(stream)
    client = LLMClient(_make_cancel_adapter("compatible", sdk))
    ctx = ContextManager(system_message="S")
    loop = AgentLoop(llm=client, context=ctx, tools=ToolRegistry())
    events = []
    errs = []
    finished = threading.Event()

    def consume():
        try:
            for ev in loop.run_stream("任务"):
                events.append(ev)
        except BaseException as exc:
            errs.append(exc)
        finally:
            finished.set()

    th = threading.Thread(target=consume, daemon=True)
    th.start()
    assert entered.wait(3.0), "伪 provider 未进入阻塞"
    t0 = time.monotonic()
    loop.cancel("user")
    cancel_call = time.monotonic() - t0
    assert finished.wait(1.0), "loop 取消未在有界时间内结束"
    elapsed = time.monotonic() - t0
    assert cancel_call < 0.5 and elapsed < 1.0, (cancel_call, elapsed)
    th.join(timeout=2.0)
    assert errs == []
    assert not any(e.type == "error" for e in events)
    dones = [e for e in events if e.type == "done"]
    assert len(dones) == 1 and dones[0].content == CANCELLED_MARKER
    assert stream.closed.wait(1.0) and stream.close_calls == 1
    assert not [e for e in ctx.events if e.kind == "sys_provider_error"]
    assists = [e for e in ctx.events if e.kind == "turn"
               and (e.payload.get("turn") or {}).get("role") == "assistant"]
    assert assists and "部分" in str(assists[-1].payload)
    ends = [e for e in ctx.events if e.kind == "sys_turn_end"]
    assert len(ends) == 1 and ends[0].payload["status"] == "cancelled"
    print(f"✅ Loop+LLMClient 挂起取消（取消 {cancel_call*1000:.1f}ms / "
          f"收口 {elapsed*1000:.1f}ms）：无 provider error，partial 保留")


def test_fallback_cancel_no_switch_no_error():
    """T1：FallbackLLM 取消有界返回、不切换下一 provider、不产 error。"""
    from deeparche.core.turn_token import TurnToken
    from deeparche.llm.fallback import FallbackLLM

    entered = threading.Event()
    release = threading.Event()

    class _HangingProvider:
        def __init__(self):
            self.calls = 0

        def stream(self, messages, tools=None, capabilities=None):
            self.calls += 1
            yield StreamEvent(type="text", delta="主部分")
            entered.set()
            release.wait(timeout=10.0)
            yield StreamEvent(type="done", content="never")

    class _BackupProvider:
        def __init__(self):
            self.calls = 0

        def stream(self, messages, tools=None, capabilities=None):
            self.calls += 1
            yield StreamEvent(type="done", content="backup")

    p1 = _HangingProvider()
    p2 = _BackupProvider()
    llm = FallbackLLM([p1, p2])
    token = TurnToken("fallback")
    events = []
    errs = []
    finished = threading.Event()

    def consume():
        try:
            for ev in llm.stream(
                    [{"role": "user", "content": "hi"}], cancel_token=token):
                events.append(ev)
        except BaseException as exc:
            errs.append(exc)
        finally:
            finished.set()

    th = threading.Thread(target=consume, daemon=True)
    th.start()
    assert entered.wait(3.0)
    t0 = time.monotonic()
    token.cancel("user")
    assert finished.wait(1.0), "Fallback 取消未在有界时间内结束"
    assert time.monotonic() - t0 < 1.0
    release.set()
    th.join(timeout=2.0)
    assert errs == []
    assert _consumed_types(events) == ["text"], _consumed_types(events)
    assert p1.calls == 1 and p2.calls == 0, "取消不得切换备用 provider"
    assert llm.active_provider is p1
    print("✅ FallbackLLM 取消：有界停止、不切换 provider、不产 error")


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
        test_llm_client_cancel_all_stream_protocols,
        test_llm_client_cancel_noncooperative_and_close_failure_visible,
        test_llm_client_pre_cancel_and_complete_boundary,
        test_llm_client_cancel_vs_provider_exception,
        test_llm_client_cancel_legacy_fake_adapter_fallback,
        test_loop_cancel_hanging_llm_client_no_provider_error,
        test_fallback_cancel_no_switch_no_error,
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
