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
import re
import sys
import tempfile
import threading
import time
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
from deeparche.orch.session_lock import lease_is_held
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
    assert re.fullmatch(r"sub-[0-9a-f]{12}", result.subagent_id), \
        result.subagent_id
    saved = sm.load_window(result.subagent_id)
    assert saved is not None, "persistent 子代理应落盘"
    # 标题生成失败静默（测试 LLM 无 complete——命名是锦上添花不中断）
    assert saved["meta"].name == "", saved["meta"]
    cp = saved["checkpoint"]
    assert cp["agent_type"] == "subagent" and cp["parent"] == "parent-1", cp
    assert cp["root"] == "parent-1", cp
    assert list(cp["lineage"]) == ["parent-1"], cp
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
    """阶段1：无父身份/所有权授权——管理权威=当前名单成员 + store 租约串行。"""
    work = Path(tempfile.mkdtemp(prefix="sub_owner_"))
    mgr1, sm1 = _make_manager(work, "parent-1", {
        "x": SubAgentConfig(name="x", description="d", persistent=True)})
    r1 = mgr1.run_subagent("任务")
    assert r1.status == "ok"
    # 另一父会话的 manager（同一 sessions 库）——未纳入其当前名单 → 拒绝
    mgr2, _ = _make_manager(work, "parent-2", {
        "x": SubAgentConfig(name="x", description="d", persistent=True)})
    try:
        mgr2.subagent_resume(r1.subagent_id, "续接", persistent=True)
    except ValueError as exc:
        assert "不在当前名单" in str(exc), exc
    else:
        raise AssertionError("未入名单的 id 不应可管理/续接")
    # 纳入当前名单后不再按 parent/root/lineage 拒绝（释放持有租约后正常续接）
    mgr2.add_roster_entry(r1.subagent_id)
    lease = sm1.writer_lease(r1.subagent_id)
    if lease is not None:
        # 正常路径子运行结束 close 已按子 owner 释放；若仍持有则不可无 owner
        # 释放（fail-visible），此处断言泄漏为 0 而不是绕过 owner 表。
        raise AssertionError(f"子运行结束后仍持有租约: {lease}")
    r2 = mgr2.subagent_resume(r1.subagent_id, "续接", persistent=True)
    assert r2.status == "ok", r2.output
    print("✅ 无父所有权拒绝（当前名单权威 + 租约串行）")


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
        writer_owner="test-root-owner",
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

    mgr.add_roster_entry("sub-window")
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


def _tree_bytes(path: Path) -> dict[str, bytes]:
    return {p.relative_to(path).as_posix(): p.read_bytes()
            for p in path.rglob("*") if p.is_file()}


def test_preclaim_busy_quota_and_claim_failure_cleanup():
    """OUT-000875 C1/S2：persistent 续接预占 busy 不耗配额/不写名单/不写目标；
    配额/并发闸拒绝不取 lease；active 前失败按同 owner 释放 claim；
    正常/异常/取消收口后 lease 释放；非持久子代理不取子租约。"""
    work = Path(tempfile.mkdtemp(prefix="sub_preclaim_"))
    mgr, sm = _make_manager(work, "p1", {
        "x": SubAgentConfig(name="x", description="d", persistent=True)})
    r1 = mgr.run_subagent("初次任务")
    assert r1.status == "ok", r1.output
    sid = r1.subagent_id
    assert sm.writer_lease(sid) is None and not lease_is_held(
        sm.sessions_dir, sid), "同步持久子代理结束必须按子 owner 释放租约"

    # ① 同 store 另一活跃 owner 持有目标租约：预占 busy fail-visible
    holder = sm.acquire_writer(sid, "other-active-owner")
    roster_before = json.dumps(mgr._load_roster(), sort_keys=True)
    session_dir = sm.sessions_dir / sid
    files_before = _tree_bytes(session_dir)
    r_busy = mgr.run_subagent("续接被拒", subagent_id=sid, persistent=True)
    assert r_busy.status == "error", r_busy
    assert "session busy" in r_busy.output and "另一个运行实例" in r_busy.output, (
        r_busy.output)
    assert r_busy.subagent_id == "" or r_busy.subagent_id != sid
    assert sid not in mgr._active, "busy 不得注册 active"
    assert json.dumps(mgr._load_roster(), sort_keys=True) == roster_before, (
        "busy 不得递增/保存 total_calls 或写名单状态")
    assert _tree_bytes(session_dir) == files_before, "busy 不得写目标会话"
    sm.release_writer(sid, "other-active-owner")
    r_ok = mgr.run_subagent("续接成功", subagent_id=sid, persistent=True)
    assert r_ok.status == "ok", r_ok.output
    assert sm.writer_lease(sid) is None, "续接结束必须按新子 owner 释放租约"
    assert mgr._load_roster()["entries"][sid]["status"] == "completed"

    # ② 配额闸拒绝在预占之前：不取 lease、不耗 total_calls
    work_q = Path(tempfile.mkdtemp(prefix="sub_quota_"))
    sm_q = FileSessionStore(work_q / "sessions")
    tools_q = ToolRegistry()
    loop_q = AgentLoop(llm=FakeLLM(), context=ContextManager("父"),
                       tools=tools_q)
    mgr_q = SubAgentManager(
        with_assembler(parent_loop=loop_q, parent_registry=tools_q,
                     session_mgr=sm_q, parent_session_id="pq",
                     background_runner=None),
        SubAgentPolicy(configs={
            "x": SubAgentConfig(name="x", description="d", persistent=True)},
            max_total=1))
    rq1 = mgr_q.run_subagent("一次性")
    assert rq1.status == "ok", rq1.output
    sid_q = rq1.subagent_id
    assert sm_q.writer_lease(sid_q) is None
    roster_q_before = json.dumps(mgr_q._load_roster(), sort_keys=True)
    rq_deny = mgr_q.run_subagent("超额续接", subagent_id=sid_q, persistent=True)
    assert rq_deny.status == "denied" and "max_total" in rq_deny.output, rq_deny
    assert sm_q.writer_lease(sid_q) is None, "配额拒绝不得预占 lease"
    assert json.dumps(mgr_q._load_roster(), sort_keys=True) == roster_q_before
    probe = sm_q.acquire_writer(sid_q, "probe-owner")
    assert probe is not None and probe.active
    sm_q.release_writer(sid_q, "probe-owner")

    # ③ active/scope 建立前失败：预占 claim 按同 owner 释放（不占死/不误伤）
    session_dir = sm.sessions_dir / sid
    files_before_fail = _tree_bytes(session_dir)
    def _boom_build(*a, **k):
        raise RuntimeError("probe build failure")

    mgr._phase_build_child = _boom_build
    try:
        try:
            mgr.run_subagent("claim 失败", subagent_id=sid, persistent=True)
        except RuntimeError as exc:
            assert "probe build failure" in str(exc), exc
        else:
            raise AssertionError("build 失败必须可见抛出")
    finally:
        del mgr._phase_build_child
    assert sid not in mgr._active
    assert sm.writer_lease(sid) is None, "预占失败必须按同 owner 释放 claim"
    assert not lease_is_held(sm.sessions_dir, sid)
    assert _tree_bytes(session_dir) == files_before_fail, (
        "active/scope 建立前失败不得写目标会话")
    probe2 = sm.acquire_writer(sid, "recover-owner")
    assert probe2 is not None and probe2.active
    sm.release_writer(sid, "recover-owner")

    # ④ 非持久子代理：不取 child lease
    work3 = Path(tempfile.mkdtemp(prefix="sub_stateless_lease_"))
    sm3 = FileSessionStore(work3 / "sessions")
    tools3 = ToolRegistry()
    loop3 = AgentLoop(llm=FakeLLM(), context=ContextManager("父"),
                      tools=tools3)
    mgr3 = SubAgentManager(
        with_assembler(parent_loop=loop3, parent_registry=tools3,
                     session_mgr=sm3, parent_session_id="p3",
                     background_runner=None),
        SubAgentPolicy(configs={
            "x": SubAgentConfig(name="x", description="d", persistent=False)}))
    acq_calls: list[tuple] = []
    orig_acq = sm3.acquire_writer
    def _rec_acq(s, owner):
        acq_calls.append((s, owner))
        return orig_acq(s, owner)

    sm3.acquire_writer = _rec_acq
    r3 = mgr3.run_subagent("无状态任务")
    assert r3.status == "ok", r3.output
    assert acq_calls == [], f"非持久子代理不得取 child lease: {acq_calls}"
    assert not getattr(r3, "session_id", "")
    if r3.subagent_id:
        assert sm3.writer_lease(r3.subagent_id) is None
    print("✅ 子运行预占 busy/配额闸先于预占/claim 失败同 owner 释放/"
          "非持久零租约")


