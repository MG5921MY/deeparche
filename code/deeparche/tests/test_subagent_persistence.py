#!/usr/bin/env python3
"""
有状态子代理测试（2026-08-16——理论 v4 落地）。

覆盖：
- 默认无状态（persistent 未声明 → 不落盘——现状零回归）
- persistent 类型声明 → 落盘（同主会话库/格式 + name 标记 + 所有权元数据）
- 续接（subagent_id）→ 历史恢复（LLM 看到历史）
- 所有权拒绝（其他父会话 id 续接 → denied）
- 参数 true + 类型 false → denied（明确错误）
- subagent_id 无效 → 软失败 error
- 工具 schema 两参数 + session 属性回传三态（参数 true/类型声明/无状态）
- format_result（后台注入包装）session 属性两态
- 结果模板单源契约（orch 模板 == builtin 回退副本——字节一致）

运行：python tests/test_subagent_persistence.py
"""

import json
import os
import sys
import tempfile
from pathlib import Path

code_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, code_dir)
from deeparche.tests._test_bootstrap import setup_stdout  # 任务E单源
from deeparche.tests.support.subagent_fixture import with_assembler

from deeparche.core.context import ContextManager, SystemPromptSpec
from deeparche.core.loop import AgentLoop
from deeparche.core.tools import ToolRegistry
from deeparche.core.types import StreamEvent
from deeparche.orch.session import FileSessionStore
from deeparche.orch.subagent import (  # noqa: E402
    SubAgentConfig,
    SubAgentDeps,
    SubAgentManager,
    SubAgentPolicy,
    SubAgentResult,
)


class FakeLLM:
    """记录每轮看到的完整消息——续接验证（历史可见性）。"""

    def __init__(self, reply="回复"):
        self.reply = reply
        self.seen: list[list[dict]] = []

    def stream(self, messages, tools=None, capabilities=None):
        self.seen.append(list(messages))
        yield StreamEvent(type="text", delta=self.reply)
        yield StreamEvent(type="done", content=self.reply)


class ToolLLM:
    """工具轮 FakeLLM：奇数次 LLM 调用产 tool_call（loop 转发→执行 noop→
    tool_result），偶数次文本收尾——每次 run_subagent 都是完整工具轮。
    tool_call 载荷用顶层 name 格式（真实 LLM 客户端风格——loop 转发
    event.tool_call.get("name")）。"""

    def __init__(self):
        self._call_count = 0

    def stream(self, messages, tools=None, capabilities=None):
        self._call_count += 1
        if self._call_count % 2 == 1:
            yield StreamEvent(type="tool_call", tool_call={
                "id": f"call_test_{self._call_count}", "type": "function",
                "name": "noop", "arguments": "{}"})
            yield StreamEvent(type="done")
        else:
            yield StreamEvent(type="text", delta="工具已完成")
            yield StreamEvent(type="done", content="工具已完成")


def _make_manager(work: Path, parent_id: str, configs: dict, llm=None):
    sm = FileSessionStore(sessions_dir=work / "sessions")
    parent_tools = ToolRegistry()

    @parent_tools.register(name="noop", description="noop",
                           parameters={"type": "object", "properties": {}})
    def noop(**kw):
        return "ok"

    loop = AgentLoop(llm=llm or FakeLLM(),
                     context=ContextManager(system_message="父 system"),
                     tools=parent_tools)
    mgr = SubAgentManager(
        with_assembler(parent_loop=loop, parent_registry=parent_tools,
                     session_mgr=sm, parent_session_id=parent_id,
                     background_runner=None),
        SubAgentPolicy(configs=configs))
    return mgr, sm


def test_default_stateless_no_persist():
    """2026-10-19（用户裁定）：**默认持久化**——`SubAgentConfig.persistent` 默认
    已由 false 改为 **true** ⇒ 未声明 persistent 的类型**落盘**（可续接）。"""
    work = Path(tempfile.mkdtemp(prefix="sub_persist_"))
    mgr, sm = _make_manager(work, "p1", {
        "x": SubAgentConfig(name="x", description="d")})
    result = mgr.run_subagent("任务一")
    assert result.status == "ok", result.output
    assert list((work / "sessions").glob("*/events.jsonl")) != [], \
        "默认（persistent 未声明 ⇒ true）应落盘（events.jsonl）"
    print("✅ 默认持久化（未声明即落盘——2026-10-19 用户裁定）")


