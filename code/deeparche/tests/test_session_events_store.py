"""事件真源会话存储测试（P4 2026-10-22——manifest 退役后）。

覆盖：`save_index` + `load_window`（events.jsonl 真源；无窗口显式
UNBOUNDED）/ `set_name` 索引命名 / `reserve_sid` 事件占用 /
`list_sessions` 索引发现（不扫事件）/ `session_entries` 产物集合 /
`delete` 清退 / 无 events 即 None（fail-closed）。

运行：python tests/test_session_events_store.py
"""

import json
import sys
import tempfile
import threading
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401
from deeparche.tests.support.context_fixture import write_event_session  # noqa: E402

from deeparche.core.context import ConversationEvent  # noqa: E402
from deeparche.core.event_window import (  # noqa: E402
    BranchMarker, ContextWindowError)
from deeparche.orch.event_journal import EventJournal  # noqa: E402
from deeparche.orch.session import (  # noqa: E402
    FileSessionStore, SessionIndexUnsupported, SessionMeta)
from deeparche.product.orch.transcript_view import messages_from_transcript  # noqa: E402


def _store() -> FileSessionStore:
    work = Path(tempfile.mkdtemp(prefix="p4_events_store_"))
    return FileSessionStore(sessions_dir=work / "sessions")


def test_roundtrip_and_name():
    st = _store()
    write_event_session(
        st, "s1", "sys-A", [{"role": "user", "content": "hi"},
                            {"role": "assistant", "content": "yo"}],
        name="旧名")
    loaded = st.load_window("s1")
    assert loaded is not None, "事件会话应可加载"
    assert loaded["system_prompt"] == "sys-A"
    _msgs = messages_from_transcript(loaded["transcript"])
    assert len(_msgs) == 2, _msgs
    assert st.load_window("missing") is None, "无 events 即 None（fail-closed）"
    assert st.set_name("s1", "新名") is True
    assert st.load_window("s1")["meta"].name == "新名", "命名应写 UI 索引"
    # 命名不清空既有名（未显式传 name 的 save_index 保留）
    st.save_index("s1", system_prompt="sys-A", message_count=2)
    assert st.load_window("s1")["meta"].name == "新名"
    print("✅ 事件真源 roundtrip + 索引命名保留")


def test_reserve_list_entries_delete():
    st = _store()
    assert st.reserve_sid("s1") is True
    assert st.reserve_sid("s1") is False, "已登记占用"
    write_event_session(st, "s1", "sys", [{"role": "user", "content": "x"}])
    ids = {m.session_id for m in st.list_sessions()}
    assert "s1" in ids, "事件目录应被发现"
    rels = {e.rel for e in st.session_entries("s1")}
    assert "s1/events.jsonl" in rels, rels
    assert "s1/session.json" in rels, rels
    assert st.delete("s1") is True
    assert st.load_window("s1") is None
    assert "s1" not in {m.session_id for m in st.list_sessions()}
    print("✅ 占用/发现/产物集合/删除（事件目录）")


def test_save_index_checkpoint_preserved_and_path_safe():
    """P4 复核契约：checkpoint=None 保留既有；session_id 路径遍历防护。"""
    st = _store()
    write_event_session(st, "s1", "sys", [{"role": "user", "content": "hi"}])
    st.save_index("s1", system_prompt="sys", checkpoint={"a": 1})
    st.save_index("s1", system_prompt="sys")          # checkpoint=None
    loaded = st.load_window("s1")
    assert loaded["checkpoint"].get("a") == 1, loaded["checkpoint"]
    # 路径遍历：不得在 sessions_dir 之外落文件
    st.save_index("../evil", system_prompt="x", count_is_estimate=False)
    assert not (st.sessions_dir.parent / "evil").exists(), "路径遍历必须被 safe_id 拦截"
    assert (st.sessions_dir / "__evil" / "session.json").is_file(), "safe id 目录"
    print("✅ save_index：checkpoint 保留 + 路径遍历防护")


def test_repair_dangling_idempotent():
    """B+：load_window 纯读；显式 recover_window 幂等（只追加一条 recovery）。"""
    import json as _json
    from deeparche.orch.event_journal import load_events
    st = _store()
    d = st.sessions_dir / "dang"
    d.mkdir(parents=True, exist_ok=True)
    ev = {"event_id": "evt-000001-deadbeef", "seq": 1, "kind": "turn",
          "payload": {"turn": {"role": "assistant", "parts": [
              {"type": "tool_call", "tool_call_id": "c1", "tool_name": "x"}]}},
          "ts": "2026-10-22T00:00:00Z"}
    (d / "events.jsonl").write_text(_json.dumps(ev) + "\n", encoding="utf-8")
    before = (d / "events.jsonl").read_bytes()
    assert st.load_window("dang") is not None
    assert (d / "events.jsonl").read_bytes() == before, "load_window 不得写盘"
    assert st.recover_window("dang") is not None
    assert st.recover_window("dang") is not None
    evs, _h = load_events(st.sessions_dir, "dang")
    rec = [e for e in evs if e.get("kind") == "sys_recovery"]
    assert len(rec) == 1, f"重复 recover_window 不得重复追加 recovery：{len(rec)}"
    print("✅ load_window 纯读；recover_window 幂等（两次仅一条 recovery）")