class GateLLM:
    """阻塞首轮直到 gate 放行；用于真实取消与 active 租约持有观察。"""

    def __init__(self, gate: threading.Event):
        self.gate = gate
        self.entered = threading.Event()

    def stream(self, messages, tools=None, capabilities=None):
        self.entered.set()
        self.gate.wait(timeout=10)
        yield StreamEvent(type="text", delta="部分产出")
        yield StreamEvent(type="done", content="部分产出")


class ErrorLLM:
    """provider 异常（非取消）：stream 抛错，token 未取消须保持 error。"""

    def stream(self, messages, tools=None, capabilities=None):
        yield StreamEvent(type="text", delta="异常前部分")
        raise RuntimeError("provider boom")


def test_cancel_terminal_status_and_roster_monotonic():
    """OUT-000875 B1：取消凭据置 cancelled（非仅 marker）；取消后迟到 ok 不得
    覆写 cancelled 终态；checkpoint 持久 cancelled；重启读取仍 cancelled；
    已取消续跑 _roster_on_start 重置后可重新 completed；provider error 保持 error。"""
    work = Path(tempfile.mkdtemp(prefix="sub_cancel_status_"))
    gate = threading.Event()
    llm = GateLLM(gate)
    mgr, sm = _make_manager(work, "p1", {
        "x": SubAgentConfig(name="x", description="d", persistent=True)}, llm=llm)
    box: list = []
    th = threading.Thread(
        target=lambda: box.append(mgr.run_subagent("取消任务")), daemon=True)
    th.start()
    assert llm.entered.wait(timeout=10), "子代理未进入 LLM 阻塞"
    with mgr._active_lock:
        sid = next(iter(mgr._active))
    assert sm.writer_lease(sid) is not None, "运行中必须持有 child lease"
    with mgr._active_lock:
        child_loop = mgr._active[sid]["loop"]
    child_loop.cancel()
    gate.set()
    th.join(timeout=15)
    assert not th.is_alive(), "取消线程未收口"
    r = box[0]
    assert r.status == "cancelled", (r.status, r.output)
    assert sm.writer_lease(sid) is None, "取消收口必须按子 owner 释放租约"
    assert not lease_is_held(sm.sessions_dir, sid)
    entry = mgr._load_roster()["entries"][sid]
    assert entry["status"] == "cancelled", entry
    saved = sm.load_window(sid)
    assert saved is not None
    assert saved["checkpoint"].get("status") == "cancelled", saved["checkpoint"]

    # 迟到 ok 不覆写 cancelled 终态（仍更新非 status 字段）
    mgr._roster_on_finish(
        sid, SubAgentResult(status="ok", output="迟到成功",
                            subagent_id=sid, depth=0))
    entry = mgr._load_roster()["entries"][sid]
    assert entry["status"] == "cancelled", "迟到 ok 不得覆写 cancelled"
    assert entry["result_summary"], "非 status 字段仍按既有格式更新"
    assert entry["ended_at"] is not None

    # 已取消条目续接重跑：_roster_on_start 重置 running→最终 completed
    r2 = mgr.run_subagent("重跑取消会话", subagent_id=sid, persistent=True)
    assert r2.status == "ok", r2.output
    assert mgr._load_roster()["entries"][sid]["status"] == "completed"
    assert sm.writer_lease(sid) is None
    saved2 = sm.load_window(sid)
    assert saved2["checkpoint"].get("status") != "cancelled"

    # provider error（未取消）：保持 error，不置 cancelled
    work_e = Path(tempfile.mkdtemp(prefix="sub_error_status_"))
    mgr_e, sm_e = _make_manager(work_e, "pe", {
        "x": SubAgentConfig(name="x", description="d", persistent=True)},
        llm=ErrorLLM())
    r_e = mgr_e.run_subagent("异常任务")
    assert r_e.status == "error", (r_e.status, r_e.output)
    assert r_e.subagent_id
    assert mgr_e._load_roster()["entries"][r_e.subagent_id]["status"] == "error"
    assert sm_e.writer_lease(r_e.subagent_id) is None
    print("✅ 取消终态：token→cancelled/checkpoint cancelled/迟到 ok 不覆写/"
          "续跑可重完成/provider error 保持 error")