def test_explicit_stateless_does_not_persist():
    """显式 `persistent=False` ⇒ 无状态（不落盘）——默认改 true 后的对照腿。"""
    work = Path(tempfile.mkdtemp(prefix="sub_persist_off_"))
    mgr, sm = _make_manager(work, "p1", {
        "x": SubAgentConfig(name="x", description="d", persistent=False)})
    result = mgr.run_subagent("任务一")
    assert result.status == "ok", result.output
    assert list((work / "sessions").glob("*/events.jsonl")) == [], \
        "显式 persistent=False 不应落盘"
    print("✅ 显式无状态（persistent=False 不落盘）")


def test_persistent_type_declared_saves():
    """persistent=true（类型声明）→ 落盘：会话名（2026-08-19 语义收敛——
    同主代理标题生成——测试 LLM 无 complete → 生成失败静默 → 空名——
    save 层保持既有）+ 所有权元数据。"""
    work = Path(tempfile.mkdtemp(prefix="sub_persist2_"))
    mgr, sm = _make_manager(work, "parent-1", {
        "x": SubAgentConfig(name="x", description="d", persistent=True)})
    result = mgr.run_subagent("任务一")
    assert result.status == "ok", result.output
    saved = sm.load_window(result.subagent_id)
    assert saved is not None, "persistent 子代理应落盘"
    # 标题生成失败静默（测试 LLM 无 complete——命名是锦上添花不中断）
    assert saved["meta"].name == "", saved["meta"]
    cp = saved["checkpoint"]
    assert cp["agent_type"] == "subagent" and cp["parent"] == "parent-1", cp
    # 2026-08-19 语义收敛：checkpoint["agent"]=类型名（resume 工具视图锚点）
    assert cp["agent"] == "x", cp
    from deeparche.product.orch.transcript_view import messages_from_transcript
    _msgs = messages_from_transcript(saved["transcript"])
    assert len(_msgs) == 2, "user + assistant 两条"
    assert _msgs[0]["role"] == "user"
    print("✅ persistent 类型声明落盘（同库同格式 + 标题机制 + 元数据）")


def test_resume_sees_history():
    """续接：第二次调用（subagent_id）→ LLM 看到历史 + 消息追加。"""
    work = Path(tempfile.mkdtemp(prefix="sub_resume_"))
    llm = FakeLLM()
    mgr, sm = _make_manager(work, "parent-1", {
        "x": SubAgentConfig(name="x", description="d", persistent=True)},
        llm=llm)
    r1 = mgr.run_subagent("记住：代号 Zeta")
    assert r1.status == "ok"
    llm.seen.clear()
    r2 = mgr.run_subagent("代号是什么？", subagent_id=r1.subagent_id,
                          persistent=True)
    assert r2.status == "ok", r2.output
    saved = sm.load_window(r1.subagent_id)
    from deeparche.product.orch.transcript_view import messages_from_transcript
    _msgs = messages_from_transcript(saved["transcript"])
    assert len(_msgs) == 4, f"应追加至 4 条: {len(_msgs)}"
    second_view = "".join(str(m) for m in llm.seen[0])
    assert "Zeta" in second_view, f"续接应看到历史: {second_view[:120]}"
    print("✅ 续接（历史恢复 + 消息追加）")


def test_ownership_denied():
    """所有权：其他父会话 id 续接 → denied（明确错误）。"""
    work = Path(tempfile.mkdtemp(prefix="sub_owner_"))
    mgr1, sm = _make_manager(work, "parent-1", {
        "x": SubAgentConfig(name="x", description="d", persistent=True)})
    r1 = mgr1.run_subagent("任务")
    assert r1.status == "ok"
    # 另一父会话的 manager（同一 sessions 库）
    mgr2, _ = _make_manager(work, "parent-2", {
        "x": SubAgentConfig(name="x", description="d", persistent=True)})
    r2 = mgr2.run_subagent("续接", subagent_id=r1.subagent_id, persistent=True)
    assert r2.status == "denied", r2
    assert "不属于当前会话" in r2.output, r2.output
    print("✅ 所有权拒绝（他父续接 denied）")


