"""Transcript / 控制事件契约（Phase A 子集；R1–R18 后续扩展）。

Phase A 覆盖：
- CRITICAL_KINDS 事实（含 turn，不含 sys_internal/历史别名）；
- per-call critical 透传（TimelineWriter / ContextManager / D1 开关）；
- append_control `sys_` 前缀校验；
- sys_turn_meta no-op（不进 turns / build_messages 字节不变）；
- 未注册 sys_* 自然忽略；
- R13/R15/R17 的 plumbing 断言。

运行：python tests/test_transcript_contract.py
"""

import sys
from pathlib import Path
from unittest.mock import patch

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

from deeparche.core import context as context_mod  # noqa: E402
from deeparche.core.context import (  # noqa: E402
    KIND_TURN_META, ContextManager, TimelineWriter)
from deeparche.core.types import Part, Turn  # noqa: E402
from deeparche.orch.event_journal import CRITICAL_KINDS  # noqa: E402


class _CapturingJournal:
    """记录 (kind, critical) 的最小 journal 替身（只验透传）。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, bool | None]] = []

    def sync_existing(self, events) -> None:
        self.synced = list(events)

    def append(self, event, *, critical=None) -> None:
        self.calls.append((event.kind, critical))

    def flush(self) -> None:
        pass


def _ctx_with_capture() -> tuple[ContextManager, _CapturingJournal]:
    ctx = ContextManager("SYS")
    journal = _CapturingJournal()
    ctx.attach_event_journal(journal)
    return ctx, journal


def test_critical_kinds_contract():
    """R13/R15：turn 必须 critical；sys_internal 不得整类 critical。"""
    assert "turn" in CRITICAL_KINDS, CRITICAL_KINDS
    assert {"sys_command", "sys_turn_meta"} <= CRITICAL_KINDS, CRITICAL_KINDS
    assert "sys_internal" not in CRITICAL_KINDS, CRITICAL_KINDS
    assert not ({"user", "assistant", "tool_result"} & CRITICAL_KINDS), \
        "历史别名不得留在 CRITICAL_KINDS"
    print("✅ CRITICAL_KINDS：含 turn，不含 sys_internal/历史别名")


def test_per_call_critical_passthrough():
    """R17：TimelineWriter/ContextManager 的显式 critical 原样到 journal。"""
    writer = TimelineWriter()
    journal = _CapturingJournal()
    writer.attach_journal(journal)
    writer.append("sys_internal", {"kind": "cost"}, critical=False)
    writer.append("sys_turn_meta", {"target_event_id": "x"}, critical=True)
    writer.append("turn", {"turn": {"role": "user", "parts": []}})
    assert journal.calls == [
        ("sys_internal", False),
        ("sys_turn_meta", True),
        ("turn", None),
    ], journal.calls

    ctx, journal2 = _ctx_with_capture()
    ctx.add_user("u", critical=False)
    ctx.add_assistant(
        Turn(role="assistant", parts=[Part(type="text", text="a")]),
        critical=True)
    ctx.add_assistant(Turn(role="assistant", parts=[Part(
        type="tool_call", tool_call_id="tc1", tool_name="t",
        tool_arguments={})]))
    ctx.add_tool_result("tc1", "t", "r")          # D1 关闭 ⇒ None（kind 策略）
    assert journal2.calls == [
        ("turn", False),
        ("turn", True),
        ("turn", None),
        ("turn", None),
    ], journal2.calls
    print("✅ per-call critical：显式值透传，turn 默认走 kind 策略")


def test_turn_writers_return_event_id():
    """A+1：add_user/add_assistant 返回落盘事件，event_id 与投影末条对齐。"""
    ctx, journal = _ctx_with_capture()
    uev = ctx.add_user("u", critical=False)
    assert uev.kind == "turn"
    assert uev.event_id == ctx.turns[-1].event_id
    assert journal.calls[-1] == ("turn", False), journal.calls

    aev = ctx.add_assistant(
        Turn(role="assistant", parts=[Part(type="text", text="a")]),
        critical=True)
    assert aev.kind == "turn"
    assert aev.event_id == ctx.turns[-1].event_id
    assert journal.calls[-1] == ("turn", True), journal.calls

    # add_tool_result 返回语义不变（不要求返回值）——先建立当前批次
    ctx.add_assistant(Turn(role="assistant", parts=[Part(
        type="tool_call", tool_call_id="tc1", tool_name="t",
        tool_arguments={})]))
    assert ctx.add_tool_result("tc1", "t", "r") is None
    print("✅ A+1：add_user/add_assistant 返回事件且 event_id 对齐")


def test_d1_tool_switch_dormant():
    """R17：D1 初始关闭（全部 turn critical）；常量翻转只影响 tool role。"""
    assert context_mod._TURN_TOOL_CRITICAL is True

    ctx, journal = _ctx_with_capture()
    ctx.add_assistant(Turn(role="assistant", parts=[Part(
        type="tool_call", tool_call_id="tc1", tool_name="t",
        tool_arguments={})]))
    ctx.add_tool_result("tc1", "t", "r")
    assert journal.calls[-1] == ("turn", None), journal.calls

    with patch.object(context_mod, "_TURN_TOOL_CRITICAL", False):
        ctx2, journal2 = _ctx_with_capture()
        ctx2.add_user("u")
        ctx2.add_assistant(Turn(role="assistant", parts=[Part(
            type="tool_call", tool_call_id="tc1", tool_name="t",
            tool_arguments={})]))
        ctx2.add_tool_result("tc1", "t", "r")
        assert journal2.calls == [("turn", None), ("turn", None),
                                  ("turn", False)], journal2.calls
    print("✅ D1：默认关闭；开关翻转仅 tool role 非 critical")


def test_append_control_prefix_validation():
    ctx, journal = _ctx_with_capture()
    for bad in ("turn", "sys", "", None):
        try:
            ctx.append_control(bad, {})
        except ValueError:
            pass
        else:
            raise AssertionError(f"非法 kind 未拒绝：{bad!r}")
    ev = ctx.append_control("sys_future_test", {"x": 1}, critical=False)
    assert ev.kind == "sys_future_test"
    assert journal.calls == [("sys_future_test", False)], journal.calls
    print("✅ append_control：sys_ 前缀校验 + 透传")


def test_turn_meta_noop_and_unknown_sys_ignored():
    ctx = ContextManager("SYS")
    ctx.ensure_epoch("SYS", [])
    ctx.add_user("hi")
    turns_before = [t.to_dict() for t in ctx.turns]
    bytes_before = ctx.build_messages(mark_sent=False)

    ctx.append_control(KIND_TURN_META, {
        "target_event_id": "evt-x", "stopped": False,
        "duration_ms": 12, "ui_ts": "2026-10-23T00:00:00Z",
    }, critical=True)
    ctx.append_control("sys_future_unknown", {"x": 1})

    assert [t.to_dict() for t in ctx.turns] == turns_before, \
        "sys_turn_meta / 未知 sys_* 不得进入 turns"
    assert ctx.build_messages(mark_sent=False) == bytes_before, \
        "sys_turn_meta / 未知 sys_* 不得改变模型字节"
    print("✅ sys_turn_meta no-op；未知 sys_* 自然忽略")


def test_title_per_call_critical():
    """R15 plumbing：title 由调用方显式 critical=True（kind 不在集合内）。"""
    ctx, journal = _ctx_with_capture()
    ctx.append_control("sys_internal", {"kind": "title", "text": "T"},
                       critical=True)
    assert journal.calls == [("sys_internal", True)], journal.calls
    print("✅ R15：title per-call critical=True 透传")


def _build_ctx_with_controls():
    from deeparche.orch.transcript import DisplayProjector
    ctx = ContextManager("SYS")
    ctx.ensure_epoch("SYS", [])
    ctx.add_user("u1")
    ctx.add_assistant(Turn(role="assistant", parts=[
        Part(type="text", text="a1")]))
    ctx.append_control("sys_command", {"direction": "input",
                                       "command": "/demo", "arg": "x",
                                       "call_id": "c1", "text": "/demo x"},
                       critical=True)
    ctx.append_control("sys_internal", {"kind": "title", "text": "标题",
                                        "title": "标题"}, critical=True)
    ctx.inject("notice-body", kind="background")
    return ctx, DisplayProjector.project(ctx.events)


def test_transcript_envelope_roles_and_visible():
    """R1：记录保留 event_id/ts/kind/role/payload/visible。"""
    ctx, records = _build_ctx_with_controls()
    assert records, "transcript 不得为空"
    for rec in records:
        assert rec.event_id and rec.ts and rec.kind
        assert rec.role in {"user", "assistant", "tool", "control"}
        assert isinstance(rec.payload, dict) and isinstance(rec.visible, bool)
    roles = {r.role for r in records}
    kinds = {r.kind for r in records}
    assert {"user", "assistant", "control"} <= roles, roles
    assert {"sys_command", "sys_internal", "notice"} <= kinds, kinds
    print("✅ R1：transcript 封套/role/kind/visible 完整")


def test_model_bytes_unchanged_by_control():
    """R2：command/internal/meta 不进模型字节；notice 可见。"""
    ctx, _ = _build_ctx_with_controls()
    before = ctx.build_messages(mark_sent=False)
    ctx.append_control("sys_command", {"direction": "output", "text": "ok",
                                       "call_id": "c2"}, critical=True)
    ctx.append_control("sys_internal", {"kind": "cost", "text": "¥0"},
                       critical=False)
    ctx.append_control("sys_turn_meta", {"target_event_id": "nope"},
                       critical=True)
    assert ctx.build_messages(mark_sent=False) == before, \
        "控制事件改动了模型字节（缓存红线）"
    ctx.inject("visible-notice", kind="background")
    after = ctx.build_messages(mark_sent=False)
    assert after[-1].get("content") == "visible-notice", after[-1]
    print("✅ R2：控制事件零模型字节；notice 按 user 通道可见")


def test_revert_hides_turns_keeps_controls():
    """R6/R9：revert 隐藏 turn，控制记录仍可见。"""
    from deeparche.orch.transcript import DisplayProjector
    ctx = ContextManager("SYS")
    ctx.ensure_epoch("SYS", [])
    ctx.add_user("u1")
    ctx.add_assistant(Turn(role="assistant", parts=[
        Part(type="text", text="a1")]))
    ctx.append_control("sys_command", {"direction": "input", "text": "/x",
                                       "call_id": "c1"}, critical=True)
    ctx.apply_revert(ctx.turns[0].event_id)
    records = DisplayProjector.project(ctx.events)
    hidden = [r for r in records if not r.visible]
    assert hidden and hidden[-1].role == "assistant", hidden
    assert any(r.visible and r.role == "control" for r in records), records
    print("✅ R6/R9：revert 隐藏 turn + 控制记录保留")


def test_load_transcript_and_epoch_authority():
    """R4/R8：load_window 不返回 messages；system 以 epoch 为准；计数精确。"""
    import json as _json
    import tempfile
    from pathlib import Path
    from deeparche.orch.event_journal import EventJournal
    from deeparche.orch.session import FileSessionStore

    root = Path(tempfile.mkdtemp(prefix="tr_load_")) / "sessions"
    st = FileSessionStore(sessions_dir=root)
    ctx = ContextManager("SYS-EPOCH")
    j = EventJournal(root, "s1")
    ctx.attach_event_journal(j)
    ctx.ensure_epoch("SYS-EPOCH", [])
    ctx.add_user("hi")
    ctx.append_control("sys_command", {"direction": "input", "text": "/x",
                                       "call_id": "c1"}, critical=True)
    ctx.flush_event_journal()
    j.close()
    st.save_index("s1", system_prompt="WRONG-INDEX", message_count=0, count_is_estimate=False)
    loaded = st.load_window("s1")
    assert "messages" not in loaded, "load_window 不得返回 UI messages"
    assert loaded["system_prompt"] == "SYS-EPOCH", loaded["system_prompt"]
    # A1：消息数 = 对话 turn（1 条 user）；sys_command 只是控制记录。
    assert loaded["meta"].message_count == 1, loaded["meta"]
    from deeparche.orch.transcript import conversation_count, visible_count
    assert visible_count(loaded["transcript"]) == 2, loaded["transcript"]
    assert conversation_count(loaded["transcript"]) == 1, loaded["transcript"]
    kinds = {r.kind for r in loaded["transcript"]}
    assert {"turn", "sys_command"} <= kinds, kinds
    print("✅ R4/R8：load_window 纯读 transcript；epoch 权威；"
          "计数 = 对话 turn（控制记录不计）")


def test_session_count_tristate():
    """R18 + Phase A/A1：列表计数精确/估算/不可得三态（禁止静默 0）。

    Phase A 起 `list_sessions` 只读 `session.json` 元数据；A1（2026-11-30）
    起索引计数是**对话 turn** 数：索引存在且 flag 合法 ⇒ 精确（含 0）；
    索引缺失/损坏 ⇒ 不可得（-1）——不扫描事件做估算。
    """
    from types import SimpleNamespace
    from deeparche.product.orch.actions.helpers import fmt_message_count
    assert fmt_message_count(SimpleNamespace(message_count=3)) == "3"
    assert fmt_message_count(SimpleNamespace(
        message_count=3, count_is_estimate=True)) == "~3"
    assert fmt_message_count(SimpleNamespace(message_count=-1)) == "—"

    import tempfile
    from pathlib import Path
    from deeparche.orch.event_journal import EventJournal
    from deeparche.orch.session import FileSessionStore
    root = Path(tempfile.mkdtemp(prefix="tr_cnt_")) / "sessions"
    st = FileSessionStore(sessions_dir=root)
    ctx = ContextManager("SYS")
    j = EventJournal(root, "s1")
    ctx.attach_event_journal(j)
    ctx.ensure_epoch("SYS", [])
    ctx.add_user("hi")
    ctx.flush_event_journal()
    j.close()
    st.save_index("s1", message_count=1, count_is_estimate=False)
    meta = [m for m in st.list_sessions() if m.session_id == "s1"][0]
    assert not meta.count_is_estimate and meta.message_count == 1, meta
    assert fmt_message_count(meta) == "1", meta
    # A1：索引存在且 flag 合法 ⇒ 0 是精确的对话 turn 数（不是“不可得”）。
    st.save_index("s1", message_count=0, count_is_estimate=False)
    meta = [m for m in st.list_sessions() if m.session_id == "s1"][0]
    assert not meta.count_is_estimate and meta.message_count == 0, meta
    assert fmt_message_count(meta) == "0", meta
    # 索引缺失 ⇒ 计数不可得（-1 / “—”）；仅此时才禁止静默 0。
    (st.sessions_dir / "s1" / "session.json").unlink()
    meta = [m for m in st.list_sessions() if m.session_id == "s1"][0]
    assert meta.count_is_estimate and meta.message_count == -1, meta
    assert fmt_message_count(meta) == "—", meta
    print("✅ R18/Phase A/A1：精确（含 0）/估算/不可得三态"
          "（列表只读索引元数据）")


def test_usage_embedded_in_assistant_event():
    """D：usage/step_usages 与 assistant 事件同生共死；模型字节不变。"""
    from deeparche.core.types import Usage
    from deeparche.orch.transcript import DisplayProjector
    from deeparche.product.orch.transcript_view import to_messages
    ctx = ContextManager("SYS")
    ctx.ensure_epoch("SYS", [])
    ctx.add_user("u")
    u1 = Usage(input_tokens=3, output_tokens=2)
    u2 = Usage(input_tokens=4, output_tokens=1)
    aev = ctx.add_assistant(
        Turn(role="assistant", parts=[Part(type="text", text="a")]),
        usage=u1, step_usages=[u1, u2])
    ev = [e for e in ctx.events if e.event_id == aev.event_id][0]
    assert ev.payload["usage"]["input_tokens"] == 3, ev.payload
    assert len(ev.payload["step_usages"]) == 2, ev.payload
    assert ctx.usage_records()[aev.event_id]["total"].input_tokens == 3
    assert "usage" not in ctx.build_messages(mark_sent=False)[-1]
    # 重建上下文：事件内聚 usage 是权威（无需 checkpoint ledger）
    rebuilt = ContextManager.from_events("SYS", [e.to_dict() for e in ctx.events])
    assert rebuilt.usage_records()[aev.event_id]["total"].input_tokens == 3
    msgs = to_messages(DisplayProjector.project(ctx.events))
    assert msgs[-1]["event_id"] == aev.event_id
    print("✅ D：assistant 事件内聚 usage/step_usages + 事件重建 ledger")


def test_context_window_snapshot_and_from_events():
    """assistant 窗口快照可持久化；frozen tuple step_usages 重建 last。"""
    from deeparche.core.types import Usage

    ctx = ContextManager("SYS")
    ctx.ensure_epoch("SYS", [])
    ctx.add_user("u")
    u1 = Usage(input_tokens=1000, output_tokens=10)
    a1 = ctx.add_assistant(
        Turn(role="assistant", parts=[Part(type="text", text="a1")]),
        usage=u1, step_usages=[u1], context_window=1048576)
    u2 = Usage(input_tokens=500, output_tokens=5)
    a2 = ctx.add_assistant(
        Turn(role="assistant", parts=[Part(type="text", text="a2")]),
        usage=u2, step_usages=[u2], context_window=32768)
    a3 = ctx.add_assistant(
        Turn(role="assistant", parts=[Part(type="text", text="a3")]),
        usage=Usage(input_tokens=600, output_tokens=6),
        step_usages=[Usage(input_tokens=600, output_tokens=6)],
        context_window=None)
    for aid, win in ((a1.event_id, 1048576), (a2.event_id, 32768),
                     (a3.event_id, None)):
        payload = next(e for e in ctx.events if e.event_id == aid).payload
        assert payload["context_window"] == win, (aid, payload)
        assert ctx.usage_records()[aid]["context_window"] == win

    # 关键回归：事件 payload 的 step_usages 经 _freeze 变成 tuple；
    # from_events 必须恢复 last，否则 _cost_rows 无上下文。
    events = [e.to_dict() for e in ctx.events]
    rebuilt = ContextManager.from_events("SYS", events)
    rec = rebuilt.usage_records()[a1.event_id]
    assert rec["last"] is not None, rec
    assert rec["last"].input_tokens == 1000, rec
    assert rec["context_window"] == 1048576, rec
    assert rebuilt.usage_records()[a2.event_id]["last"].input_tokens == 500

    exported = ctx.export_usage()
    imported = ContextManager("SYS")
    imported.import_usage(exported)
    assert imported.usage_records()[a1.event_id]["context_window"] == 1048576
    assert imported.usage_records()[a1.event_id]["last"].input_tokens == 1000
    assert "context_window" not in ctx.build_messages(mark_sent=False)[-1]
    print("✅ 窗口快照 / frozen tuple from_events / export-import 往返")



def test_cost_rebuild_from_events():
    """D：load_window 从 assistant 事件重建 cost_data（pricing 仍取索引快照）。"""
    import tempfile
    from pathlib import Path
    from deeparche.core.types import Usage
    from deeparche.llm.pricing import CostTracker, ModelPricing
    from deeparche.orch.event_journal import EventJournal
    from deeparche.orch.session import FileSessionStore

    root = Path(tempfile.mkdtemp(prefix="cost_evt_")) / "sessions"
    st = FileSessionStore(sessions_dir=root)
    ctx = ContextManager("SYS")
    j = EventJournal(root, "s1")
    ctx.attach_event_journal(j)
    ctx.ensure_epoch("SYS", [])
    ctx.add_user("u")
    usage = Usage(input_tokens=3, output_tokens=2)
    ctx.add_assistant(Turn(role="assistant", parts=[Part(type="text", text="a")]),
                      usage=usage, step_usages=[usage])
    ctx.flush_event_journal()
    j.close()
    pricing = ModelPricing(input_price=1.0, output_price=1.0)
    tr = CostTracker(pricing=pricing)
    tr.add(usage, steps=[usage])
    st.save_index("s1", cost_data=tr.to_dict(), message_count=1, count_is_estimate=False)
    loaded = st.load_window("s1")
    assert loaded["cost_data"]["total"]["input_tokens"] == 3, loaded["cost_data"]
    assert loaded["cost_data"]["total"]["output_tokens"] == 2
    assert len(loaded["cost_data"]["per_turn"]) == 1, loaded["cost_data"]
    print("✅ D：load_window 从事件重建 cost_data（4/4 口径）")


def test_usage_ledger_event_id_matches_transcript():
    """R5：成本行键 = assistant 事件 ID（resume 后仍命中）。"""
    from deeparche.core.types import Usage
    from deeparche.orch.transcript import DisplayProjector
    from deeparche.product.orch.transcript_view import to_messages
    ctx = ContextManager("SYS")
    ctx.ensure_epoch("SYS", [])
    ctx.add_user("u")
    aev = ctx.add_assistant(Turn(role="assistant", parts=[
        Part(type="text", text="a")]))
    ctx.set_last_usage(Usage(input_tokens=3, output_tokens=2),
                       Usage(input_tokens=3, output_tokens=2))
    records = DisplayProjector.project(ctx.events)
    assistant = [m for m in to_messages(records) if m["role"] == "assistant"]
    assert assistant and assistant[0]["event_id"] == aev.event_id
    assert aev.event_id in ctx.usage_records(), ctx.usage_records()
    print("✅ R5：transcript event_id 与 UsageLedger 键一致")


class _BarrierJournal:
    """Journal 替身：记录 critical、可注入 append/flush 失败。"""

    def __init__(self, *, fail_kinds=(), fail_flush=False) -> None:
        self.calls: list[tuple[str, bool | None]] = []
        self.flushes = 0
        self.fail_kinds = set(fail_kinds)
        self.fail_flush = fail_flush

    def sync_existing(self, events) -> None:
        self.synced = list(events)

    def append(self, event, *, critical=None) -> None:
        if event.kind in self.fail_kinds:
            raise RuntimeError(f"append failed: {event.kind}")
        self.calls.append((event.kind, critical))

    def flush(self) -> None:
        self.flushes += 1
        if self.fail_flush:
            raise RuntimeError("flush failed")


class _ReqLLM:
    """记录 stream 是否被调用 + 调用时已存在的事件 kind。"""

    def __init__(self, *, model="m", values=("ok",)) -> None:
        from types import SimpleNamespace
        self.called = False
        self.seen_kinds: list[str] = []
        self.context = None
        self.adapter = SimpleNamespace(
            model=model, protocol="compatible", thinking=None,
            sampling=None, max_output_tokens=None)
        self._values = list(values)

    def stream(self, messages, tools=None, capabilities=None):
        from deeparche.core.types import StreamEvent, Usage
        self.called = True
        self.seen_kinds = [e.kind for e in self.context.events]
        for val in self._values:
            yield StreamEvent(type="text", delta=val)
        yield StreamEvent(type="done", content="".join(self._values),
                          usage=Usage(input_tokens=1, output_tokens=1))


def _run_loop(ctx, llm, *, tools=None):
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry
    llm.context = ctx
    loop = AgentLoop(llm, ctx, tools or ToolRegistry())
    list(loop.run_stream("hi"))
    return loop


def test_sys_request_before_send_and_digest():
    """A：发送前有 sys_request；digest 覆盖 tools/config；不写完整消息。"""
    ctx = ContextManager("SYS")
    llm = _ReqLLM()
    _run_loop(ctx, llm)
    req = [e for e in ctx.events if e.kind == "sys_request"]
    assert req, [e.kind for e in ctx.events]
    p = req[-1].payload
    assert "sys_request" in llm.seen_kinds, llm.seen_kinds
    for key in ("call_id", "request_digest", "serializer_epoch",
                "prompt_hash", "config_hash", "tools_digest", "step_index"):
        assert p.get(key) not in (None, ""), (key, p)
    assert "messages" not in p and "headers" not in p, p
    assert p["message_count"] >= 1 and p["tool_count"] == 0

    ctx2 = ContextManager("SYS")
    llm2 = _ReqLLM(model="other")
    loop2 = _run_loop(ctx2, llm2)
    p2 = [e for e in ctx2.events if e.kind == "sys_request"][-1].payload
    assert p2["config_hash"] != p["config_hash"], (p, p2)
    # tools schema 变化 ⇒ tools_digest/request_digest 变化
    schema = [{"type": "function", "function": {"name": "x", "parameters": {}}}]
    loop2._request_intent([{"role": "user", "content": "u"}], schema, 1)
    p3 = [e for e in ctx2.events if e.kind == "sys_request"][-1].payload
    assert p3["tools_digest"] != p2["tools_digest"], (p2, p3)
    assert p3["request_digest"] != p2["request_digest"], (p2, p3)
    print("✅ sys_request：发送前落事件 + digest 覆盖 tools/config")


def test_sys_request_failure_blocks_send():
    """A：写失败/flush 失败 ⇒ 不调用 LLM（fail-visible）。"""
    for journal in (_BarrierJournal(fail_kinds={"sys_request"}),
                    _BarrierJournal(fail_flush=True)):
        ctx = ContextManager("SYS")
        ctx.attach_event_journal(journal)
        llm = _ReqLLM()
        _run_loop(ctx, llm)
        assert llm.called is False, journal.calls
    print("✅ sys_request/barrier 失败不发送 LLM")


def test_action_barriers_small_table():
    """B：compaction 进 barrier；UI-only 不误升。"""
    ctx = ContextManager("SYS")
    journal = _BarrierJournal()
    ctx.attach_event_journal(journal)
    ctx.append_control("sys_turn_meta", {"target_event_id": "x"},
                       critical=True)
    ctx.ensure_action_barriers("llm_call")
    assert journal.flushes == 0, "UI-only 事件不应触发 llm barrier"

    ctx.apply_compaction({"summary": "s", "source": "model",
                          "tail_start_id": None,
                          "pinned_ids": [], "prefix_ids": [], "index": 0})
    assert journal.calls[-1:] == [("sys_compaction", True)], journal.calls
    ctx.ensure_action_barriers("llm_call")
    assert journal.flushes == 1, journal.flushes
    print("✅ ACTION_BARRIERS：compaction durable；UI-only 不升")


def test_sys_request_not_in_model_bytes():
    """A：sys_request 不进入模型消息。"""
    ctx = ContextManager("SYS")
    ctx.ensure_epoch("SYS", [])
    ctx.add_user("u")
    before = ctx.build_messages(mark_sent=False)
    ctx.append_control("sys_request", {
        "call_id": "req-x", "request_digest": "d", "serializer_epoch": "s",
        "prompt_hash": "p", "config_hash": "c", "tools_digest": "t",
        "model": "m", "step_index": 0}, critical=True)
    assert ctx.build_messages(mark_sent=False) == before
    print("✅ sys_request：模型字节零变化")


def test_reset_transcript_r7():
    """R7：reset 隐藏 turns，控制记录保留。"""
    from deeparche.orch.transcript import DisplayProjector
    from deeparche.product.orch.transcript_view import to_messages
    ctx = ContextManager("SYS")
    ctx.ensure_epoch("SYS", [])
    ctx.add_user("u")
    ctx.add_assistant(Turn(role="assistant", parts=[
        Part(type="text", text="a")]))
    ctx.append_control("sys_command", {"direction": "input", "text": "/x"},
                       critical=True)
    ctx.reset_with_turns([])
    records = DisplayProjector.project(ctx.events)
    assert not any(r.visible and r.kind == "turn" for r in records), records
    assert any(r.visible and r.role == "control" for r in records), records
    assert not any(m.get("role") in ("user", "assistant")
                   for m in to_messages(records)), to_messages(records)
    print("✅ R7：reset 隐藏 turns + control 保留")


def test_session_scope_ownership_m11():
    """M1.1：scope 父子生命周期；子关闭不波及父；父关闭级联。"""
    from deeparche.orch.scope import ScopeClosedError, SessionScope
    closed = []
    parent = SessionScope(session_id="p")
    child = parent.child(session_id="c")
    parent.own("model_calls", object())
    child.own("model_calls", object(),
              closer=lambda v: closed.append("child"))
    child.close()
    assert child.closed and not parent.closed
    assert parent.require("model_calls") is not None
    try:
        child.own("x", object())
    except ScopeClosedError:
        pass
    else:
        raise AssertionError("关闭后仍可 own")
    parent.close()
    assert parent.closed and closed == ["child"]
    print("✅ M1.1：scope 父子生命周期/唯一 owner")


def test_transcript_incremental_approval_parity():
    """P7.6：增量 refresh 必须保留 sys_approval，与全量构建一致。"""
    from deeparche.orch.transcript import DisplayProjector
    from deeparche.orch.transcript import (
        TranscriptCache, visible_count)
    from deeparche.product.orch.transcript_view import to_messages

    ctx = ContextManager("SYS")
    ctx.ensure_epoch("SYS", [])
    cache = TranscriptCache()
    cache.refresh(ctx)

    ctx.add_user("hi")
    ctx.add_assistant(Turn(role="assistant", parts=[
        Part(type="text", text="ok")]))
    cache.refresh(ctx)
    before = ctx.build_messages(mark_sent=False)

    requested = ctx.append_control("sys_approval", {
        "request_id": "apr-p76", "tool_name": "shell_execute",
        "status": "requested", "args_hash": "a" * 64,
        "requester": "main", "reason": "test",
    }, critical=True)
    approved = ctx.append_control("sys_approval", {
        "request_id": "apr-p76", "tool_name": "shell_execute",
        "status": "approved", "decision": "approve", "decider": "user",
        "args_hash": "a" * 64,
    }, critical=True)
    inc = cache.refresh(ctx)
    full = DisplayProjector.project(ctx.events)

    def sig(recs):
        return [(r.event_id, r.kind, r.role, r.visible) for r in recs]

    assert sig(inc) == sig(full), (sig(inc), sig(full))
    approvals = [r for r in inc if r.kind == "sys_approval"]
    assert [r.payload["status"] for r in approvals] == [
        "requested", "approved"], approvals
    msgs = to_messages(inc)
    approval_msgs = [m for m in msgs if m.get("kind") == "approval"]
    assert len(approval_msgs) == 1, msgs
    assert approval_msgs[0]["event_id"] == approved.event_id, approval_msgs
    assert requested.event_id not in {
        m.get("event_id") for m in msgs}, "requested 不得进入 UI messages"
    assert ctx.build_messages(mark_sent=False) == before, \
        "审批控制事件改变了模型字节"
    assert visible_count(inc) == visible_count(full), \
        (visible_count(inc), visible_count(full))

    # 重复 refresh 幂等：不重复追加 approval 记录。
    again = cache.refresh(ctx)
    assert sig(again) == sig(inc), "重复 refresh 追加了记录"

    # denied 也必须与全量一致并进入 UI approval。
    denied = ctx.append_control("sys_approval", {
        "request_id": "apr-p76", "tool_name": "shell_execute",
        "status": "denied", "decision": "deny", "decider": "user",
        "args_hash": "a" * 64,
    }, critical=True)
    inc2 = cache.refresh(ctx)
    full2 = DisplayProjector.project(ctx.events)
    assert sig(inc2) == sig(full2), (sig(inc2), sig(full2))
    assert [r.payload["status"] for r in inc2
            if r.kind == "sys_approval"] == [
        "requested", "approved", "denied"]
    msgs2 = to_messages(inc2)
    approval_msgs2 = [m for m in msgs2 if m.get("kind") == "approval"]
    assert len(approval_msgs2) == 2, msgs2
    assert denied.event_id in {m.get("event_id") for m in msgs2}, msgs2

    # command/internal 回归：仍由同一控制分派保留。
    ctx.append_control("sys_command", {
        "direction": "input", "command": "/demo", "arg": "x",
        "call_id": "c-p76", "text": "/demo x",
    }, critical=True)
    ctx.append_control("sys_internal", {
        "kind": "title", "text": "标题", "title": "标题",
    }, critical=True)
    inc3 = cache.refresh(ctx)
    full3 = DisplayProjector.project(ctx.events)
    assert sig(inc3) == sig(full3), (sig(inc3), sig(full3))
    kinds3 = {r.kind for r in inc3}
    assert {"sys_command", "sys_internal", "sys_approval"} <= kinds3, kinds3
    print("✅ P7.6：增量/全量 approval 一致；requested 隐藏；幂等；"
          "command/internal 不回归")


def test_compaction_transcript_typed_source():
    """CMP-2A：transcript 的 compaction source 取事件真值（不硬编码 auto）。"""
    from deeparche.orch.transcript import DisplayProjector

    ctx = ContextManager("SYS")
    ctx.add_user("old")
    ctx.add_assistant(Turn(role="assistant",
                           parts=[Part(type="text", text="old-a")]))
    ctx.add_user("recent")
    recent_id = ctx.turns[-1].event_id
    ctx.apply_compaction({"summary": "纯摘要", "source": "model",
                          "tail_start_id": recent_id, "pinned_ids": [],
                          "prefix_ids": [], "index": 1})
    records = DisplayProjector.project(ctx.events)
    comp = [r for r in records if r.kind == "compaction"]
    assert len(comp) == 1, records
    field = comp[0].payload.get("compaction") or {}
    assert field.get("source") == "model", field
    assert field.get("summary") == "纯摘要", field
    assert "<compaction-summary" not in (field.get("summary") or ""), field

    # 历史事件缺 source ⇒ unknown（不伪造 auto/mechanical）
    ctx2 = ContextManager("SYS")
    ctx2.add_user("u")
    ctx2.append_control("sys_compaction", {
        "summary": "历史摘要", "index": 1, "tail_start_id": None,
        "pinned_ids": [], "prefix_ids": []}, critical=True)
    rec2 = [r for r in DisplayProjector.project(ctx2.events)
            if r.kind == "compaction"]
    assert rec2 and (rec2[0].payload.get("compaction") or {}).get(
        "source") == "unknown", rec2
    print("✅ CMP-2A transcript source 真值（model / 缺失 → unknown）")


def test_title_generation_event_r10():
    """R10：真实 title 生成点落 sys_internal(kind=title)，模型不可见。"""
    from types import SimpleNamespace
    from deeparche.orch.transcript import DisplayProjector
    from deeparche.product.orch.auto_title import _generate_title_bg
    from deeparche.product.orch.internal_events import drain

    class _MC:
        def is_enabled(self, spec):
            return True
        def invoke(self, spec, **kwargs):
            return "主题标题"

    class _Mgr:
        def load_window(self, sid):
            return {"meta": SimpleNamespace(name="")}
        def set_name(self, sid, name):
            return True

    drain()
    ctx = ContextManager("SYS")
    ctx.ensure_epoch("SYS", [])
    token = ctx.acquire_background_token("model_calls.title")
    _generate_title_bg(_MC(), _Mgr(), "s1", "u", "a", ctx,
                       background_token=token)
    records = DisplayProjector.project(ctx.events)
    title = [r for r in records if r.kind == "sys_internal"
             and r.payload.get("kind") == "title"]
    assert title and title[0].payload.get("title") == "主题标题", records
    assert title[0].payload.get("background_sidecall") is True, records
    assert title[0].payload.get("background_owner") == "model_calls.title", records
    assert title[0].visible and title[0].role == "control"
    assert ctx.build_messages(mark_sent=False)[0]["role"] == "system"
    drain()
    print("✅ R10：title 生成点落事件（background 标记）+ 模型不可见")


# ----------------------------------------------------------------------
# T3（2026-10-31）：DisplayProjector——展示独立于模型投影
# ----------------------------------------------------------------------


def _display_ctx_with_compaction():
    """u1/a1/u2 压缩（tail=u2）+ u3 ：模型折叠、展示不折叠。"""
    from deeparche.orch.transcript import DisplayProjector

    ctx = ContextManager("SYS")
    ctx.ensure_epoch("SYS", [])
    ctx.add_user("u1")
    ctx.add_assistant(Turn(role="assistant", parts=[
        Part(type="text", text="a1")]))
    ctx.add_user("u2")
    ctx.add_assistant(Turn(role="assistant", parts=[
        Part(type="text", text="a2")]))
    tail = ctx.turns[-1].event_id
    ctx.apply_compaction({"summary": "摘要", "source": "model",
                          "tail_start_id": tail, "pinned_ids": [],
                          "prefix_ids": [], "index": 1})
    ctx.add_user("u3")
    return ctx, DisplayProjector.project(ctx.events)


def test_display_keeps_pre_compaction_history():
    """T3：压缩前消息仍展示；模型侧仍折叠（两条视图各自正确）。"""
    from deeparche.orch.transcript import turn_dicts

    ctx, records = _display_ctx_with_compaction()
    texts = [m.get("content") for m in turn_dicts(records)]
    assert texts[:4] == ["u1", "a1", "u2", "a2"], texts
    assert "u3" in texts, texts
    # 模型侧：摘要替换折叠区间（u1/a1 不在 turns 里）
    model_texts = [t.text for t in ctx.turns]
    assert "摘要" in model_texts and "u3" in model_texts, model_texts
    assert "u1" not in model_texts, model_texts
    print("✅ T3：展示保留压缩前历史；模型侧仍折叠（两条视图分离）")


def test_display_compaction_card_position_and_content():
    """T3：压缩卡片落在事件 seq 位置（a2 之后、u3 之前），字段来自 typed 事件。"""
    from deeparche.orch.transcript import turn_from_payload
    from deeparche.product.orch.transcript_view import to_messages

    ctx, records = _display_ctx_with_compaction()
    cards = [r for r in records if r.kind == "compaction"]
    assert len(cards) == 1, records
    field = cards[0].payload.get("compaction") or {}
    assert field.get("index") == 1 and field.get("source") == "model", field
    assert field.get("summary") == "摘要", field
    card_at = records.index(cards[0])
    before = [turn_from_payload(r.payload) for r in records[:card_at]]
    after = [turn_from_payload(r.payload) for r in records[card_at + 1:]]
    assert [t.text for t in before if t] == ["u1", "a1", "u2", "a2"], before
    assert [t.text for t in after if t] == ["u3"], after
    # 渲染：卡片走 kind=compaction（banner 由 compaction 字段渲染卡片）
    msgs = to_messages(records)
    card_msgs = [m for m in msgs if m.get("kind") == "compaction"]
    assert len(card_msgs) == 1 and card_msgs[0]["compaction"]["index"] == 1, msgs
    print("✅ T3：压缩卡片位置=事件 seq；卡片字段/渲染单源")


def test_display_revert_hides_tail_keeps_controls_and_new_branch():
    """T3：revert 后段隐藏（不删除）；控制记录保留；新分支继续可见。"""
    from deeparche.orch.transcript import DisplayProjector
    from deeparche.orch.transcript import turn_from_payload

    ctx = ContextManager("SYS")
    ctx.ensure_epoch("SYS", [])
    ctx.add_user("u1")
    ctx.add_assistant(Turn(role="assistant", parts=[
        Part(type="text", text="a1")]))
    ctx.add_user("u2")
    ctx.append_control("sys_command", {"direction": "input", "text": "/x",
                                       "call_id": "c1"}, critical=True)
    ctx.apply_revert(ctx.turns[0].event_id)         # 只保留 u1

    records = DisplayProjector.project(ctx.events)
    shown = [r for r in records if r.visible and r.role != "control"]
    hidden = [r for r in records if not r.visible]
    assert [turn_from_payload(r.payload).text for r in shown] == ["u1"], shown
    assert {turn_from_payload(r.payload).text for r in hidden} == {"a1", "u2"}, hidden
    assert any(r.visible and r.role == "control" for r in records), records

    ctx.add_user("u3")                            # 新分支
    records2 = DisplayProjector.project(ctx.events)
    shown2 = [r for r in records2 if r.visible and r.role != "control"]
    assert [turn_from_payload(r.payload).text for r in shown2] == ["u1", "u3"], shown2
    print("✅ T3：revert 隐藏后段（保留控制）+ 新分支可见")


def test_display_view_head_and_model_bytes_unchanged():
    """T3：view_head 可截展示；投影/缓存刷新不改模型字节。"""
    from deeparche.orch.transcript import DisplayProjector
    from deeparche.orch.transcript import TranscriptCache, turn_from_payload

    ctx, records = _display_ctx_with_compaction()
    before = ctx.build_messages(mark_sent=False)
    head = records[1].event_id                    # 截到 a1
    shown = [r for r in DisplayProjector.project(ctx.events, view_head=head)
             if r.visible]
    assert [turn_from_payload(r.payload).text for r in shown] == ["u1", "a1"], shown
    try:
        DisplayProjector.project(ctx.events, view_head="no-such-event")
    except ValueError as exc:
        assert "view_head" in str(exc), exc
    else:
        raise AssertionError("未知 view_head 必须 fail-visible")

    cache = TranscriptCache()
    cached = cache.refresh(ctx)
    assert [(r.event_id, r.visible) for r in cached] == \
        [(r.event_id, r.visible) for r in DisplayProjector.project(ctx.events)]
    assert ctx.build_messages(mark_sent=False) == before, "投影改了模型字节"
    print("✅ T3：view_head 截断 + 投影/缓存不改模型字节")


def test_display_cache_parity_after_revert_and_reset():
    """T3：TranscriptCache 增量与全量在 revert/reset 后逐条一致。"""
    from deeparche.orch.transcript import DisplayProjector
    from deeparche.orch.transcript import TranscriptCache

    ctx = ContextManager("SYS")
    ctx.ensure_epoch("SYS", [])
    cache = TranscriptCache()
    cache.refresh(ctx)
    ctx.add_user("u1")
    ctx.add_assistant(Turn(role="assistant", parts=[
        Part(type="text", text="a1")]))
    cache.refresh(ctx)
    ctx.apply_revert(ctx.turns[0].event_id)         # 结构事件（增量可处理）
    inc = cache.refresh(ctx)
    full = DisplayProjector.project(ctx.events)
    sig = lambda rs: [(r.event_id, r.kind, r.visible) for r in rs]  # noqa: E731
    assert sig(inc) == sig(full), (sig(inc), sig(full))
    ctx.reset_with_turns([])
    inc2 = cache.refresh(ctx)
    full2 = DisplayProjector.project(ctx.events)
    assert sig(inc2) == sig(full2), (sig(inc2), sig(full2))
    print("✅ T3：增量缓存与全量投影在 revert/reset 后一致")


def test_timeline_index_matches_display_visibility():
    """Phase 4a：TimelineIndex 的可见记录/目标与 DisplayProjector 同源。"""
    from deeparche.orch.transcript import DisplayProjector
    from deeparche.product.orch.revert import TimelineIndex

    ctx = ContextManager("SYS")
    ctx.ensure_epoch("SYS", [])
    ctx.add_user("u0")
    ctx.add_assistant(Turn(role="assistant", parts=[Part(type="text", text="a0")]))
    ctx.append_control("sys_command", {"direction": "input", "text": "/x",
                                       "call_id": "c1"}, critical=True)
    ctx.add_user("u1")
    ctx.add_assistant(Turn(role="assistant", parts=[Part(type="text", text="a1")]))
    ctx.inject("notice", kind="mcp")
    ctx.apply_revert(str(ctx.turns[0].event_id))
    ctx.add_user("new")
    ctx.add_assistant(Turn(role="assistant", parts=[Part(type="text", text="an")]))
    ctx.append_control("sys_command", {"direction": "output", "text": "ok",
                                       "call_id": "c2"}, critical=True)
    events = list(ctx.events)
    records = [r for r in DisplayProjector.project(events) if r.visible]
    index = TimelineIndex.from_events(events)
    assert [(n.event_id, n.kind, n.role, n.seq) for n in index.records()] == [
        (r.event_id, r.kind, r.role, int(seq))
        for r, seq in ((r, _event_seq(events, r.event_id)) for r in records)]
    # 回退目标 = 用户轮前一条可见记录（revert 已隐藏 u1；控制记录恒可见）。
    got = index.turn_targets(1)[0]
    users = [r for r in records if r.kind == "turn" and r.role == "user"]
    idx = next(i for i, r in enumerate(records) if r is users[-1])
    prev = records[idx - 1]
    assert got["target_event_id"] == prev.event_id
    assert got["branch_head_event_id"] == records[-1].event_id
    print("✅ TimelineIndex：可见记录/目标与展示投影同源")


def _event_seq(events, event_id: str) -> int:
    return next(int(e.seq) for e in events if e.event_id == event_id)


def test_display_messages_incremental_no_duplicate():
    """展示缓存增量：重复 refresh 不重复 append；新增事件只追加一次。"""
    from deeparche.core.context import ContextManager
    from deeparche.product.orch.transcript_view import refresh_messages_log
    ctx = ContextManager("SYS")
    ctx.ensure_epoch("SYS", [])
    log: list[dict] = []
    refresh_messages_log(ctx, log)
    n0 = len(log)
    refresh_messages_log(ctx, log)
    assert len(log) == n0, (n0, len(log))
    ctx.add_user("incremental")
    refresh_messages_log(ctx, log)
    assert len(log) == n0 + 1, (n0, len(log))
    ctx.add_assistant(Turn(role="assistant", parts=[Part(type="text", text="a")]))
    refresh_messages_log(ctx, log)
    assert len(log) == n0 + 2, (n0, len(log))
    assert [m.get("role") for m in log[-2:]] == ["user", "assistant"], log[-2:]
    print("✅ 展示缓存增量 refresh 不重复")


if __name__ == "__main__":
    test_critical_kinds_contract()
    test_per_call_critical_passthrough()
    test_turn_writers_return_event_id()
    test_d1_tool_switch_dormant()
    test_append_control_prefix_validation()
    test_turn_meta_noop_and_unknown_sys_ignored()
    test_title_per_call_critical()
    test_transcript_envelope_roles_and_visible()
    test_model_bytes_unchanged_by_control()
    test_revert_hides_turns_keeps_controls()
    test_load_transcript_and_epoch_authority()
    test_session_count_tristate()
    test_usage_ledger_event_id_matches_transcript()
    test_usage_embedded_in_assistant_event()
    test_context_window_snapshot_and_from_events()
    test_cost_rebuild_from_events()
    test_sys_request_before_send_and_digest()
    test_sys_request_failure_blocks_send()
    test_action_barriers_small_table()
    test_sys_request_not_in_model_bytes()
    test_reset_transcript_r7()
    test_session_scope_ownership_m11()
    test_transcript_incremental_approval_parity()
    test_compaction_transcript_typed_source()
    test_title_generation_event_r10()
    test_display_keeps_pre_compaction_history()
    test_display_compaction_card_position_and_content()
    test_display_revert_hides_tail_keeps_controls_and_new_branch()
    test_display_view_head_and_model_bytes_unchanged()
    test_display_cache_parity_after_revert_and_reset()
    test_timeline_index_matches_display_visibility()
    test_display_messages_incremental_no_duplicate()