def test_persistent_id_not_reused_after_delete():
    """删除持久子代理后新 store/新 manager 再创建：不复用旧 id、旧 id 仍 missing。"""
    work = Path(tempfile.mkdtemp(prefix="sub_noreuse_"))
    try:
        mgr1, sm1 = _make_manager(work, "root-delete-1", {
            "x": SubAgentConfig(name="x", description="d", persistent=True)})
        r1 = mgr1.run_subagent("首次任务")
        assert r1.status == "ok", r1.output
        old_sid = r1.subagent_id
        assert re.fullmatch(r"sub-[0-9a-f]{12}", old_sid), old_sid
        assert sm1.load_window(old_sid) is not None
        # 物理删除会话目录（走既有 delete 单路）
        d = mgr1.subagent_delete(old_sid)
        assert d.get("deleted") is True, d
        assert sm1.load_window(old_sid) is None

        # 新 store / 新 manager 同 root 再创建
        mgr2, sm2 = _make_manager(work, "root-delete-1", {
            "x": SubAgentConfig(name="x", description="d", persistent=True)})
        r2 = mgr2.run_subagent("再次任务")
        assert r2.status == "ok", r2.output
        new_sid = r2.subagent_id
        assert re.fullmatch(r"sub-[0-9a-f]{12}", new_sid), new_sid
        assert new_sid != old_sid, f"删除后不得确定性复用旧 id: {old_sid}"
        assert sm2.load_window(old_sid) is None, "旧 id 不得被新子代理占用"
        assert sm2.load_window(new_sid) is not None
        # 旧 id 不在新名单；不能解析到新子代理
        try:
            mgr2.subagent_resume(old_sid, "续接旧")
        except ValueError as exc:
            assert "不在当前名单" in str(exc), exc
        else:
            raise AssertionError("旧 id dangling 不得解析为新子代理")
    finally:
        import shutil
        shutil.rmtree(work, ignore_errors=True)
    print("✅ 删除后新 store/manager 同 root 再创建：新 id≠旧 id、旧 id 仍 missing")


def test_legacy_old_format_id_still_resume_and_manage():
    """旧格式 id（sub-legacy1-1）作为不透明合法 id 继续 list/status/resume/
    remove/delete（零迁移/不重写 id）。"""
    from deeparche.tests.support.context_fixture import write_event_session

    work = Path(tempfile.mkdtemp(prefix="sub_legacy_id_"))
    try:
        mgr, sm = _make_manager(work, "parent-legacy", {
            "x": SubAgentConfig(name="x", description="d", persistent=True)})
        legacy = "sub-legacy1-1"
        write_event_session(
            sm, legacy, "子 system",
            [{"role": "user", "content": "旧历史"}],
            name="旧会话",
            checkpoint={"agent_type": "subagent", "agent": "x",
                        "revert_stack": []})
        mgr.add_roster_entry(legacy, "旧条目")
        assert mgr.subagent_status(legacy)["status"] == "adopted"
        assert legacy in mgr.list_subagents()
        r = mgr.subagent_resume(legacy, "继续旧会话")
        assert r.status == "ok", r.output
        assert r.subagent_id == legacy and r.session_id == legacy, r
        assert re.fullmatch(r"sub-legacy1-1", legacy)
        saved = sm.load_window(legacy)
        assert saved is not None
        cp = saved["checkpoint"]
        assert cp.get("parent") == "parent-legacy", cp
        assert cp.get("root") == "parent-legacy", cp
        # 无迁移：仍只有旧 id 会话目录（未生成新 id 副本）
        session_dirs = {p.name for p in (work / "sessions").iterdir()
                        if p.is_dir() and not p.name.startswith(".")}
        assert session_dirs == {legacy}, session_dirs
        # 状态/会话读取/移除/删除仍按旧 id 管理
        assert mgr.subagent_status(legacy).get("subagent_id") == legacy
        view = mgr.subagent_session(legacy)
        assert view.get("subagent_id") == legacy
        assert "旧历史" in json.dumps(view, ensure_ascii=False), view
        rm = mgr.subagent_remove(legacy)
        assert rm.get("removed") is True and rm.get("subagent_id") == legacy
        assert legacy not in mgr.list_subagents()
        mgr.add_roster_entry(legacy, "旧条目")
        dl = mgr.subagent_delete(legacy)
        assert dl.get("deleted") is True, dl
        assert sm.load_window(legacy) is None
        assert not (work / "sessions" / legacy).exists()
    finally:
        import shutil
        shutil.rmtree(work, ignore_errors=True)
    print("✅ 旧格式 id 不透明合法：resume/status/list/remove 正常、不迁移不重写")