def test_param_true_type_false_denied():
    """参数 persistent=true + 类型 false → denied（明确错误）。"""
    work = Path(tempfile.mkdtemp(prefix="sub_decl_"))
    mgr, sm = _make_manager(work, "p1", {
        "x": SubAgentConfig(name="x", description="d", persistent=False)})
    r = mgr.run_subagent("任务", persistent=True)
    assert r.status == "denied" and "未开启持久化" in r.output, r.output
    print("✅ 参数 true + 类型 false → denied（明确错误）")


def test_invalid_subagent_id_soft_fail():
    """subagent_id 无效 → 软失败（error——不崩溃）。"""
    work = Path(tempfile.mkdtemp(prefix="sub_badid_"))
    mgr, sm = _make_manager(work, "p1", {
        "x": SubAgentConfig(name="x", description="d", persistent=True)})
    r = mgr.run_subagent("任务", subagent_id="sub-nonexist-9",
                         persistent=True)
    assert r.status == "error" and "不存在" in r.output, r.output
    print("✅ subagent_id 无效软失败（error 不崩溃）")


def test_tool_schema_and_session_attr():
    """工具 schema 两参数 + session 属性回传（参数 true / 类型声明 / 无状态）。"""
    from deeparche.builtin.subagent_tool import register_subagent_tool

    work = Path(tempfile.mkdtemp(prefix="sub_schema_"))
    llm = FakeLLM(reply="工具回复")
    mgr, sm = _make_manager(work, "parent-1", {
        "x": SubAgentConfig(name="x", description="d", persistent=True)},
        llm=llm)
    registry = ToolRegistry()
    register_subagent_tool(registry, mgr)
    spec = registry.get("subagent")
    props = spec.parameters["properties"]
    assert "subagent_id" in props and "persistent" in props, props.keys()
    # 参数 persistent=true → session 属性
    out = spec.fn(task="做任务", persistent=True)
    assert "session=" in out and "工具回复" in out, out
    # 类型声明 persistent=true + 参数缺省 → 同样回传 session
    # （2026-08-16 审计修复：此前缺省不回传——续接链路断）
    out2 = spec.fn(task="做任务")
    assert "session=" in out2, f"类型声明持久化应回传 session: {out2}"
    # 无状态类型（persistent=false）+ 参数缺省 → 不带 session 属性
    work3 = Path(tempfile.mkdtemp(prefix="sub_schema3_"))
    mgr3, _ = _make_manager(work3, "parent-3", {
        "x": SubAgentConfig(name="x", description="d", persistent=False)})
    registry3 = ToolRegistry()
    register_subagent_tool(registry3, mgr3)
    out3 = registry3.get("subagent").fn(task="做任务")
    assert "session=" not in out3, out3
    print("✅ 工具 schema 两参数 + session 属性回传（参数/类型声明/无状态三态）")


def test_tool_round_messages_paired():
    """工具轮落盘：assistant tool_calls 条目在 tool 结果之前（API 配对契约）。

    2026-08-16 审计修复回归（真实交互暴露）：此前工具轮 pending 从未
    填充（loop 转发事件不带 tool_call 字段——恒空）+ 工具轮无 done 落点
    → 落盘缺 assistant tool_calls 条目 → 续接 API 400（"Messages with
    role 'tool' must be a response to a preceding message with
    'tool_calls'"）。
    """
    work = Path(tempfile.mkdtemp(prefix="sub_toolpair_"))
    mgr, sm = _make_manager(work, "parent-1", {
        "x": SubAgentConfig(name="x", description="d", persistent=True)},
        llm=ToolLLM())
    result = mgr.run_subagent("调用 noop 工具")
    assert result.status == "ok", result.output
    saved = sm.load_window(result.subagent_id)
    from deeparche.product.orch.transcript_view import messages_from_transcript
    msgs = messages_from_transcript(saved["transcript"])
    roles = [m["role"] for m in msgs]
    assert roles == ["user", "assistant", "tool", "assistant"], f"结构: {roles}"
    tc_entry = msgs[1]
    assert tc_entry.get("tool_calls"), f"缺 tool_calls: {tc_entry}"
    assert tc_entry["tool_calls"][0]["function"]["name"] == "noop"
    assert tc_entry["tool_calls"][0]["id"], "tool_calls id 非空"
    # 2026-09-14 修复回归：参数单次 JSON 编码（dict 落盘）——此前子代理
    # 先 dumps 成字符串再经 SessionLog 二次编码 → 续接重放为字符串字面量
    import json as _json
    _args_raw = tc_entry["tool_calls"][0]["function"]["arguments"]
    _args_parsed = (_json.loads(_args_raw) if isinstance(_args_raw, str)
                    else _args_raw)
    assert isinstance(_args_parsed, dict), \
        f"arguments 应单次编码为对象: {_args_raw!r}"
    # 续接重建（公共 Context 投影）后工具参数仍为 dict（重放合法）
    from deeparche.tests.support.context_fixture import context_from_messages
    _ctx = context_from_messages("SYS", msgs)
    _tc_parts = [p for t in _ctx.turns for p in t.parts if p.type == "tool_call"]
    assert _tc_parts and isinstance(_tc_parts[0].tool_arguments, dict), \
        f"重建后 tool_arguments 应为 dict: {_tc_parts}"
    # 续接重建后 _messages_to_turns 序列化仍保持配对（真实 API 契约）
    r2 = mgr.run_subagent("再调用一次", subagent_id=result.subagent_id,
                          persistent=True)
    assert r2.status == "ok", r2.output
    saved2 = sm.load_window(result.subagent_id)
    roles2 = [m["role"] for m in messages_from_transcript(saved2["transcript"])]
    assert roles2 == ["user", "assistant", "tool", "assistant",
                      "user", "assistant", "tool", "assistant"], \
        f"续接结构: {roles2}"
    print("✅ 工具轮落盘配对（assistant tool_calls 在 tool 结果之前 + 续接保持）")