def test_new_creates_event_session():
    """2026-12-05：/new pending 不落盘；首个内容命令/对话才建事件真源。"""
    from types import SimpleNamespace
    from deeparche.core.context import ContextManager, SystemPromptSpec
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry
    from deeparche.llm.pricing import CostTracker
    from deeparche.orch.event_journal import load_events
    from deeparche.product.orch.actions.base import (
        CommandContext, save_session)
    from deeparche.product.orch.actions.session import cmd_new
    st = _store()
    write_event_session(st, "old1", "sys", [{"role": "user", "content": "hi"}])
    spec = SystemPromptSpec.from_sections({"identity": "sys"})
    ctx = CommandContext(work_dir=str(st.sessions_dir.parent),
                         writer_owner="test-root-owner")
    ctx.session_mgr = st
    ctx.current_session_id = "old1"
    ctx.messages_log = [{"role": "user", "content": "hi"}]
    ctx.session = SimpleNamespace(system_message=spec.render(),
                                  system_spec=spec,
                                  checkpoint={"baseline": "b"})
    ctx.context = ContextManager(spec.render(), spec=spec)
    ctx.loop = AgentLoop(llm=None, context=ctx.context,
                         tools=ToolRegistry())
    ctx.tools = ctx.loop.tools
    ctx.cost_tracker = CostTracker(pricing=None)
    ctx.emit = lambda *a, **k: None
    ctx.confirm = lambda *a, **k: True
    cmd_new(ctx, "")
    sid = ctx.current_session_id
    assert sid and sid != "old1", sid
    # /new 无输入 = pending：不建 events/index/lock。
    assert ctx.pending_session is True
    assert not (st.sessions_dir / sid).exists(), "/new 无输入不得落盘"
    # 首条内容命令（此处用统一 save_session 代表）→ materialize。
    save_session(ctx)
    assert ctx.pending_session is False
    assert (st.sessions_dir / sid / "events.jsonl").is_file(), "新会话缺 events.jsonl"
    evs, _h = load_events(st.sessions_dir, sid)
    assert any(e.get("kind") == "epoch" for e in evs), evs
    loaded = st.load_window(sid)
    assert loaded is not None, "新会话应可 load"
    saved_spec = SystemPromptSpec.from_dict(loaded.get("system_spec"))
    assert saved_spec is not None, loaded.get("system_spec")
    assert saved_spec.render() == spec.render(), saved_spec.render()
    assert ctx.context.spec is not None, "/new 新 Context 应携带 spec"
    assert st.load_window("old1") is not None, "原会话保留"
    print("✅ /new 真实 FileSessionStore（pending 不落盘 → 首命令 events/epoch/索引/spec）")


def test_new_empty_session_spec_resume():
    """/new 空会话（含仅命令输入）持久化 spec，可 load_window + resume。"""
    from types import SimpleNamespace
    from deeparche.core.context import ContextManager, SystemPromptSpec
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry
    from deeparche.llm.pricing import CostTracker
    from deeparche.orch.resume import rebuild_core
    from deeparche.product.orch.actions.base import (
        CommandContext, save_session)
    from deeparche.product.orch.actions.session import cmd_new
    st = _store()
    spec = SystemPromptSpec.from_sections(
        {"identity": "sys", "environment": "env"},
        order=("environment", "identity"))
    system = spec.render()
    ctx = CommandContext(work_dir=str(st.sessions_dir.parent),
                         writer_owner="test-root-owner")
    ctx.session_mgr = st
    ctx.current_session_id = ""
    ctx.messages_log = []
    ctx.session = SimpleNamespace(system_message=system, system_spec=spec,
                                  checkpoint={"baseline": "b"})
    # 裸 Context（无 spec）——真实产品启动装配可由 Session 只读投影兜底。
    ctx.context = ContextManager(system)
    ctx.loop = AgentLoop(llm=None, context=ctx.context,
                         tools=ToolRegistry())
    ctx.tools = ctx.loop.tools
    ctx.cost_tracker = CostTracker(pricing=None)
    ctx.emit = lambda *a, **k: None
    ctx.confirm = lambda *a, **k: True
    cmd_new(ctx, "")
    sid = ctx.current_session_id
    assert ctx.context.spec is not None, \
        "Session.system_spec 应成为新 Context 的 spec"
    assert ctx.context.spec.order == spec.order, ctx.context.spec.order
    # 空会话后续保存（如仅命令输入后的 /save）：索引必须仍带 spec。
    save_session(ctx)
    loaded = st.load_window(sid)
    assert loaded is not None, "空会话应可 load_window"
    saved_spec = SystemPromptSpec.from_dict(loaded.get("system_spec"))
    assert saved_spec is not None, loaded.get("system_spec")
    assert saved_spec.order == spec.order, saved_spec.order
    assert saved_spec.render() == system, saved_spec.render()
    # 恢复入口等价：rebuild_core(require_spec=True) 必须接受该会话。
    resumed, _loop = rebuild_core(
        loaded, list(loaded.get("transcript") or []), 0,
        loop=ctx.loop, tools=ctx.tools, require_spec=True,
        owner_id="test-root-owner", session_store=st)
    assert resumed.spec is not None, "resume 后 Context 应保留 spec"
    assert resumed.spec.render() == system, resumed.spec.render()
    assert resumed.turns == [], resumed.turns
    print("✅ /new 空会话 spec 持久化 + 仅命令保存 + resume")