def test_r2_child_start_meta_failure_crash_resume_and_guard():
    """R2：启动最小 meta/index（失败/崩溃不伪造 completed；恢复/配额闸）。"""
    from dataclasses import replace as _replace
    from deeparche.orch.event_journal import load_events

    class _Sink:
        def __init__(self) -> None:
            self.registered: list = []
            self.unregistered: list = []

        def register(self, feed, *, work_dir, owner="subagent"):
            self.registered.append((feed, work_dir, owner))
            return True

        def unregister(self, feed):
            self.unregistered.append(feed)
            return True

    work = Path(tempfile.mkdtemp(prefix="sub_r2_meta_"))
    try:
        # ① crash：收尾写索引时进程中止（SystemExit 模拟）→ 保留 running
        class _CrashStore(FileSessionStore):
            crash = True

            def save_index(self, sid, **kw):
                cp = kw.get("checkpoint") or {}
                if self.crash and cp.get("status") != "running":
                    raise SystemExit("simulated-crash")
                return super().save_index(sid, **kw)

        sm_crash = _CrashStore(sessions_dir=work / "sessions")
        mgr, _ = _make_manager(work, "parent-r2", {
            "x": SubAgentConfig(name="x", description="d", persistent=True)})
        sink = _Sink()
        mgr._deps = _replace(
            mgr._deps, session_mgr=sm_crash, live_feed_sink=sink,
            work_dir=str(work))
        try:
            mgr.run_subagent("崩溃任务")
        except SystemExit as exc:
            assert "simulated-crash" in str(exc)
        else:
            raise AssertionError("模拟崩溃必须中止收尾")
        assert len(sink.registered) == 1, sink.registered
        feed, feed_work, owner = sink.registered[0]
        assert owner == "subagent" and feed_work
        sid = str(feed.session_id)
        assert feed.closed is True and sink.unregistered == [feed]
        assert sid not in mgr._active
        assert not lease_is_held(sm_crash.sessions_dir, sid)
        saved = sm_crash.load_window(sid)
        assert saved is not None, "crash 后启动最小 meta/index 应可解析"
        cp = saved["checkpoint"]
        assert cp.get("status") == "running", cp
        assert cp.get("status") not in ("ok", "completed")
        assert cp.get("parent") == "parent-r2", cp
        assert cp.get("root") == "parent-r2", cp
        assert list(cp.get("lineage") or []) == ["parent-r2"], cp
        assert saved.get("system_spec") is not None
        evs, _h = load_events(sm_crash.sessions_dir, sid)
        assert evs and evs[0].get("seq") == 1, evs[:2]
        assert evs[0].get("kind") == "sys_subagent_start", evs[0]
        # 恢复：关闭 crash 开关后续接同 sid 完成 → 真实 ok
        sm_crash.crash = False
        r2 = mgr.run_subagent("恢复任务", subagent_id=sid, persistent=True)
        assert r2.status == "ok", r2.output
        saved2 = sm_crash.load_window(sid)
        assert saved2["checkpoint"].get("status") == "ok"
        assert len(sink.registered) == 2 and len(sink.unregistered) == 2
        evs2, _h = load_events(sm_crash.sessions_dir, sid)
        starts = [e for e in evs2 if e.get("kind") == "sys_subagent_start"]
        assert len(starts) >= 2, starts
        assert any(
            (e.get("payload") or {}).get("mode") == "resume"
            for e in starts), starts
        assert any(
            e.get("kind") == "turn"
            and ((e.get("payload") or {}).get("turn") or {}).get("role")
            == "user"
            for e in evs2)

        # ② 失败（provider error）真实 error 终态，不伪造 completed/ok
        work_e = Path(tempfile.mkdtemp(prefix="sub_r2_error_"))
        try:
            mgr_e, sm_e = _make_manager(work_e, "parent-r2e", {
                "x": SubAgentConfig(name="x", description="d",
                                    persistent=True)}, llm=ErrorLLM())
            sink_e = _Sink()
            mgr_e._deps = _replace(
                mgr_e._deps, live_feed_sink=sink_e, work_dir=str(work_e))
            r_e = mgr_e.run_subagent("异常任务")
            assert r_e.status == "error", (r_e.status, r_e.output)
            sid_e = str(r_e.subagent_id)
            saved_e = sm_e.load_window(sid_e)
            assert saved_e is not None
            assert saved_e["checkpoint"].get("status") == "error"
            assert saved_e["checkpoint"].get("status") not in ("ok", "completed")
            assert len(sink_e.registered) == 1
            assert sink_e.registered[0][0].closed is True
            assert sink_e.unregistered == [sink_e.registered[0][0]]
            evs_e, _h = load_events(sm_e.sessions_dir, sid_e)
            assert evs_e and evs_e[0].get("kind") == "sys_subagent_start"
        finally:
            import shutil
            shutil.rmtree(work_e, ignore_errors=True)

        # ③ 配额闸拒绝不产生假活跃会话/额外 feed 注册
        work_q = Path(tempfile.mkdtemp(prefix="sub_r2_quota_"))
        try:
            mgr_q, sm_q = _make_manager(work_q, "parent-r2q", {
                "x": SubAgentConfig(name="x", description="d",
                                    persistent=True)})
            sink_q = _Sink()
            mgr_q._deps = _replace(
                mgr_q._deps, live_feed_sink=sink_q, work_dir=str(work_q))
            mgr_q._policy = _replace(mgr_q._policy, max_total=1)
            r_ok = mgr_q.run_subagent("第一次")
            assert r_ok.status == "ok", r_ok.output
            r_deny = mgr_q.run_subagent("第二次")
            assert r_deny.status == "denied", r_deny.output
            assert len(sm_q.list_sessions()) == 1
            assert len(sink_q.registered) == 1
            assert len(sink_q.unregistered) == 1
            assert r_ok.subagent_id in {m.session_id
                                        for m in sm_q.list_sessions()}
            # 无状态（persistent=False）路径同样启动即注册/结束注销 live feed，
            # 但不落盘（无假会话/无额外 meta）
            mgr_q._policy = _replace(mgr_q._policy, max_total=0)
            r_free = mgr_q.run_subagent("无状态", "x", persistent=False)
            assert r_free.status == "ok", r_free.output
            assert len(sm_q.list_sessions()) == 1
            assert len(sink_q.registered) == 2
            assert len(sink_q.unregistered) == 2
            assert all(f.closed for f, _wd, _o in sink_q.registered)
        finally:
            import shutil
            shutil.rmtree(work_q, ignore_errors=True)
    finally:
        import shutil
        shutil.rmtree(work, ignore_errors=True)
    print("✅ R2 child 启动最小 meta/index：crash 保留 running 不伪造 completed/"
          "恢复续接 ok/失败 error/配额拒绝无假活跃会话与额外 feed")