def test_persist_child_uses_tail_page():
    """Phase B/C：子代理落盘/命名只用**当前展示尾页**，不构造 full_msgs。

    60 个 user/assistant 回合（120 条消息）后，`_persist_child_session`
    传给 persist_turn 的 messages_log 必须是 journal 尾页（≤ 默认页大小），
    且会话名使用同一尾页；完整事件仍由 events.jsonl 保存。
    """
    from deeparche.core.event_window import DEFAULT_PAGE_LIMIT
    from deeparche.core.types import Part, Turn
    from deeparche.orch.event_journal import EventJournal
    from deeparche.orch import persist as persist_mod
    from deeparche.orch import subagent_sessions as ss_mod
    from deeparche.product.orch.transcript_view import messages_from_transcript

    work = Path(tempfile.mkdtemp(prefix="sub_tail_"))
    mgr, sm = _make_manager(work, "parent-tail", {
        "x": SubAgentConfig(name="x", description="d", persistent=True)})
    sid = "sub-tail-1"
    ctx = ContextManager(
        "CHILD-SYS",
        spec=SystemPromptSpec.from_sections({"identity": "CHILD-SYS"}))
    journal = EventJournal(sm.sessions_dir, sid)
    ctx.attach_event_journal(journal)
    ctx.ensure_epoch("CHILD-SYS", [])
    for i in range(60):
        ctx.add_user(f"u{i}")
        ctx.add_assistant(Turn(role="assistant", parts=[
            Part(type="text", text=f"a{i}")]))
    ctx.flush_event_journal()
    full_events = list(journal.iter_events())
    assert len(full_events) > DEFAULT_PAGE_LIMIT

    captured: dict = {}
    name_seen: dict = {}
    orig_persist = persist_mod.persist_turn
    orig_name = ss_mod._session_name

    def _spy_persist(**kw):
        captured.update(kw)
        return orig_persist(**kw)

    def _spy_name(loop, messages, title_prompt=None):
        name_seen["messages"] = list(messages)
        return ""

    class _Loop:
        context = ctx

    persist_mod.persist_turn = _spy_persist
    ss_mod._session_name = _spy_name
    try:
        mgr._active[sid] = {"tracker": None}
        mgr._persist_child_session(
            None, sid, "task", SubAgentResult(
                status="ok", output="done", subagent_id=sid, depth=1),
            _Loop(), "CHILD-SYS", SubAgentConfig(name="x"), True)
    finally:
        persist_mod.persist_turn = orig_persist
        ss_mod._session_name = orig_name
        mgr._active.pop(sid, None)
        journal.close()

    tail = list(captured.get("messages_log") or [])
    assert tail, "尾页 messages_log 不应为空"
    assert len(tail) <= DEFAULT_PAGE_LIMIT, (
        f"尾页超过默认页大小: {len(tail)}")
    assert name_seen.get("messages") == tail, "会话名必须使用同一尾页"
    assert int(captured.get("event_seq") or 0) == int(full_events[-1]["seq"])
    assert int(captured.get("message_count") or 0) <= len(tail)
    assert captured.get("count_is_estimate") is True, captured
    saved = sm.load_window(sid)
    # Unbounded 加载能重放出精确全量，因此 load 侧恢复为精确计数。
    assert saved["meta"].count_is_estimate is False
    assert saved["meta"].message_count == 120
    full_msgs = messages_from_transcript(saved["transcript"])
    assert len(full_msgs) == 120, f"完整事件应保留 120 条消息: {len(full_msgs)}"
    assert len(tail) < len(full_msgs), (
        f"尾页不得等于全量: tail={len(tail)} full={len(full_msgs)}")
    print("✅ 子代理落盘/命名只用尾页（完整历史在 events.jsonl）")