def test_new_bare_context_keeps_no_spec():
    """/new 裸 Context（无 spec 来源）pending 不落盘；物化 fail-visible。"""
    from types import SimpleNamespace
    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry
    from deeparche.llm.pricing import CostTracker
    from deeparche.product.orch.actions.base import CommandContext
    from deeparche.product.orch.actions.session import cmd_new
    st = _store()
    ctx = CommandContext(work_dir=str(st.sessions_dir.parent),
                         writer_owner="test-root-owner")
    ctx.session_mgr = st
    ctx.current_session_id = ""
    ctx.messages_log = []
    ctx.session = SimpleNamespace(system_message="sys",
                                  checkpoint={"baseline": "b"})
    ctx.context = ContextManager("sys")
    ctx.loop = AgentLoop(llm=None, context=ctx.context,
                         tools=ToolRegistry())
    ctx.tools = ctx.loop.tools
    ctx.cost_tracker = CostTracker(pricing=None)
    ctx.emit = lambda *a, **k: None
    ctx.confirm = lambda *a, **k: True
    cmd_new(ctx, "")
    sid = ctx.current_session_id
    # 2026-12-05：/new 裸 Context 是 pending（无 journal）——不落盘。
    assert ctx.pending_session is True
    assert st.load_window(sid) is None, "裸 Context pending 不得可 load"
    assert ctx.context.spec is None, "无来源时不得伪造 spec"
    # pending 裸 Context 的物化拒绝必须 fail-visible，且不得留下
    # event-only 半边会话（先验 spec，再建 journal）。
    from deeparche.product.orch.actions.base import save_session
    try:
        save_session(ctx)
        raise AssertionError("缺 spec 的 pending 会话必须拒绝保存")
    except RuntimeError as exc:
        assert "SystemPromptSpec" in str(exc), exc
    assert st.load_window(sid) is None
    assert not (st.sessions_dir / sid).exists(), \
        "拒绝保存不得创建 event-only 会话目录"
    print("✅ /new 裸 Context pending 不落盘；缺 spec 物化 fail-visible")


def test_cancelled_turn_persists_index_and_stopped():
    """P4 复核：取消回合写索引（cost/usage）+ resume 可见 stopped 标记。"""
    from types import SimpleNamespace
    from deeparche.core.context import ContextManager
    from deeparche.core.types import Part, Turn, Usage
    from deeparche.llm.pricing import CostTracker
    from deeparche.orch.event_journal import EventJournal
    from deeparche.orch.turn import CANCELLED_MARKER, finalize_turn
    st = _store()
    ctx = ContextManager("sys")
    j = EventJournal(st.sessions_dir, "s1")
    ctx.attach_event_journal(j)
    ctx.ensure_epoch("sys", [])
    ctx.add_user("问题")
    aev = ctx.add_assistant(Turn(role="assistant",
                                 parts=[Part(type="text", text="部分回答")]))
    ctx.append_control("sys_turn_meta", {
        "target_event_id": aev.event_id, "stopped": True,
        "duration_ms": 1}, critical=True)
    tracker = CostTracker(pricing=None)
    tracker.add(Usage(input_tokens=10, output_tokens=5), elapsed=1.0,
                context_sample=True)
    ctx.set_last_usage(Usage(input_tokens=10, output_tokens=5),
                       Usage(input_tokens=10, output_tokens=5))
    session = SimpleNamespace(system_message="sys", checkpoint={"baseline": "b"})
    msgs = [{"role": "user", "content": "问题"}]
    finalize_turn(messages_log=msgs, user_input="问题",
                  content=CANCELLED_MARKER, reasoning_text="", tool_msgs=[],
                  session=session, session_mgr=st, current_session_id="s1",
                  components=None, cost_tracker=tracker, args=None,
                  context=ctx)
    ctx.flush_event_journal()
    j.close()
    loaded = st.load_window("s1")
    assert loaded is not None, "取消回合必须落索引"
    assert loaded["cost_data"]["total"]["input_tokens"] == 10, loaded["cost_data"]
    assert loaded["checkpoint"].get("usage_ledger"), loaded["checkpoint"]
    _msgs = messages_from_transcript(loaded["transcript"])
    assert _msgs and _msgs[-1].get("stopped") is True, _msgs
    print("✅ 取消回合：索引 cost/usage 更新 + resume 可见 stopped")