def _t2_wait(pred, timeout=5.0, interval=0.02):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(interval)
    return False


def _t2_run_capture(mgr, task, box):
    try:
        box["result"] = mgr.run_subagent(task)
    except Exception as exc:                          # noqa: BLE001
        box["exc"] = exc


class _T2CaptureSink:
    """T2 child live feed 捕获：注册即订阅并异步 drain（保留完整顺序）。"""

    def __init__(self):
        self.registered = []
        self.unregistered = []
        self.events_by_sid = {}
        self._threads = []

    def register(self, feed, *, work_dir, owner="subagent"):
        self.registered.append((feed, work_dir, owner))
        sid = str(feed.session_id)
        bucket = []
        self.events_by_sid[sid] = bucket
        sub = feed.subscribe(after_live_seq=0)

        def _drain(sub_ref=sub, bucket_ref=bucket):
            while True:
                ev = sub_ref.next_event()
                if ev is None:
                    break
                bucket_ref.append(ev)

        th = threading.Thread(target=_drain, daemon=True)
        self._threads.append(th)
        th.start()
        return True

    def unregister(self, feed):
        self.unregistered.append(feed)
        return True

    def wait_drained(self, timeout=5.0):
        for th in self._threads:
            th.join(timeout=timeout)
            assert not th.is_alive(), "live feed drain 线程未收敛"


def _t2_turn_payloads(events):
    return [dict(e.payload) for e in events
            if e.ephemeral and e.kind == "turn_status"]


def _t2_assert_monotonic(events, expected_states):
    payloads = _t2_turn_payloads(events)
    states = [p.get("state") for p in payloads]
    assert states == list(expected_states), (states, payloads)
    settled = [p for p in payloads if p.get("state") == "settled"]
    assert len(settled) == 1, payloads
    rank = {"running": 0, "retiring": 1, "settled": 2}
    ranks = [rank[s] for s in states]
    assert ranks == sorted(ranks), states
    assert states.count("running") <= 1 and states.count("retiring") <= 1
    return settled[0]


def test_t2_settled_once_normal_error_and_persist_order():
    """2.2：正常/未取消异常 settled 恰好一次且与 durable/roster/result 一致；
    settled 在持久化完成之后才发布（持久化阻塞窗口内不可见）。"""
    from dataclasses import replace

    work = Path(tempfile.mkdtemp(prefix="sub_t2_norm_"))
    mgr, sm = _make_manager(work, "p-norm", {
        "x": SubAgentConfig(name="x", description="d", persistent=True)})
    sink = _T2CaptureSink()
    mgr._deps = replace(mgr._deps, live_feed_sink=sink)
    r = mgr.run_subagent("正常任务")
    assert r.status == "ok", r.output
    sink.wait_drained()
    settled = _t2_assert_monotonic(
        sink.events_by_sid[str(r.subagent_id)], ("running", "settled"))
    assert settled["status"] == "ok" and settled["cancelled"] is False
    assert sm.load_window(r.subagent_id)["checkpoint"].get("status") == "ok"
    assert mgr._load_roster()["entries"][r.subagent_id]["status"] == "completed"

    work_e = Path(tempfile.mkdtemp(prefix="sub_t2_err_"))
    mgr_e, sm_e = _make_manager(work_e, "p-err", {
        "x": SubAgentConfig(name="x", description="d", persistent=True)},
        llm=ErrorLLM())
    sink_e = _T2CaptureSink()
    mgr_e._deps = replace(mgr_e._deps, live_feed_sink=sink_e)
    r_e = mgr_e.run_subagent("异常任务")
    assert r_e.status == "error", (r_e.status, r_e.output)
    sink_e.wait_drained()
    settled_e = _t2_assert_monotonic(
        sink_e.events_by_sid[str(r_e.subagent_id)], ("running", "settled"))
    assert settled_e["status"] == "error"
    assert settled_e["cancelled"] is False
    assert sm_e.load_window(r_e.subagent_id)["checkpoint"].get("status") == "error"
    assert mgr_e._load_roster()["entries"][r_e.subagent_id]["status"] == "error"

    work_p = Path(tempfile.mkdtemp(prefix="sub_t2_order_"))
    mgr_p, sm_p = _make_manager(work_p, "p-order", {
        "x": SubAgentConfig(name="x", description="d", persistent=True)})
    sink_p = _T2CaptureSink()
    mgr_p._deps = replace(mgr_p._deps, live_feed_sink=sink_p)
    entered = threading.Event()
    release = threading.Event()
    orig_persist = mgr_p._persist_child_session

    def _blocked_persist(loaded, subagent_id, task, result, sub_loop,
                         system, cfg, do_persist, label=None):
        entered.set()
        assert release.wait(timeout=5.0), "test gate 未释放"
        return orig_persist(loaded, subagent_id, task, result, sub_loop,
                            system, cfg, do_persist, label=label)

    mgr_p._persist_child_session = _blocked_persist
    box = {}
    th = threading.Thread(
        target=lambda: _t2_run_capture(mgr_p, "顺序任务", box), daemon=True)
    th.start()
    assert entered.wait(timeout=5.0), "未进入持久化阶段"
    with mgr_p._active_lock:
        sid_p = next(iter(mgr_p._active))
    assert _t2_wait(lambda: any(
        e.ephemeral and e.kind == "turn_status"
        and e.payload.get("state") == "running"
        for e in list(sink_p.events_by_sid.get(sid_p, [])))), "running 未发布"
    assert not any(
        e.ephemeral and e.kind == "turn_status"
        and e.payload.get("state") == "settled"
        for e in list(sink_p.events_by_sid.get(sid_p, []))), \
        "持久化完成前不得提前发布 settled"
    release.set()
    th.join(timeout=15.0)
    assert not th.is_alive()
    assert "exc" not in box and box["result"].status == "ok", box
    sink_p.wait_drained()
    settled_p = _t2_assert_monotonic(
        sink_p.events_by_sid[sid_p], ("running", "settled"))
    assert settled_p["status"] == "ok"
    assert sm_p.load_window(sid_p)["checkpoint"].get("status") == "ok"
    assert mgr_p._load_roster()["entries"][sid_p]["status"] == "completed"
    print("✅ 2.2 正常/异常 settled 恰好一次 + 持久化完成后才发 settled")