def test_resume_requires_load_window_no_full_fallback():
    """Phase C：子代理续接只接受 load_window；旧 store 无全量回退。"""
    work = Path(tempfile.mkdtemp(prefix="sub_nowindow_"))
    mgr, sm = _make_manager(work, "parent-nowindow", {
        "x": SubAgentConfig(name="x", description="d", persistent=True)})

    class _NoWindowStore:
        def recover_window(self, sid):
            return None

        def save_index(self, sid, **kw):
            return None

    from dataclasses import replace
    mgr._deps = replace(mgr._deps, session_mgr=_NoWindowStore())
    try:
        mgr._load_child_record("sub-x-1")
    except TypeError as exc:
        assert "load_window" in str(exc), exc
    else:
        raise AssertionError("缺 load_window 必须 fail-visible")
    print("✅ 子代理续接仅 load_window（无全量回退）")


def test_child_system_spec_persisted_and_resume_gate():
    """S1：子会话落盘 system_spec 非空；/sessions resume 不再误报 0.45.7。

    S0 复现：新建子 Context 未传 spec ⇒ session.json.system_spec=None ⇒
    恢复把当前会话判成“0.45.7 及更早格式”。修复后主/子同一
    system_spec 契约；本守卫同时保留旧格式负向控制（spec=None 仍拒绝）。
    """
    from types import SimpleNamespace

    work = Path(tempfile.mkdtemp(prefix="sub_spec_gate_"))
    mgr, sm = _make_manager(work, "parent-spec", {
        "x": SubAgentConfig(name="x", description="d", persistent=True)})
    result = mgr.run_subagent("任务一", "x")
    assert result.status == "ok", result.output
    sid = result.subagent_id
    assert sid, "持久化子代理必须有会话 id"

    idx_path = work / "sessions" / sid / "session.json"
    idx = json.loads(idx_path.read_text(encoding="utf-8"))
    assert idx.get("system_spec") is not None, idx
    assert SystemPromptSpec.from_dict(idx["system_spec"]) is not None
    loaded = sm.recover_window(sid)
    assert loaded is not None
    assert SystemPromptSpec.from_dict(loaded.get("system_spec")) is not None

    from deeparche.product.orch.actions.session import cmd_sessions
    import deeparche.product.orch.restore as restore_mod

    emitted: list[tuple[str, str]] = []
    ctx = SimpleNamespace(
        session_mgr=sm, current_session_id="parent-spec",
        agent_presets={}, default_preset=None, prompts_cfg={},
        agent_prompt_text="",
        emit=lambda text, level="info": emitted.append((level, text)))

    class _AfterGate(Exception):
        pass

    orig_plan = restore_mod.build_restore_plan

    def _stop_after_gate(*_a, **_k):
        raise _AfterGate

    restore_mod.build_restore_plan = _stop_after_gate
    try:
        try:
            cmd_sessions(ctx, f"resume subagent {sid}")
        except _AfterGate:
            pass
        else:
            raise AssertionError("新子会话应在通过 0.45.7 gate 后继续")
    finally:
        restore_mod.build_restore_plan = orig_plan
    assert not any("0.45.7" in text for _, text in emitted), emitted

    # 负向控制：spec=None 的旧索引仍必须可见拒绝（gate 未空转）。
    payload = json.loads(idx_path.read_text(encoding="utf-8"))
    payload["system_spec"] = None
    idx_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    emitted.clear()
    res = cmd_sessions(ctx, f"resume subagent {sid}")
    assert res.code == "unsupported_schema", res
    assert any("0.45.7" in text for _, text in emitted), emitted
    print("✅ 子会话 system_spec 非空 + /sessions resume gate"
          "（当前格式放行/旧格式拒绝）")