def test_sys_request_without_assistant_no_auto_resend():
    """C0：有 sys_request、无 assistant ⇒ resume 不自动发；显式重试才发。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.types import StreamEvent, Usage
    from deeparche.orch.event_journal import EventJournal

    class _LLM:
        model = "m"
        adapter = type("A", (), {
            "model": "m", "protocol": "compatible", "thinking": None,
            "sampling": None, "max_output_tokens": None})()

        def __init__(self):
            self.calls = 0

        def stream(self, messages, tools=None, capabilities=None):
            self.calls += 1
            yield StreamEvent(type="text", delta="重试回复")
            yield StreamEvent(type="done", content="重试回复",
                              usage=Usage(input_tokens=2, output_tokens=1))

    st = _store()
    ctx = ContextManager("SYS")
    j = EventJournal(st.sessions_dir, "crash1")
    ctx.attach_event_journal(j)
    ctx.ensure_epoch("SYS", [])
    ctx.add_user("原问题")
    ctx.append_control("sys_request", {
        "call_id": "req-old", "request_digest": "d", "step_index": 0},
        critical=True)
    ctx.flush_event_journal()
    j.close()

    loaded = st.load_window("crash1")
    assert loaded is not None
    assert not [r for r in loaded["transcript"]
                if r.role == "assistant" and r.visible], "不得伪造 assistant"
    msgs = messages_from_transcript(loaded["transcript"])
    assert msgs and msgs[-1]["role"] == "user", msgs
    assert not loaded.get("cost_data", {}).get("per_turn"), \
        "cost 必须 unknown/partial，不得估满"

    llm = _LLM()
    assert llm.calls == 0, "resume 本身不得发送"
    resumed = ContextManager.from_events("SYS", loaded["events"])
    loop = AgentLoop(llm, resumed, ToolRegistry())
    list(loop.run_stream("显式重试"))
    assert llm.calls == 1, f"显式重试应恰好一次，实际 {llm.calls}"
    old = [e for e in resumed.events
           if e.kind == "sys_request"
           and e.payload.get("call_id") == "req-old"]
    assert len(old) == 1, f"旧 request 不得被自动重放：{len(old)}"
    users = [e for e in resumed.events if e.kind == "turn"
             and (e.payload.get("turn") or {}).get("role") == "user"]
    assistants = [e for e in resumed.events if e.kind == "turn"
                  and (e.payload.get("turn") or {}).get("role") == "assistant"]
    assert len(users) == 2 and len(assistants) == 1, (len(users), len(assistants))
    assert resumed.usage_records(), "显式重试的 usage 应随 assistant 事件落账"
    print("✅ crash/no-resend：resume 不发；显式重试一次；旧 request 不重放")


def test_corrupt_session_cli_message():
    """C0：/sessions resume 遇中间坏行给可读提示，不抛裸 RuntimeError。"""
    from types import SimpleNamespace
    from deeparche.core.context import ContextManager
    from deeparche.orch.event_journal import EventJournal, events_path

    st = _store()
    ctx = ContextManager("SYS")
    j = EventJournal(st.sessions_dir, "bad")
    ctx.attach_event_journal(j)
    ctx.ensure_epoch("SYS", [])
    ctx.add_user("一")
    ctx.add_user("二")
    j.close()
    path = events_path(st.sessions_dir, "bad")
    lines = path.read_text(encoding="utf-8").splitlines()
    lines.insert(1, "{oops")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    from deeparche.product.orch.actions.agent import cmd_resume
    out: list[str] = []
    fake = SimpleNamespace(
        session_mgr=st, current_session_id="cur",
        writer_owner="test-root-owner",
        emit=lambda text, level="info": out.append(text))
    cmd_resume(fake, "bad")
    text = "\n".join(out)
    assert "损坏" in text and "recover" in text, text
    assert "RuntimeError" not in text, text
    print("✅ 损坏会话：/sessions resume 可读提示（fail-visible，不裸抛）")


def test_legacy_wal_not_read_and_dropped():
    """P5.2：旧生成级 `<sid>.jsonl` 不读；drop 只按文件名清理。"""
    from deeparche.core.context import ContextManager
    from deeparche.orch.event_journal import EventJournal

    st = _store()
    ctx = ContextManager("SYS")
    j = EventJournal(st.sessions_dir, "wal1")
    ctx.attach_event_journal(j)
    ctx.ensure_epoch("SYS", [])
    ctx.add_user("事件用户")
    ctx.flush_event_journal()
    j.close()
    legacy = st.sessions_dir / "wal1.jsonl"
    legacy.write_text('{"role":"user","content":"WAL 用户"}\n', encoding="utf-8")
    loaded = st.load_window("wal1")
    assert loaded is not None
    msgs = messages_from_transcript(loaded["transcript"])
    assert any(m.get("content") == "事件用户" for m in msgs), msgs
    assert not any(m.get("content") == "WAL 用户" for m in msgs), msgs
    assert st.delete("wal1") is True
    assert not legacy.exists(), "drop 应清理旧 WAL 文件名"
    print("✅ P5.2：旧 WAL 不读；drop 清理旧文件")

def test_recover_repairs_missing_tool_end():
    """M1.2：有 sys_tool_start 无 sys_tool_end ⇒ recover_window 合成 unknown/unknown。"""
    from deeparche.core.context import ContextManager
    from deeparche.orch.event_journal import EventJournal, load_events

    st = _store()
    ctx = ContextManager("SYS")
    j = EventJournal(st.sessions_dir, "toolend")
    ctx.attach_event_journal(j)
    ctx.ensure_epoch("SYS", [])
    ctx.append_control("sys_tool_start", {
        "session_id": "toolend", "call_id": "c1", "call_uid": "g1",
        "tool_name": "shell_execute", "args_hash": "h",
        "run_mode": "process"}, critical=True)
    ctx.flush_event_journal()
    j.close()
    assert st.recover_window("toolend") is not None
    evs, _ = load_events(st.sessions_dir, "toolend")
    ends = [e for e in evs if e.get("kind") == "sys_tool_end"]
    assert len(ends) == 1, ends
    assert ends[0]["payload"]["status"] == "unknown"
    assert ends[0]["payload"]["outcome"] == "unknown"
    print("✅ recover_window 补缺 end：unknown/unknown")

def test_list_sessions_metadata_only():
    """Phase A/A1：list_sessions 只读 session.json，不调用 load_events；0 精确。"""
    import deeparche.orch.event_journal as journal_mod

    st = _store()
    write_event_session(st, "s1", "sys-A",
                        [{"role": "user", "content": "hi"},
                         {"role": "assistant", "content": "yo"}])
    st.save_index("s1", system_prompt="sys-A", message_count=0)
    original = journal_mod.load_events

    def _boom(*args, **kwargs):
        raise AssertionError("list_sessions 调用了 load_events（全量扫描）")

    journal_mod.load_events = _boom
    try:
        metas = st.list_sessions()
    finally:
        journal_mod.load_events = original
    meta = [m for m in metas if m.session_id == "s1"][0]
    # A1：索引存在且 flag 合法 ⇒ 0 是精确的对话 turn 数（不再当“不可得”）。
    assert not meta.count_is_estimate and meta.message_count == 0, meta
    print("✅ list_sessions 只读索引元数据（不调用 load_events；0 精确）")


def test_dialogue_turn_count_single_source():
    """A1：finalize 写索引 / list / load 的消息数 = 对话 turn（命令/通知不计）。"""
    from types import SimpleNamespace
    from deeparche.core.context import ContextManager
    from deeparche.core.types import Part, Turn
    from deeparche.orch.event_journal import EventJournal
    from deeparche.orch.turn import finalize_turn

    st = _store()
    ctx = ContextManager("sys")
    j = EventJournal(st.sessions_dir, "s1")
    ctx.attach_event_journal(j)
    ctx.ensure_epoch("sys", [])
    ctx.add_user("问题")
    ctx.add_assistant(Turn(role="assistant",
                           parts=[Part(type="text", text="回答")]))
    ctx.append_control("sys_command", {
        "direction": "input", "text": "/x", "call_id": "c1"}, critical=True)
    ctx.inject("notice", kind="mcp")
    ctx.append_control("sys_command", {
        "direction": "output", "text": "ok", "call_id": "c2"}, critical=True)
    session = SimpleNamespace(system_message="sys",
                              checkpoint={"baseline": "b"})
    finalize_turn(
        messages_log=[], user_input="问题", content="回答",
        reasoning_text="", tool_msgs=[], session=session, session_mgr=st,
        current_session_id="s1", components=None, cost_tracker=None,
        args=None, context=ctx)
    ctx.flush_event_journal()
    j.close()

    raw = json.loads(
        (st.sessions_dir / "s1" / "session.json").read_text(encoding="utf-8"))
    assert raw["meta"]["message_count"] == 2, raw["meta"]
    assert raw["meta"]["count_is_estimate"] is False, raw["meta"]
    meta = [m for m in st.list_sessions() if m.session_id == "s1"][0]
    assert meta.message_count == 2 and not meta.count_is_estimate, meta
    loaded = st.load_window("s1")
    assert loaded["meta"].message_count == 2, loaded["meta"]
    # 可见记录 5 条（2 turn + 1 notice + 2 command），对话 turn 只有 2 条。
    from deeparche.orch.transcript import conversation_count, visible_count
    assert visible_count(loaded["transcript"]) == 5, loaded["transcript"]
    assert conversation_count(loaded["transcript"]) == 2, loaded["transcript"]
    print("✅ A1：索引/list/load 消息数 = 对话 turn（命令/通知不计）")


def test_count_estimate_flag_roundtrip():
    """A6：窗口/尾页计数显式 estimate；list/load 不把它当完整值。"""
    st = _store()
    write_event_session(st, "s1", "sys-A",
                        [{"role": "user", "content": "hi"},
                         {"role": "assistant", "content": "yo"}])
    st.save_index("s1", system_prompt="sys-A", message_count=3,
                  count_is_estimate=True)
    meta = [m for m in st.list_sessions() if m.session_id == "s1"][0]
    assert meta.count_is_estimate is True, meta
    assert meta.message_count == 3, meta
    loaded = st.load_window("s1")
    # 无 compaction 的 UNBOUNDED 能从事件重放精确计数，load 侧覆盖索引估算。
    assert loaded["meta"].count_is_estimate is False
    assert loaded["meta"].message_count == 2
    st.save_index("s1", system_prompt="sys-A", message_count=2,
                  count_is_estimate=False)
    meta = [m for m in st.list_sessions() if m.session_id == "s1"][0]
    assert meta.count_is_estimate is False
    assert meta.message_count == 2
    print("✅ count_is_estimate 索引/加载 roundtrip（不静默当完整值）")


def test_old_index_without_count_flag_fail_visible():
    """A6：旧索引无 count_is_estimate => unsupported，不猜默认。"""
    st = _store()
    write_event_session(st, "s1", "sys-A",
                        [{"role": "user", "content": "hi"},
                         {"role": "assistant", "content": "yo"}])
    idx_path = st.sessions_dir / "s1" / "session.json"
    idx = json.loads(idx_path.read_text(encoding="utf-8"))
    idx["meta"].pop("count_is_estimate", None)
    idx_path.write_text(json.dumps(idx, ensure_ascii=False), encoding="utf-8")

    for label, fn in (
        ("list_sessions", st.list_sessions),
        ("load_window", lambda: st.load_window("s1")),
        ("load_window_at", lambda: st.load_window_at("s1", 1)),
    ):
        try:
            fn()
        except SessionIndexUnsupported as exc:
            assert "count_is_estimate" in str(exc), exc
        else:
            raise AssertionError(f"旧索引无 flag 时 {label} 必须 fail-visible")
    # 不迁移、不补默认：原文件仍缺少 flag。
    idx2 = json.loads(idx_path.read_text(encoding="utf-8"))
    assert "count_is_estimate" not in idx2["meta"], idx2["meta"]
    print("✅ 旧索引无 count_is_estimate：list/load fail-visible，不迁移")


def test_index_format_must_be_current():
    """format=session-index 正常；旧/未知 format + flag -> fail-visible。"""
    st = _store()
    write_event_session(st, "s1", "sys", [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "yo"},
    ])
    idx_path = st.sessions_dir / "s1" / "session.json"
    current = json.loads(idx_path.read_text(encoding="utf-8"))
    assert current["format"] == "session-index", current["format"]
    assert "count_is_estimate" in current["meta"]
    assert [m.session_id for m in st.list_sessions()] == ["s1"]
    assert st.load_window("s1") is not None
    assert st.load_window_at("s1", 1) is not None

    for fmt in ("session-index-v1", "unknown-format"):
        st2 = _store()
        write_event_session(st2, "s2", "sys", [
            {"role": "user", "content": "hi"},
        ])
        path2 = st2.sessions_dir / "s2" / "session.json"
        idx2 = json.loads(path2.read_text(encoding="utf-8"))
        idx2["format"] = fmt
        # count flag 仍在——证明拒绝的是 format，而不是缺 flag 的旁路。
        assert "count_is_estimate" in idx2["meta"]
        path2.write_text(json.dumps(idx2, ensure_ascii=False),
                         encoding="utf-8")
        for label, fn in (
            ("list_sessions", st2.list_sessions),
            ("load_window", lambda: st2.load_window("s2")),
            ("load_window_at", lambda: st2.load_window_at("s2", 1)),
        ):
            try:
                fn()
            except SessionIndexUnsupported as exc:
                assert "format" in str(exc) or "格式" in str(exc), exc
            else:
                raise AssertionError(f"{fmt} + flag 时 {label} 必须 fail-visible")
        # 不迁移：原 format 保持不变。
        assert json.loads(path2.read_text(encoding="utf-8"))["format"] == fmt
    print("✅ 当前索引 format 正常；旧/未知 format + flag fail-visible")


def test_index_write_rejects_legacy_and_corrupt():
    """B1：旧/损坏索引 + save_index/set_name 必须 fail-visible，文件不变。"""
    for label, mutate in (
        ("legacy-format", lambda idx: idx.__setitem__("format",
                                                      "session-index-v1")),
        ("corrupt", None),
    ):
        st = _store()
        write_event_session(
            st, "s1", "sys", [{"role": "user", "content": "hi"}])
        path = st.sessions_dir / "s1" / "session.json"
        if mutate is not None:
            idx = json.loads(path.read_text(encoding="utf-8"))
            mutate(idx)
            path.write_text(json.dumps(idx, ensure_ascii=False),
                            encoding="utf-8")
        else:
            path.write_text("{not-json", encoding="utf-8")
        before = path.read_bytes()
        for op, fn in (
            ("save_index", lambda: st.save_index(
                "s1", system_prompt="x", count_is_estimate=False)),
            ("set_name", lambda: st.set_name("s1", "name")),
        ):
            try:
                fn()
            except SessionIndexUnsupported:
                pass
            else:
                raise AssertionError(f"{label} + {op} 必须 fail-visible")
            assert path.read_bytes() == before, \
                f"{label} + {op} 不得改写文件"

    st2 = _store()
    try:
        st2.save_index("new", system_prompt="x")
    except SessionIndexUnsupported:
        pass
    else:
        raise AssertionError("新建索引缺 count_is_estimate 必须 fail-visible")
    assert not (st2.sessions_dir / "new" / "session.json").exists()
    print("✅ B1：旧/损坏/缺 count 索引写路径 fail-visible，文件不变")


def test_set_name_preserves_current_index_fields():
    """B1：set_name 只改 name/last_active，保留 spec/checkpoint/count。"""
    st = _store()
    write_event_session(
        st, "s1", "SYS", [{"role": "user", "content": "hi"}],
        checkpoint={"a": 1}, cost_data={"cost": 2})
    st.save_index(
        "s1", system_prompt="SYS", checkpoint={"a": 1},
        cost_data={"cost": 2}, message_count=3, count_is_estimate=True)
    path = st.sessions_dir / "s1" / "session.json"
    before = json.loads(path.read_text(encoding="utf-8"))
    assert st.set_name("s1", "改名") is True
    after = json.loads(path.read_text(encoding="utf-8"))
    for key in ("format", "system_prompt", "system_spec", "cost_data",
                "checkpoint"):
        assert after.get(key) == before.get(key), (key, after.get(key))
    meta_b, meta_a = before["meta"], after["meta"]
    for key in ("session_id", "role", "created_at", "message_count",
                "count_is_estimate"):
        assert meta_a.get(key) == meta_b.get(key), (key, meta_a.get(key))
    assert meta_a["name"] == "改名"
    assert float(meta_a["last_active"]) >= float(meta_b["last_active"])
    print("✅ B1：set_name 局部更新，spec/checkpoint/count 保留")


def test_concurrent_set_name_and_save_index_no_lost_update():
    """B1：同一会话 set_name/finalize 并发不丢 name/checkpoint/count。"""
    st = _store()
    write_event_session(
        st, "s1", "sys", [{"role": "user", "content": "hi"}])
    for i in range(12):
        barrier = threading.Barrier(2)
        errors = []

        def _name():
            try:
                barrier.wait(timeout=5)
                st.set_name("s1", f"name-{i}")
            except Exception as exc:                         # noqa: BLE001
                errors.append(exc)

        def _save():
            try:
                barrier.wait(timeout=5)
                st.save_index(
                    "s1", system_prompt="sys", checkpoint={"i": i},
                    cost_data={"i": i}, message_count=i,
                    count_is_estimate=False)
            except Exception as exc:                         # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=_name), threading.Thread(target=_save)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert not errors, errors
        raw = json.loads((st.sessions_dir / "s1" / "session.json")
                         .read_text(encoding="utf-8"))
        assert raw["meta"]["name"] == f"name-{i}", raw["meta"]
        assert raw["checkpoint"] == {"i": i}, raw["checkpoint"]
        assert raw["meta"]["count_is_estimate"] is False, raw["meta"]
        assert raw["meta"]["message_count"] == i, raw["meta"]
    print("✅ B1：并发 set_name/finalize 无 lost update")


def test_recover_gate_precedes_repair():
    """B6：旧 format + torn tail 在 repair 前失败，事件/索引零写入。"""
    st = _store()
    write_event_session(
        st, "s1", "sys", [{"role": "user", "content": "hi"}])
    idx_path = st.sessions_dir / "s1" / "session.json"
    ev_path = st.sessions_dir / "s1" / "events.jsonl"
    idx = json.loads(idx_path.read_text(encoding="utf-8"))
    idx["format"] = "session-index-v1"
    idx_path.write_text(json.dumps(idx, ensure_ascii=False),
                        encoding="utf-8")
    with open(ev_path, "a", encoding="utf-8") as fh:
        fh.write('{"event_id":"torn","seq":')
    idx_before, ev_before = idx_path.read_bytes(), ev_path.read_bytes()
    try:
        st.recover_window("s1")
    except SessionIndexUnsupported:
        pass
    else:
        raise AssertionError("旧 format 必须在 repair 前 fail-visible")
    assert idx_path.read_bytes() == idx_before
    assert ev_path.read_bytes() == ev_before
    print("✅ B6：旧 format + torn tail 无 recovery/index 写入")


def test_branch_target_seq_mismatch_fails_on_load():
    """B7：durable branch target id/seq 不一致 ⇒ load fail-visible。"""
    st = _store()
    write_event_session(
        st, "s1", "sys", [{"role": "user", "content": "hi"}])
    journal = EventJournal(st.sessions_dir, "s1")
    events = list(journal.iter_events())
    target = next(e for e in events if e["kind"] == "turn")
    marker = BranchMarker(
        branch_id="branch-bad-seq",
        target_event_id=target["event_id"],
        target_seq=int(target["seq"]) + 1,
        source_window_id=None, branch_head_event_id=None,
        reason="revert")
    journal.append(ConversationEvent(
        event_id="evt-branch-bad-seq", seq=int(events[-1]["seq"]) + 1,
        kind="sys_branch", payload=marker.to_dict(),
        ts="2026-11-20T00:00:00Z"))
    journal.close()
    try:
        st.load_window("s1")
    except ContextWindowError as exc:
        assert "target_seq" in str(exc) or "不一致" in str(exc), exc
    else:
        raise AssertionError("branch target id/seq 不一致必须 fail-visible")
    print("✅ B7：durable branch target id/seq 不一致 fail-visible")


def test_legacy_two_event_revert_branch_fails_visible():
    """B3：旧 sys_revert / 旧字段 sys_branch 都必须 fail-visible，不迁移。"""
    st = _store()
    write_event_session(
        st, "s1", "sys", [{"role": "user", "content": "u1"}])
    journal = EventJournal(st.sessions_dir, "s1")
    events = list(journal.iter_events())
    seq = int(events[-1]["seq"]) + 1
    journal.append(ConversationEvent(
        event_id="evt-legacy-revert", seq=seq, kind="sys_revert",
        payload={"target_event_id": None}, ts="2026-11-20T00:00:00Z"))
    journal.close()
    try:
        st.load_window("s1")
    except ContextWindowError as exc:
        assert "旧双事件" in str(exc), exc
    else:
        raise AssertionError("旧 sys_revert 必须 fail-visible")

    st2 = _store()
    write_event_session(
        st2, "s2", "sys", [{"role": "user", "content": "u1"}])
    journal2 = EventJournal(st2.sessions_dir, "s2")
    events2 = list(journal2.iter_events())
    target = next(e for e in events2 if e["kind"] == "turn")
    seq2 = int(events2[-1]["seq"]) + 1
    journal2.append(ConversationEvent(
        event_id="evt-legacy-branch", seq=seq2, kind="sys_branch",
        payload={
            "branch_id": "branch-old", "target_event_id": target["event_id"],
            "target_seq": int(target["seq"]),
            "revert_event_id": "evt-legacy-revert",
            "source_window_id": None, "branch_head_event_id": None,
            "reason": "revert",
        }, ts="2026-11-20T00:00:00Z"))
    journal2.close()
    try:
        st2.load_window("s2")
    except ContextWindowError as exc:
        assert "旧双事件" in str(exc), exc
    else:
        raise AssertionError("旧字段 sys_branch 必须 fail-visible")
    print("✅ B3：旧 sys_revert / 旧 sys_branch 字段 fail-visible，不迁移")


def test_list_sessions_identity_fields_from_index():
    """S1：SessionMeta 身份字段从 session.json 索引读取，不加载 events。

    主会话：agent_kind=primary、parent/root 空、depth=0、agent 取
    checkpoint.agent；子会话：agent_kind=subagent、parent/root 取
    checkpoint、depth=lineage 长度、agent 取 checkpoint.agent。
    同时验证既有构造（前 5 个位置参数）不被尾部字段破坏。
    """
    import deeparche.orch.event_journal as journal_mod

    st = _store()
    write_event_session(st, "main1", "sys-M",
                        [{"role": "user", "content": "hi"},
                         {"role": "assistant", "content": "yo"}],
                        checkpoint={"agent": "code"})
    write_event_session(
        st, "sub1", "sys-S",
        [{"role": "user", "content": "task"},
         {"role": "assistant", "content": "done"}],
        checkpoint={
            "agent_type": "subagent", "agent": "writer",
            "parent": "main1", "root": "main1", "lineage": ["main1"],
        })

    original = journal_mod.load_events

    def _boom(*args, **kwargs):
        raise AssertionError("list_sessions 调用了 load_events（全量扫描）")

    journal_mod.load_events = _boom
    try:
        metas = {m.session_id: m for m in st.list_sessions()}
    finally:
        journal_mod.load_events = original

    main = metas["main1"]
    assert main.agent_kind == "primary", main
    assert main.parent_session_id == "" and main.root_session_id == "", main
    assert main.depth == 0 and main.agent == "code", main

    sub = metas["sub1"]
    assert sub.agent_kind == "subagent", sub
    assert sub.parent_session_id == "main1", sub
    assert sub.root_session_id == "main1", sub
    assert sub.depth == 1 and sub.agent == "writer", sub

    # load_window 同一身份口径（有索引即可，不额外加载 events）。
    loaded_sub = st.load_window("sub1")["meta"]
    assert loaded_sub.agent_kind == "subagent", loaded_sub
    assert loaded_sub.parent_session_id == "main1", loaded_sub
    assert loaded_sub.root_session_id == "main1", loaded_sub
    assert loaded_sub.depth == 1 and loaded_sub.agent == "writer", loaded_sub

    legacy = SessionMeta("sid", "default", 1.0, 2.0, 3)
    assert legacy.agent_kind == "primary" and legacy.depth == 0
    print("✅ SessionMeta 身份字段（索引直读 + 默认值兼容既有构造）")


def main() -> None:
    failed = 0
    for fn in (test_roundtrip_and_name, test_reserve_list_entries_delete,
               test_save_index_checkpoint_preserved_and_path_safe,
               test_repair_dangling_idempotent,
               test_new_creates_event_session,
               test_new_empty_session_spec_resume,
               test_new_bare_context_keeps_no_spec,
               test_cancelled_turn_persists_index_and_stopped,
               test_sys_request_without_assistant_no_auto_resend,
               test_corrupt_session_cli_message,
               test_legacy_wal_not_read_and_dropped,
               test_recover_repairs_missing_tool_end,
               test_list_sessions_metadata_only,
               test_dialogue_turn_count_single_source,
               test_count_estimate_flag_roundtrip,
               test_old_index_without_count_flag_fail_visible,
               test_index_format_must_be_current,
               test_index_write_rejects_legacy_and_corrupt,
               test_set_name_preserves_current_index_fields,
               test_concurrent_set_name_and_save_index_no_lost_update,
               test_recover_gate_precedes_repair,
               test_branch_target_seq_mismatch_fails_on_load,
               test_legacy_two_event_revert_branch_fails_visible,
               test_list_sessions_identity_fields_from_index):
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            failed += 1
            import traceback
            traceback.print_exc()
            print(f"❌ {fn.__name__} 失败: {exc}")
    if failed:
        print(f"\n事件存储测试: {23 - failed}/23 通过")
        sys.exit(1)
    print("\n事件存储测试全部通过 ✅（23 项）")


if __name__ == "__main__":
    main()