def test_t2_persist_failure_and_roster_exception_terminal_consistency():
    """2.2：持久化失败/roster 异常下唯一 settled 使用最终终态；已持久化 ok
    不被 error/cancelled 覆盖；result/roster/durable/live 口径一致。"""
    from dataclasses import replace

    work = Path(tempfile.mkdtemp(prefix="sub_t2_pfail_"))
    mgr, sm = _make_manager(work, "p-pfail", {
        "x": SubAgentConfig(name="x", description="d", persistent=True)})
    sink = _T2CaptureSink()
    mgr._deps = replace(mgr._deps, live_feed_sink=sink)
    box = {}

    def _boom_persist(loaded, subagent_id, task, result, sub_loop,
                      system, cfg, do_persist, label=None):
        box["sid"] = subagent_id
        box["result"] = result
        raise RuntimeError("persist-boom")

    mgr._persist_child_session = _boom_persist
    try:
        mgr.run_subagent("持久失败")
    except RuntimeError as exc:
        assert "persist-boom" in str(exc)
    else:
        raise AssertionError("持久化失败应抛出")
    sid = box["sid"]
    assert box["result"].status == "error", box["result"]
    sink.wait_drained()
    settled = _t2_assert_monotonic(
        sink.events_by_sid[sid], ("running", "settled"))
    assert settled["status"] == "error" and settled["cancelled"] is False
    assert sm.load_window(sid)["checkpoint"].get("status") == "error"
    assert mgr._load_roster()["entries"][sid]["status"] == "error"

    work_r = Path(tempfile.mkdtemp(prefix="sub_t2_rexc_"))
    mgr_r, sm_r = _make_manager(work_r, "p-rexc", {
        "x": SubAgentConfig(name="x", description="d", persistent=True)})
    sink_r = _T2CaptureSink()
    mgr_r._deps = replace(mgr_r._deps, live_feed_sink=sink_r)
    orig_finish = mgr_r._roster_on_finish
    calls = {"n": 0}
    box_r = {}

    def _flaky_finish(sid_arg, result_arg, *, label=None, progress=None):
        calls["n"] += 1
        box_r["sid"] = sid_arg
        box_r["result"] = result_arg
        if calls["n"] == 1:
            raise RuntimeError("roster-boom")
        return orig_finish(sid_arg, result_arg, label=label,
                           progress=progress)

    mgr_r._roster_on_finish = _flaky_finish
    try:
        mgr_r.run_subagent("roster异常")
    except RuntimeError as exc:
        assert "roster-boom" in str(exc)
    else:
        raise AssertionError("roster 异常应抛出")
    sid_r = box_r["sid"]
    assert box_r["result"].status == "ok", box_r["result"]
    assert calls["n"] == 2, calls
    sink_r.wait_drained()
    settled_r = _t2_assert_monotonic(
        sink_r.events_by_sid[sid_r], ("running", "settled"))
    assert settled_r["status"] == "ok" and settled_r["cancelled"] is False
    assert sm_r.load_window(sid_r)["checkpoint"].get("status") == "ok"
    assert mgr_r._load_roster()["entries"][sid_r]["status"] == "completed"
    print("✅ 2.2 持久化失败/roster 异常：终态同态、不覆盖已持久化 ok、"
          "settled 唯一")