def test_session_info_marks_tail_scope_and_compaction_index():
    """A5：窗口化子会话的 session_info 明示 tail + compaction_index。"""
    from deeparche.orch.session import SessionMeta

    work = Path(tempfile.mkdtemp(prefix="sub_scope_"))
    mgr, _ = _make_manager(work, "p1", {
        "x": SubAgentConfig(name="x", description="d")})
    meta = SessionMeta(
        session_id="sub-window", role="default", created_at=1.0,
        last_active=2.0, message_count=7, name="x",
        count_is_estimate=True)
    from deeparche.orch.subagent_sessions import SubAgentSessionService

    original = SubAgentSessionService._load_child_record

    def _loaded(_self, sid):
        return {
            "checkpoint": {"agent_type": "subagent", "parent": "p1",
                           "status": "done", "agent": "x"},
            "meta": meta, "windowed": True, "compaction_index": 3,
            "transcript": [],
        }

    SubAgentSessionService._load_child_record = _loaded
    try:
        out = mgr.session_info("sub-window")
    finally:
        SubAgentSessionService._load_child_record = original
    assert "范围: 尾页" in out, out
    assert "compaction_index=3" in out, out
    assert "消息数: ~7" in out, out
    assert "完整（显式 UNBOUNDED）" not in out, out
    print("✅ 子代理 session_info：tail scope + compaction_index")


def test_format_result_session_attr():
    """orch 格式化单源 format_result：session_id 非空 → session 属性。"""
    from deeparche.orch.subagent import SubAgentResult

    work = Path(tempfile.mkdtemp(prefix="sub_wrap_"))
    mgr, sm = _make_manager(work, "parent-1", {
        "x": SubAgentConfig(name="x", description="d", persistent=True)})
    # 直接调用 format_result（后台完成注入与工具返回共用的格式化路径）
    wrapped = mgr.format_result(SubAgentResult(
        status="ok", output="内容", subagent_id="sub-p1-1", depth=1,
        session_id="sub-p1-1"))
    assert 'session="sub-p1-1"' in wrapped, wrapped
    # 无 session_id（无状态/拒绝）→ 无 session 属性
    wrapped2 = mgr.format_result(SubAgentResult(
        status="denied", output="拒绝", subagent_id="", depth=0))
    assert "session=" not in wrapped2, wrapped2
    print("✅ 格式化单源 format_result session 属性（有/无 session_id 两态）")


def test_result_envelope_single_source():
    """结果格式化单源契约（0.8.0 审计 B5）：唯一实现在 core。

    orch（manager.format_result）与 builtin（工具回退/最小执行器）共同
    引用 core/subagent_result——本测试锁定同输入字节同形（session/label
    注入零分叉）。
    """
    from deeparche.core.subagent_result import (
        SUBAGENT_RESULT_TEMPLATE,
        format_subagent_result,
    )
    from deeparche.orch.subagent import SUBAGENT_RESULT_TEMPLATE as orch_tpl

    assert orch_tpl is SUBAGENT_RESULT_TEMPLATE or orch_tpl == SUBAGENT_RESULT_TEMPLATE, (
        "orch 与 core 的结果模板已漂移——必须单源")
    out = format_subagent_result("ok", 1, "内容", session_id="sub-x-1",
                                 label="检索")
    assert out == (
        '<subagent_result status="ok" depth="1" session="sub-x-1" label="检索">\n'
        '内容\n</subagent_result>'), out
    print("✅ 结果格式化单源（core 唯一实现 + 字节同形）")


if __name__ == "__main__":
    tests = [
        test_default_stateless_no_persist,
        test_explicit_stateless_does_not_persist,
        test_persistent_type_declared_saves,
        test_resume_sees_history,
        test_ownership_denied,
        test_param_true_type_false_denied,
        test_invalid_subagent_id_soft_fail,
        test_tool_round_messages_paired,
        test_persist_child_uses_tail_page,
        test_session_info_marks_tail_scope_and_compaction_index,
        test_resume_requires_load_window_no_full_fallback,
        test_child_system_spec_persisted_and_resume_gate,
        test_tool_schema_and_session_attr,
        test_format_result_session_attr,
        test_result_envelope_single_source,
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
        print(f"\n有状态子代理测试: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\n有状态子代理测试全部通过 ✅（{len(tests)} 项）")