def test_t2_cancel_exception_persistent_and_nonpersistent():
    """2.2：取消后异常（持久/非持久）live settled cancelled 与 durable/
    roster/result 同态，不误报 error/ok/completed。"""
    from dataclasses import replace

    gate = threading.Event()
    llm = GateLLM(gate)
    work = Path(tempfile.mkdtemp(prefix="sub_t2_cexc_p_"))
    mgr, sm = _make_manager(work, "p-cexc", {
        "x": SubAgentConfig(name="x", description="d", persistent=True)},
        llm=llm)
    sink = _T2CaptureSink()
    mgr._deps = replace(mgr._deps, live_feed_sink=sink)
    box = {}

    def _boom_persist(loaded, subagent_id, task, result, sub_loop,
                      system, cfg, do_persist, label=None):
        box["sid"] = subagent_id
        box["result"] = result
        raise RuntimeError("persist-after-cancel")

    mgr._persist_child_session = _boom_persist
    th = threading.Thread(
        target=lambda: _t2_run_capture(mgr, "取消后异常", box), daemon=True)
    th.start()
    assert llm.entered.wait(timeout=10.0), "子代理未进入 LLM"
    with mgr._active_lock:
        sid = next(iter(mgr._active))
    assert mgr.cancel_subagent(sid) is True
    assert _t2_wait(lambda: any(
        e.ephemeral and e.kind == "turn_status"
        and e.payload.get("state") == "retiring"
        for e in list(sink.events_by_sid.get(sid, [])))), "retiring 未发布"
    gate.set()
    th.join(timeout=15.0)
    assert not th.is_alive()
    assert "exc" in box and "persist-after-cancel" in str(box["exc"])
    assert box["result"].status == "cancelled", box["result"]
    sink.wait_drained()
    settled = _t2_assert_monotonic(
        sink.events_by_sid[sid], ("running", "retiring", "settled"))
    assert settled["status"] == "cancelled" and settled["cancelled"] is True
    assert sm.load_window(sid)["checkpoint"].get("status") == "cancelled"
    assert mgr._load_roster()["entries"][sid]["status"] == "cancelled"

    # 非持久：取消后异常同样 cancelled（无 durable/roster 落盘）
    gate_n = threading.Event()
    llm_n = GateLLM(gate_n)
    work_n = Path(tempfile.mkdtemp(prefix="sub_t2_cexc_n_"))
    mgr_n, sm_n = _make_manager(work_n, "p-cexcn", {
        "x": SubAgentConfig(name="x", description="d", persistent=False)},
        llm=llm_n)
    sink_n = _T2CaptureSink()
    mgr_n._deps = replace(mgr_n._deps, live_feed_sink=sink_n)
    box_n = {}

    def _boom_persist_n(loaded, subagent_id, task, result, sub_loop,
                        system, cfg, do_persist, label=None):
        box_n["sid"] = subagent_id
        box_n["result"] = result
        raise RuntimeError("persist-after-cancel-n")

    mgr_n._persist_child_session = _boom_persist_n
    th_n = threading.Thread(
        target=lambda: _t2_run_capture(mgr_n, "非持久取消异常", box_n),
        daemon=True)
    th_n.start()
    assert llm_n.entered.wait(timeout=10.0), "非持久子代理未进入 LLM"
    with mgr_n._active_lock:
        sid_n = next(iter(mgr_n._active))
    assert mgr_n.cancel_subagent(sid_n) is True
    gate_n.set()
    th_n.join(timeout=15.0)
    assert not th_n.is_alive()
    assert "exc" in box_n
    assert box_n["result"].status == "cancelled", box_n["result"]
    sink_n.wait_drained()
    settled_n = _t2_assert_monotonic(
        sink_n.events_by_sid[sid_n], ("running", "retiring", "settled"))
    assert settled_n["status"] == "cancelled"
    assert settled_n["cancelled"] is True
    assert sm_n.load_window(sid_n) is None
    assert sid_n not in mgr_n._load_roster()["entries"]
    print("✅ 2.2 取消后异常（持久/非持久）：live/durable/roster/result "
          "均为 cancelled 且 settled 唯一")


def test_t2_nonpersistent_cancel_path_and_result_consistent():
    """2.2：非持久正常取消路径按 result.status/取消凭据发唯一 settled。"""
    from dataclasses import replace

    gate = threading.Event()
    llm = GateLLM(gate)
    work = Path(tempfile.mkdtemp(prefix="sub_t2_np_"))
    mgr, sm = _make_manager(work, "p-np", {
        "x": SubAgentConfig(name="x", description="d", persistent=False)},
        llm=llm)
    sink = _T2CaptureSink()
    mgr._deps = replace(mgr._deps, live_feed_sink=sink)
    box = {}
    th = threading.Thread(
        target=lambda: _t2_run_capture(mgr, "非持久取消", box), daemon=True)
    th.start()
    assert llm.entered.wait(timeout=10.0), "子代理未进入 LLM"
    with mgr._active_lock:
        sid = next(iter(mgr._active))
    assert mgr.cancel_subagent(sid) is True
    gate.set()
    th.join(timeout=15.0)
    assert not th.is_alive()
    assert "exc" not in box
    result = box["result"]
    assert result.status == "cancelled", result
    sink.wait_drained()
    settled = _t2_assert_monotonic(
        sink.events_by_sid[sid], ("running", "retiring", "settled"))
    assert settled["status"] == "cancelled" and settled["cancelled"] is True
    assert sm.load_window(sid) is None
    assert sid not in mgr._load_roster()["entries"]
    print("✅ 2.2 非持久取消：result/live 均 cancelled、settled 唯一、无落盘")


def test_t2_pre_cancel_and_active_before_drive_window_monotonic():
    """2.3：预取消（未发 running 直入 retiring→settled）与 active 登记后、
    _drive 发 running 前取消窗口（无 retiring→running）；重复取消/cancel_all/
    cancel_subagent 不倒退/不重复退休。"""
    from dataclasses import replace
    from deeparche.core.background import BackgroundRunner

    # A. 预取消：取消回调早于 active/loop 登记（_cancelled_sids 保凭据）
    work = Path(tempfile.mkdtemp(prefix="sub_t2_pre_"))
    mgr, sm = _make_manager(work, "p-pre", {
        "x": SubAgentConfig(name="x", description="d", persistent=True)})
    sink = _T2CaptureSink()
    runner = BackgroundRunner()
    mgr._deps = replace(mgr._deps, live_feed_sink=sink,
                        background_runner=runner)
    build_entered = threading.Event()
    build_release = threading.Event()
    orig_build = mgr._phase_build_child

    def _blocked_build(*args, **kwargs):
        build_entered.set()
        assert build_release.wait(timeout=5.0), "build gate 未释放"
        return orig_build(*args, **kwargs)

    mgr._phase_build_child = _blocked_build
    tid = mgr.run_subagent_background("预取消", "x", persistent=True)
    assert build_entered.wait(timeout=5.0), "未进入 build 窗口"
    assert mgr.cancel_background(tid) is True
    build_release.set()
    assert _t2_wait(lambda: not mgr.list_active()
                    and len(sink.registered) == 1
                    and len(sink.unregistered) == 1
                    and sink.registered[0][0].closed, timeout=10.0), \
        "预取消子代理未收口"
    sink.wait_drained()
    sid_pre = next(iter(sink.events_by_sid))
    settled_pre = _t2_assert_monotonic(
        sink.events_by_sid[sid_pre], ("retiring", "settled"))
    assert settled_pre["status"] == "cancelled"
    assert settled_pre["cancelled"] is True
    assert sm.load_window(sid_pre)["checkpoint"].get("status") == "cancelled"
    assert mgr._load_roster()["entries"][sid_pre]["status"] == "cancelled"

    # B. active 已登记、_drive 尚未发 running 时取消 → 只 retiring→settled
    work_w = Path(tempfile.mkdtemp(prefix="sub_t2_win_"))
    mgr_w, sm_w = _make_manager(work_w, "p-window", {
        "x": SubAgentConfig(name="x", description="d", persistent=True)})
    sink_w = _T2CaptureSink()
    runner_w = BackgroundRunner()
    mgr_w._deps = replace(mgr_w._deps, live_feed_sink=sink_w,
                          background_runner=runner_w)
    drive_entered = threading.Event()
    drive_release = threading.Event()
    orig_drive = mgr_w._drive

    def _blocked_drive(subagent_id, task, confirm_handler,
                       allow_pending=False, msgs=None):
        drive_entered.set()
        assert drive_release.wait(timeout=5.0), "drive gate 未释放"
        return orig_drive(subagent_id, task, confirm_handler,
                          allow_pending, msgs=msgs)

    mgr_w._drive = _blocked_drive
    tid_w = mgr_w.run_subagent_background("窗口任务", "x", persistent=True)
    assert drive_entered.wait(timeout=10.0), "未到达 _drive 入口窗口"
    with mgr_w._active_lock:
        sid_w = next(iter(mgr_w._active))
    assert not any(e.ephemeral and e.kind == "turn_status"
                   and e.payload.get("state") == "running"
                   for e in list(sink_w.events_by_sid.get(sid_w, [])))
    assert mgr_w.cancel_subagent(sid_w) is True  # None→retiring（预取消直入）
    assert mgr_w.cancel_subagent(sid_w) is True  # 重复取消：不重复退休/倒退
    assert mgr_w.cancel_all_subagents() >= 1      # cancel_all：同上
    assert _t2_wait(lambda: any(
        e.ephemeral and e.kind == "turn_status"
        and e.payload.get("state") == "retiring"
        for e in list(sink_w.events_by_sid.get(sid_w, [])))), "retiring 未发布"
    drive_release.set()
    assert _t2_wait(lambda: runner_w.get(tid_w).status != "running"
                    and not mgr_w.list_active(), timeout=10.0), \
        "窗口取消后子代理未收口"
    sink_w.wait_drained()
    settled_w = _t2_assert_monotonic(
        sink_w.events_by_sid[sid_w], ("retiring", "settled"))
    assert settled_w["status"] == "cancelled"
    assert settled_w["cancelled"] is True
    assert sm_w.load_window(sid_w)["checkpoint"].get("status") == "cancelled"
    assert mgr_w._load_roster()["entries"][sid_w]["status"] == "cancelled"

    # C. 运行中后台取消 + cancel_subagent/cancel_all/重复取消：单 retiring/settled
    gate_c = threading.Event()
    llm_c = GateLLM(gate_c)
    work_c = Path(tempfile.mkdtemp(prefix="sub_t2_dup_"))
    mgr_c, sm_c = _make_manager(work_c, "p-dup", {
        "x": SubAgentConfig(name="x", description="d", persistent=True)},
        llm=llm_c)
    sink_c = _T2CaptureSink()
    runner_c = BackgroundRunner()
    mgr_c._deps = replace(mgr_c._deps, live_feed_sink=sink_c,
                          background_runner=runner_c)
    tid_c = mgr_c.run_subagent_background("取消重复", "x", persistent=True)
    assert llm_c.entered.wait(timeout=10.0), "子代理未进入 LLM"
    with mgr_c._active_lock:
        sid_c = next(iter(mgr_c._active))
    assert _t2_wait(lambda: any(
        e.ephemeral and e.kind == "turn_status"
        and e.payload.get("state") == "running"
        for e in list(sink_c.events_by_sid.get(sid_c, [])))), "running 未发布"
    assert mgr_c.cancel_background(tid_c) is True
    assert mgr_c.cancel_subagent(sid_c) is True
    assert mgr_c.cancel_subagent(sid_c) is True
    assert mgr_c.cancel_all_subagents() >= 1
    gate_c.set()
    assert _t2_wait(lambda: not mgr_c.list_active(), timeout=10.0), \
        "重复取消后子代理未收口"
    sink_c.wait_drained()
    settled_c = _t2_assert_monotonic(
        sink_c.events_by_sid[sid_c], ("running", "retiring", "settled"))
    assert settled_c["status"] == "cancelled"
    assert settled_c["cancelled"] is True
    assert sm_c.load_window(sid_c)["checkpoint"].get("status") == "cancelled"
    assert mgr_c._load_roster()["entries"][sid_c]["status"] == "cancelled"
    print("✅ 2.3 预取消 retiring→settled / active→drive 窗口无退还 / "
          "重复取消/cancel_all/cancel_subagent 不重复退休")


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
        test_preclaim_busy_quota_and_claim_failure_cleanup,
        test_cancel_terminal_status_and_roster_monotonic,
        test_persistent_id_not_reused_after_delete,
        test_legacy_old_format_id_still_resume_and_manage,
        test_r2_child_start_meta_failure_crash_resume_and_guard,
        test_t2_settled_once_normal_error_and_persist_order,
        test_t2_persist_failure_and_roster_exception_terminal_consistency,
        test_t2_cancel_exception_persistent_and_nonpersistent,
        test_t2_nonpersistent_cancel_path_and_result_consistent,
        test_t2_pre_cancel_and_active_before_drive_window_monotonic,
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
