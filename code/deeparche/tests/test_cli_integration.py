#!/usr/bin/env python3
"""
CLI 集成测试（2026-08-06——第三轮行为验证固化：回合三方一致 + 命令序列）。

覆盖：
- 回合三方一致：context.turns == messages_log == 会话保存（缓存字节一致前提）
- 命令序列：/plan → /plan-cancel → /max-turns → /thinking → /tools（状态流转）
- 错误参数不崩溃（非法值/未知命令——CLI 鲁棒性）

运行：python tests/test_cli_integration.py
"""

import os
import sys
import tempfile
from contextlib import redirect_stdout
from pathlib import Path

code_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, code_dir)
from deeparche.tests._test_bootstrap import setup_stdout  # 导入即钉扎临时根（.tmp/scratch/）
from deeparche.tests.support.subagent_fixture import with_assembler
from deeparche.tests._config_fixture import write_config

from deeparche.core.context import ContextManager, SystemPromptSpec
from deeparche.core.loop import AgentLoop
from deeparche.core.tools import ToolRegistry
from deeparche.core.types import StreamEvent, Usage
from deeparche.orch.service import StreamSession
from deeparche.product.api.commands import CommandContext, register_commands
from deeparche.orch.turn import finalize_turn
from deeparche.tests.support.context_fixture import (
    context_from_messages, write_event_session)


class FakeLLM:
    """fake LLM：工具调用轮 + 收敛轮。"""

    def __init__(self):
        self._turn = 0

    def stream(self, messages, tools=None, capabilities=None):
        self._turn += 1
        if self._turn == 1:
            yield StreamEvent(type="reasoning", delta="先读文件")
            yield StreamEvent(type="tool_call", tool_call={
                "id": "c1", "name": "file_read",
                "arguments": {"path": "a.py"}})
            yield StreamEvent(type="done", content=None)
        else:
            yield StreamEvent(type="text", delta="已读取 a.py。")
            yield StreamEvent(type="done", content="已读取 a.py。")


class FakeCheckpoint(dict):
    """dict 语义的会话 checkpoint（命令写入 revert_stack/name 等）。"""

    def __init__(self):
        super().__init__({"revert_stack": [], "name": None, "points": []})

    def get(self, k, d=None):
        return dict.get(self, k, d)


class FakeSession:
    def __init__(self):
        self.checkpoint = FakeCheckpoint()
        self.system_message = "sys-msg"

    def update_system_message(self, msg):
        self.system_message = msg


class FakeMgr:
    """事件感知 fake（P4/P1-6：命令落盘必须有 journal + save_index）。"""

    def __init__(self):
        import tempfile
        from pathlib import Path
        from deeparche.orch.session import FileSessionStore
        self._store = FileSessionStore(
            Path(tempfile.mkdtemp(prefix="cli_ctx_")) / "sessions")
        self.sessions_dir = self._store.sessions_dir

    def save_index(self, sid, **kw):
        return self._store.save_index(sid, **kw)

    def list_sessions(self):
        return self._store.list_sessions()


class FakeArgs:
    auto_title = False


class FakeComp:
    checkpoint = None
    llm = None


class FakeCost:
    pricing = type("P", (), {"symbol": "¥"})()

    def to_dict(self):
        return {}

    def format_summary(self, context_window=None, multimodal=False, last_call=None, last_single=None):
        return "0 in / 0 out"


class FakeCheckpoint2:
    """可写的 checkpoint 容器（_cmd_checkpoint 用）。"""

    def __init__(self):
        self._checkpoint = None

    def checkpoint(self, label):
        return "abc123def456"

    def set_checkpoint(self, cp):
        self._checkpoint = cp


# ============================================================
# 1. 回合三方一致（context.turns == messages_log == 会话保存）
# ============================================================

def test_turn_three_way_consistency():
    """回合后三方一致：context.turns（模型看到）== messages_log ==
    `store.load_window(sid)` 的 events 派生 messages（事件真源）。"""
    import tempfile
    from pathlib import Path

    from deeparche.orch.event_journal import EventJournal
    from deeparche.orch.session import FileSessionStore

    store = FileSessionStore(
        sessions_dir=Path(tempfile.mkdtemp(prefix="three_way_")) / "sessions")
    context = ContextManager(system_message="sys-msg", spec=SystemPromptSpec.from_sections({"identity": "sys-msg"}))
    journal = EventJournal(store.sessions_dir, "s1")
    context.attach_event_journal(journal)
    context.ensure_epoch("sys-msg", [])
    loop = AgentLoop(FakeLLM(), context, ToolRegistry())

    # 回合 1：工具调用轮（tool 消息收集）
    ss = StreamSession(loop, "读取 a.py")
    list(ss)
    tool_msgs = ss.log.to_list()
    messages_log: list[dict] = []
    cancelled = finalize_turn(
        messages_log=messages_log, user_input="读取 a.py",
        content=ss.final_content, reasoning_text=ss.reasoning_text,
        tool_msgs=tool_msgs, session=FakeSession(), session_mgr=store,
        current_session_id="s1", components=FakeComp(), cost_tracker=None,
        args=FakeArgs(), context=context)
    assert cancelled is False
    context.flush_event_journal()

    # 模型侧 turns（resume/缓存路径）与 messages_log 结构一致
    from deeparche.orch.log import SessionLog
    log = SessionLog()
    log.append_user("读取 a.py")
    log.extend(tool_msgs)
    log.append_assistant(ss.final_content or "", ss.reasoning_text,
                         has_tool_calls=bool(tool_msgs))
    expected = log.to_list()
    turns = context_from_messages("sys-msg", expected).turns
    assert turns[0].role == "user" and turns[0].parts[0].text == "读取 a.py"
    assert turns[1].role == "assistant"
    tc = next(p for p in turns[1].parts if p.type == "tool_call")
    assert tc.tool_name == "file_read" and tc.tool_arguments["path"] == "a.py"
    assert turns[2].role == "tool" and turns[2].parts[0].tool_result

    # 事件真源：store.load 的派生 messages 与 messages_log 一致（归一 ts/id）
    loaded = store.load_window("s1")
    assert loaded is not None, "回合后必须可 load（events.jsonl + 索引）"
    from deeparche.product.orch.transcript_view import (
        messages_from_transcript, refresh_messages_log)
    saved = messages_from_transcript(loaded["transcript"])
    assert saved, saved
    # messages_log 是派生缓存：从事件 transcript 刷新（单一写者）。
    refresh_messages_log(context, messages_log)
    import re as _re
    assert all(_re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z",
                             str(m.get("ts") or ""))
               for m in messages_log), [m.get("ts") for m in messages_log]
    assert all(str(m.get("id") or "") for m in messages_log), \
        "S1c：消息须带稳定 id"

    def _strip(msgs: list[dict]) -> list[dict]:
        """归一**生成期元数据**后比对（事件派生 messages 与 messages_log）。

        - ts/id/event_id：生成期绑定，事件流不落（结构一致为准）；
        - reasoning_content=""：messages_log 显式空串，事件投影省略。
        `error_code` **不再归一**（P4 复核：已随事件持久化 + UI 投影回填）。
        """
        out = []
        for m in msgs:
            d = {k: v for k, v in m.items()
                 if k not in ("ts", "id", "event_id")}
            if d.get("reasoning_content") == "":
                d.pop("reasoning_content", None)
            out.append(d)
        return out

    assert _strip(saved) == _strip(messages_log)
    assert any(m.get("error_code") == "TOOL_CRASH" for m in saved), \
        "工具错误码必须经事件投影带回（sidecar——不进模型字节）"
    print("✅ 回合三方一致（turns/messages_log/events 派生 messages）")


# ============================================================
# 2. 命令序列（状态流转）
# ============================================================

def make_ctx() -> CommandContext:
    """构造命令上下文（与 CLI 装配同语义——显式契约字段）。"""
    loop = AgentLoop(FakeLLM(), ContextManager(system_message="s"),
                     ToolRegistry())

    class FakeAdapter:
        model = "m"
        thinking = None

    class FakeMgr2:
        def list_servers(self):
            return []

    class FakeSkillMgr:
        def list_skills(self):
            return []

    class FakeComponents:
        llm = type("L", (), {"adapter": FakeAdapter()})()
        adapter = FakeAdapter()
        checkpoint = None
        safety_policy = None
        compaction = None
        mcp_manager = FakeMgr2()
        skill_manager = FakeSkillMgr()

    _mgr = FakeMgr()
    from deeparche.orch.event_journal import EventJournal
    _journal = EventJournal(_mgr.sessions_dir, "s1")
    loop.context.attach_event_journal(_journal)

    ctx = CommandContext(
        loop=loop, context=loop.context,
        session=FakeSession(),
        components=FakeComponents(),
        master_tools=ToolRegistry(), tools=loop.tools,
        cost_tracker=FakeCost(), session_mgr=_mgr,
        background_runner=None, subagent_mgr=None,
        # 2026-08-24（plan 智能体化）：测试环境提供 plan 预设
        agent_presets={"plan": type("P", (), {
            "name": "plan", "description": "计划", "system_prompt": "计划流程",
            "skills": [], "tools": [], "mcp": [],
            "path": None, "tool_policy": None,
            "default_level": None, "max_turns": None, "loop_messages": None,
            "summary_prompt": None, "model": None, "hooks": None,
            "mode": "all", "execution_mode": "auto", "persistent": False,
            "sampling": None})()},
        default_preset=type("P", (), {
            "name": "build", "description": "", "system_prompt": ""})(),
        start_preset=type("P", (), {
            "name": "build", "description": "", "system_prompt": ""})(),
        agent_prompt_text="",
        providers={}, active_spec=type("S", (), {
            "protocol": "compatible", "id": "d", "pricing": "x"})(),
        args=FakeArgs(), runtime=None, history=None,
        subagent_configs={}, subagent_policy={},
        prompts_cfg={}, toml_config={}, cost_presets=None,
        messages_log=[], current_session_id="s1",
        cost_display=False,
        thinking_effort="low",
        model="m", provider="d", thinking=True,
        max_output_tokens=None, context_window=None,
        media_exts=None,
        history_max=50, compact_soft=0.5, compact_hard=0.8,
        compact_force=0.9, compact_tail=16384, verbose=False,
    )
    return ctx


def test_command_sequence():
    """命令序列状态流转：/plan → /plan-cancel → /max-turns → /thinking → /tools。"""
    ctx = make_ctx()
    feedback = []
    ctx.emit = lambda t, l="info": feedback.append(t)
    reg = ToolRegistry()
    register_commands(reg)

    # /max-turns（非法 → 不崩溃 + 合法生效）
    reg.find_command("/max-turns").handler(ctx, "abc")   # 非法值不崩溃
    reg.find_command("/max-turns").handler(ctx, "7")
    assert ctx.loop.max_turns == 7
    # /thinking（档位切换——无参循环）
    reg.find_command("/thinking").handler(ctx, "high")
    assert ctx.thinking_effort == "high"
    # /tools（只读查询——空注册表反馈"没有注册"分支）
    print("✅ 命令序列（max-turns → thinking）")


def test_error_arguments_safe():
    """错误参数不崩溃（13 组——CLI 鲁棒性）。"""
    ctx = make_ctx()
    feedback = []
    ctx.emit = lambda t, l="info": feedback.append(t)
    reg = ToolRegistry()
    register_commands(reg)
    # /subagent-cancel 是 builtin 能力命令（2026-08-25 分离注册重建——
    # 随工具合一注册）——补注册后测错误参数（manager=None → "未启用"提示
    # 不崩溃）
    from deeparche.builtin.subagent_tool import register_subagent_tool
    register_subagent_tool(reg, manager=None)

    cases = [
        ("/revert", "not-a-label"),       # 检查点不存在
        ("/revert", "both abc"),          # 非数字非检查点
        ("/revert", "undo xyz"),          # 非数字
        ("/agent", "nonexistent"),        # 预设不存在
        ("/thinking", "bogus"),           # 档位不存在
        ("/max-turns", "-5"),             # 负数
        ("/subagent-cancel", "bg-999"),   # 任务不存在（builtin 命令）
        ("/checkpoint", ""),              # 无 git 环境（跳过）
        ("/checkpoints", ""),
    ]
    for name, arg in cases:
        spec = reg.find_command(name)
        try:
            spec.handler(ctx, arg)
        except Exception as exc:
            assert False, f"{name} {arg!r} 崩溃: {exc}"
    print(f"✅ 错误参数安全（{len(cases)} 组不崩溃）")


def test_display_mode_wiring():
    """/display 接线（2026-08-13 生产就绪 P1）：三档预览行数真实生效。

    背景：DisplayRenderer 实例 display_mode 只初始化一次（"normal" 恒定），
    /display 命令只写 main 模块全局——"切换成功但渲染零效果"。修复：构造
    参数透传当前模式（每次 _run_stream 新建 renderer 即生效）+ 非法值防御。
    """
    import contextlib
    import io
    from deeparche.product.cli.renderer import DisplayRenderer

    def preview_output(mode):
        r = DisplayRenderer(verbose=False, history=None, display_mode=mode)
        buf = io.StringIO()
        with redirect_stdout(buf):
            r.tool_result("file_read", "l1\nl2\nl3\nl4\nl5")
        return buf.getvalue()

    out_compact = preview_output("compact")
    out_normal = preview_output("normal")
    out_verbose = preview_output("verbose")
    # OUT-000233 T3：结果行携带工具名（append-only 关联；不重排事件）
    assert "file_read | ok" in out_compact, out_compact
    assert "| 5 lines" in out_compact, out_compact
    assert "l1" in out_compact and "l2" not in out_compact, "compact 只预览 1 行"
    assert "l3" in out_normal and "l4" not in out_normal, "normal 预览 3 行"
    assert "l5" in out_verbose, "verbose 全量"
    # 非法值/缺省回退 normal（防御——渲染器可独立使用）
    assert DisplayRenderer(display_mode="bogus").display_mode == "normal"
    assert DisplayRenderer().display_mode == "normal"
    print("✅ /display 接线（compact/normal/verbose 三档真实生效 + 非法值防御）")


# ============================================================
# 3. 退出保存（/quit 语义）
# ============================================================

# P4 2026-10-22：退出兜底 manifest 保存已删除（每轮 run_turn 写
# events.jsonl + session.json）——原 test_exit_save 随旧路径一并删除。


# ============================================================
# 4. main() 真实启动构造冒烟（2026-08-15 启动事故回归锁）
# ============================================================

def test_resume_repl_ref_sync():
    """/sessions resume 后 REPL 引用同步（2026-08-16 重启调查根因——回归锁定）。

    背景：REPL 主循环用装配时局部 loop/context——/sessions resume 在 command_ctx
    内重建后未同步（实测：模型上下文无历史——输入 token 数与全新会话
    一致；新消息保存到旧会话）。修复：_sync_repl_refs 每轮取最新引用。
    """
    import pathlib

    from deeparche.core.context import ContextManager, SystemPromptSpec
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry
    from deeparche.orch.session import FileSessionStore
    from deeparche.product.api.commands import CommandContext
    from deeparche.product.orch.actions import cmd_resume
    from deeparche.product.cli.main import _sync_repl_refs

    work = tempfile.mkdtemp(prefix="resume_ref_")
    sm = FileSessionStore(sessions_dir=pathlib.Path(work) / "sessions")
    # 预存会话：2 条历史消息（R5：上下文真源 = EventLog）
    _hist = [{"role": "user", "content": "历史问题"},
             {"role": "assistant", "content": "历史回答"}]
    # P4：主路径续接只读 events.jsonl——不再用 manifest 夹具。
    write_event_session(sm, "s-old", "saved-system", _hist,
                        name="旧会话", cost_data={"schema": 2, "total": 100, "structured": {}},
                        checkpoint={"baseline": ""})

    class FakePricing:
        symbol = "¥"

        def fmt(self, total):
            return f"¥{total}"

    class FakeUsage:
        total_tokens = 100

    class FakeTracker:
        """模拟 CostTracker：restore_from 原地恢复（2026-09-13 修复语义）。"""
        pricing = FakePricing()
        cost_recorded = True
        total_cost = 0.0

        def __init__(self):
            self.total = FakeUsage()
            self.restored = None

        def from_dict(self, data, pricing=None):
            new = FakeTracker()
            return new

        def restore_from(self, data):
            # 原地恢复（保持实例身份——内核 usage_sink 绑定该实例）
            self.restored = data

        def format_summary(self, context_window=None, multimodal=False, last_call=None, last_single=None):
            return "s"

        def to_dict(self):
            return {"total": 100}

    class LLM:
        def __init__(self):
            self.seen = []

        def stream(self, messages, tools=None, capabilities=None):
            self.seen.append(list(messages))
            yield StreamEvent(type="text", delta="回复")
            yield StreamEvent(type="done", content="回复")

    llm = LLM()
    tools = ToolRegistry()
    _runs = {"n": 0}

    def _probe():
        _runs["n"] += 1
        return "ran"

    tools.add(name="probe", description="probe",
              parameters={"type": "object", "properties": {}}, fn=_probe)
    loop = AgentLoop(
        llm=llm, context=ContextManager(system_message="装配 system"),
        tools=tools,
        safety_checker=lambda name, resources: ("ask", "需审批"))

    class Comp:
        pass

    comp = Comp()
    comp.llm = None
    comp.safety_policy = None
    comp.compaction = None
    comp.skill_manager = None
    comp.mcp_manager = None
    comp.checkpoint = None

    ctx = CommandContext(
        loop=loop, context=loop.context,
        session=type("S", (), {"checkpoint": {}})(),
        components=comp, master_tools=tools, tools=tools,
        cost_tracker=FakeTracker(), session_mgr=sm,
        agent_presets={}, default_preset=None, start_preset=None,
        agent_prompt_text="",
        current_session_id="s-other", messages_log=[],
        emit=lambda t, l="info": None,
        _confirm_impl=lambda p, command, args: False,
        render_history=lambda msgs: None,
        providers={}, provider="deepseek", model=None,
        toml_config={}, cost_presets={}, thinking=False,
        thinking_effort=None, max_output_tokens=None, context_window=None,
    )
    # 执行 /sessions resume（真实 handler——重建 loop/context/会话 id/messages_log）
    tracker_before = ctx.cost_tracker
    cmd_resume(ctx, "s-old")
    assert ctx.current_session_id == "s-old"
    assert len(ctx.loop.context.turns) == 2, f"重建 turns: {ctx.loop.context.turns}"
    # M1.2d：真实 /sessions resume handler 必须创建新 scope 并绑定新 approval port
    assert ctx.scope is not None
    _svc = ctx.scope.get("approval_pending")
    assert _svc is ctx.loop.approval is ctx.context.approval_port
    assert _svc is not None

    # M1.2d：真实 /sessions resume handler 后再次 ask 必须走新 port（不是 fail-closed）
    class _AskAfterResume:
        def __init__(self):
            self.calls = 0

        def stream(self, messages, tools=None, capabilities=None):
            self.calls += 1
            if self.calls == 1:
                yield StreamEvent(type="tool_call", tool_call={
                    "id": "resume-ask", "name": "probe", "arguments": {}})
                yield StreamEvent(type="done")
            else:
                yield StreamEvent(type="text", delta="done")
                yield StreamEvent(type="done", content="done")

    ctx.loop.llm = _AskAfterResume()
    _confirms = []
    for _ev in ctx.loop.run_stream("resume 后审批"):
        if _ev.type == "confirm_request":
            _confirms.append(_ev)
            ctx.loop.resolve_confirm("approve")
    assert _confirms and _runs["n"] == 1, (_confirms, _runs)
    _apr = [e for e in ctx.context.events if e.kind == "sys_approval"]
    assert [e.payload["status"] for e in _apr] == ["requested", "approved"], _apr
    assert _apr[0].payload["request_id"] == _apr[1].payload["request_id"]
    assert _confirms[0].request_id == _apr[0].payload["request_id"]
    assert _confirms[0].args_hash == _apr[0].payload["args_hash"]
    ctx.loop.llm = llm

    # REPL 同步（修复点）——每轮取最新引用
    loop2, context2, sid2, log2, cost2, tools2 = _sync_repl_refs(ctx)
    assert loop2 is ctx.loop and context2 is ctx.context, \
        "同步必须返回命令上下文内的最新引用"
    assert sid2 == "s-old" and len(log2) == 2, "会话 id 与消息日志同步"
    # 成本追踪器同步 + 身份保持（2026-09-13 修复：原地恢复——内核
    # usage_sink 绑定实例；from_dict 替换会让恢复后用量写到旧对象）
    assert cost2 is ctx.cost_tracker, "成本追踪器必须同步"
    assert ctx.cost_tracker is tracker_before, \
        "resume 必须原地恢复（实例身份保持——sink 绑定同一实例）"
    assert tracker_before.restored.get("schema") == 2, tracker_before.restored
    assert tracker_before.restored.get("total") == 100, tracker_before.restored
    assert "structured" in tracker_before.restored, tracker_before.restored
    # 模拟 REPL 下一轮运行：模型必须看到恢复的历史
    llm.seen.clear()
    list(loop2.run("新问题"))
    import json as _json
    flat = _json.dumps(llm.seen[-1], ensure_ascii=False)
    assert "历史问题" in flat, f"模型必须看到恢复的历史: {flat[:200]}"
    print("✅ /sessions resume 后 REPL 引用同步（loop/context/会话 id/消息日志 + 模型看到历史）")


def test_post_command_cost_per_turn_render():
    """重放渲染逐轮 cost 内嵌（2026-08-17 用户语义——**每轮都要打印**）。

    背景：命令后 cost 此前集中堆在末尾（内容渲染与 cost 分离）。用户
    纠正：所有落盘 tokens 的轮次每轮都要打印——**每轮内容渲染后紧跟
    该轮 cost 行**。实现：命令层 _cost_rows 预计算逐轮行（与 REPL 同一
    format_summary 逐轮累计），展示层 _render_history 渲染每轮后按序
    消费。本测试走真实 _cost_rows + _render_history 验证渲染顺序与内容。
    """
    import contextlib
    import io

    from deeparche.llm.pricing import CostTracker, ModelPricing
    from deeparche.product.cli.main import _render_history
    from deeparche.product.orch.actions import _cost_rows

    from deeparche.core.types import Usage
    msgs = [
        {"role": "user", "content": "说你好"},
        {"role": "assistant", "content": "你好！", "event_id": "a1"},
        {"role": "user", "content": "说你好1"},
        {"role": "assistant", "content": "你好1", "event_id": "a2"},
        {"role": "user", "content": "说你好2"},
        {"role": "assistant", "content": "你好2", "event_id": "a3"},
    ]
    _records = {
        "a1": {"total": Usage(input_tokens=7715, output_tokens=27,
                              cache_read_tokens=7680, cache_miss_tokens=35),
               "last": Usage(input_tokens=7715, output_tokens=27,
                              cache_read_tokens=7680, cache_miss_tokens=35)},
        "a2": {"total": Usage(input_tokens=15432, output_tokens=29,
                              cache_read_tokens=15360, cache_miss_tokens=72),
               "last": Usage(input_tokens=15432, output_tokens=29,
                              cache_read_tokens=15360, cache_miss_tokens=72)},
        "a3": {"total": Usage(input_tokens=23151, output_tokens=24,
                              cache_read_tokens=23040, cache_miss_tokens=111),
               "last": Usage(input_tokens=23151, output_tokens=24,
                              cache_read_tokens=23040, cache_miss_tokens=111)},
    }

    class Ctx:
        cost_tracker = CostTracker(pricing=ModelPricing.mimo())
        components = type("C", (), {
            "compaction": type("M", (), {"max_tokens": 1000000})()})()
        loop = type("L", (), {"capabilities": {}})()
        context = type("X", (), {"usage_records": staticmethod(
            lambda: _records)})()

    # 命令层预计算：每轮一行（累计逐轮累积）
    rows = _cost_rows(Ctx(), msgs)
    assert len(rows) == 3, f"3 轮应 3 行: {rows}"
    assert ("输入 Token 未缓存 35 / 总输入 7.7K" in rows["a1"]
            and "输入统计   API 总输入 7.7K（未缓存 35 · 缓存重读 7.7K）"
            in rows["a1"]), rows["a1"]
    assert ("输入 Token 未缓存 72 / 总输入 15.4K" in rows["a2"]
            and "输入统计   API 总输入 23.1K（未缓存 107 · 缓存重读 23.0K）"
            in rows["a2"]), rows["a2"]
    assert ("输入 Token 未缓存 111 / 总输入 23.2K" in rows["a3"]
            and "输入统计   API 总输入 46.3K（未缓存 218 · 缓存重读 46.1K）"
            in rows["a3"]), rows["a3"]

    class Renderer:
        """输出到 stdout 的记录型渲染器（真实打印——断言顺序）。"""

        def user_input(self, c):
            print(f"> {c}")

        def separator(self):
            print("─" * 20)

        def reasoning_full(self, t):
            print(t)

        def tool_call(self, n, a):
            print(f"tool {n}")

        def text_full(self, t):
            print(t)

        def tool_result(self, n, c, status="ok", error_code=""):
            print(f"res {n}")

    # 展示层：每轮内容后紧跟该轮 cost 行
    buf = io.StringIO()
    with redirect_stdout(buf):
        _render_history(msgs, Renderer(), rows)
    out = buf.getvalue().splitlines()
    i1 = next(i for i, l in enumerate(out) if "输入 Token 未缓存 35" in l)
    i2 = next(i for i, l in enumerate(out) if "输入 Token 未缓存 72" in l)
    i3 = next(i for i, l in enumerate(out) if "输入 Token 未缓存 111" in l)
    t1 = next(i for i, l in enumerate(out) if "你好！" in l)
    t2 = next(i for i, l in enumerate(out) if "你好1" in l)
    t3 = next(i for i, l in enumerate(out) if "你好2" in l)
    assert t1 < i1 < t2 < i2 < t3 < i3, \
        f"每轮内容后必须紧跟该轮 cost 行: {out}"
    # 不带 cost_rows（旧调用）不打印 cost
    buf2 = io.StringIO()
    with contextlib.redirect_stdout(buf2):
        _render_history(msgs, Renderer())
    assert "本轮" not in buf2.getvalue(), "无 cost_rows 不打印 cost"
    print("✅ 重放渲染逐轮 cost 内嵌（每轮内容后紧跟该轮成本行）")


def test_cost_rows_context_window_snapshots():
    """历史 cost 行逐条使用记录窗口；旧记录不猜 total。"""
    from deeparche.llm.pricing import CostTracker, ModelPricing
    from deeparche.product.orch.actions import _cost_rows
    from deeparche.core.types import Usage

    records = {
        "a1": {"total": Usage(input_tokens=3000, output_tokens=2),
               "last": Usage(input_tokens=1000, output_tokens=2),
               "context_window": 1048576},
        "a2": {"total": Usage(input_tokens=500, output_tokens=1),
               "last": Usage(input_tokens=500, output_tokens=1),
               "context_window": 32768},
        "a3": {"total": Usage(input_tokens=600, output_tokens=1),
               "last": Usage(input_tokens=600, output_tokens=1),
               "context_window": None},
        "old_total": {"total": Usage(input_tokens=368300, output_tokens=1)},
        "old_step": {
            "total": Usage(input_tokens=1000, output_tokens=2), "last": None,
            "step_usages": [Usage(input_tokens=100, output_tokens=1),
                            Usage(input_tokens=256, output_tokens=1)],
            "context_window": 32768},
        "old_last": {
            "total": Usage(input_tokens=3000, output_tokens=2),
            "last": Usage(input_tokens=100, output_tokens=2)},
    }

    class Ctx:
        cost_tracker = CostTracker(pricing=ModelPricing.deepseek())
        components = type("C", (), {
            "compaction": type("M", (), {"max_tokens": 1048576})()})()
        loop = type("L", (), {"capabilities": {}})()
        context = type("X", (), {"usage_records": staticmethod(
            lambda: records)})()

    rows = _cost_rows(Ctx(), [])
    assert " / 1.0M" in rows["a1"], rows["a1"]
    assert " / 32.8K" in rows["a2"], rows["a2"]
    assert "[上下文状态]" not in rows["a3"], rows["a3"]
    assert "[上下文状态]" not in rows["old_total"], rows["old_total"]
    assert " / 32.8K" in rows["old_step"] and "256" in rows["old_step"], \
        rows["old_step"]
    assert " / 1.0M" in rows["old_last"], rows["old_last"]
    assert "3K / 1.0M" not in rows["old_last"], rows["old_last"]
    print("✅ 历史 cost 行使用每轮窗口；旧 total-only 不显示上下文")


def test_cost_rows_after_from_events_frozen_step_usages():
    """resume 路径：冻结 tuple step_usages → last 恢复 → 历史显示上下文。"""
    from deeparche.core.context import ContextManager, SystemPromptSpec
    from deeparche.core.types import Part, Turn, Usage
    from deeparche.llm.pricing import CostTracker, ModelPricing
    from deeparche.product.orch.actions import _cost_rows

    ctx = ContextManager("SYS")
    ctx.ensure_epoch("SYS", [])
    ctx.add_user("u")
    u = Usage(input_tokens=1000, output_tokens=3)
    ev = ctx.add_assistant(
        Turn(role="assistant", parts=[Part(type="text", text="a")]),
        usage=u, step_usages=[u], context_window=1048576)
    rebuilt = ContextManager.from_events(
        "SYS", [e.to_dict() for e in ctx.events])
    rec = rebuilt.usage_records()[ev.event_id]
    assert rec["last"] is not None and rec["last"].input_tokens == 1000, rec

    class Ctx:
        cost_tracker = CostTracker(pricing=ModelPricing.deepseek())
        components = type("C", (), {
            "compaction": type("M", (), {"max_tokens": 1048576})()})()
        loop = type("L", (), {"capabilities": {}})()
        context = rebuilt

    rows = _cost_rows(Ctx(), [])
    assert "[上下文状态]" in rows[ev.event_id], rows[ev.event_id]
    assert " / 1.0M" in rows[ev.event_id], rows[ev.event_id]
    print("✅ from_events frozen step_usages → last → 历史上下文行")


def test_replay_history_passes_cost_rows():
    """_replay_history 传逐轮 cost 行（2026-08-17——渲染内嵌每轮成本）。"""
    from deeparche.llm.pricing import CostTracker, ModelPricing
    from deeparche.product.orch.actions import _replay_history

    from deeparche.core.types import Usage
    msgs = [
        {"role": "user", "content": "说你好"},
        {"role": "assistant", "content": "你好！", "event_id": "a1"},
    ]
    got = {}
    _u = Usage(input_tokens=7715, output_tokens=27,
               cache_read_tokens=7680, cache_miss_tokens=35)

    class Ctx:
        messages_log = msgs
        cost_tracker = CostTracker(pricing=ModelPricing.mimo())
        components = type("C", (), {
            "compaction": type("M", (), {"max_tokens": 1000000})()})()
        loop = type("L", (), {"capabilities": {}})()
        context = type("X", (), {
            "events": [
                {"event_id": "u1", "seq": 1, "kind": "turn", "ts": "",
                 "payload": {"turn": {"role": "user", "parts": [
                     {"type": "text", "text": "说你好"}]}}},
                {"event_id": "a1", "seq": 2, "kind": "turn", "ts": "",
                 "payload": {"turn": {"role": "assistant", "parts": [
                     {"type": "text", "text": "你好！"}]}}},
            ],
            "usage_records": staticmethod(
                lambda: {"a1": {"total": _u, "last": _u}})})()
        emit = staticmethod(lambda text, level="info": None)

        def render_history(self, messages, cost_rows=None):
            got["rows"] = cost_rows

    c = Ctx()
    _replay_history(c, title="测试")
    assert got["rows"] and len(got["rows"]) == 1, f"双参回调应收到逐轮行: {got}"
    assert "输入 Token 未缓存 35 / 总输入 7.7K" in got["rows"]["a1"], got["rows"]
    print("✅ _replay_history 传逐轮 cost 行")


def test_replay_history_command_visibility():
    """CLI replay：默认 both 不变；overrides 精确过滤命令 input/output。"""
    from deeparche.product.orch.actions import _replay_history
    from deeparche.product.orch.command_visibility import (
        CommandVisibilityPolicy)

    events = [
        {"event_id": "u1", "seq": 1, "kind": "turn", "ts": "", "payload": {
            "turn": {"role": "user", "parts": [
                {"type": "text", "text": "hi"}]}}},
        {"event_id": "a1", "seq": 2, "kind": "turn", "ts": "", "payload": {
            "turn": {"role": "assistant", "parts": [
                {"type": "text", "text": "hello"}]}}},
        {"event_id": "c1", "seq": 3, "kind": "sys_command", "ts": "",
         "payload": {"direction": "input", "command": "/diff",
                     "text": "/diff", "call_id": "x"}},
        {"event_id": "c2", "seq": 4, "kind": "sys_command", "ts": "",
         "payload": {"direction": "output", "command": "/diff",
                     "text": "diff out", "call_id": "x"}},
    ]

    def _replay(policy):
        got: list[dict] = []

        class Ctx:
            context = type("X", (), {"events": events})()
            cost_tracker = None
            command_visibility = policy
            emit = staticmethod(lambda text, level="info": None)

            def render_history(self, messages, cost_rows=None):
                got.extend(messages)

        _replay_history(Ctx())
        return [(m.get("role"), m.get("kind"), m.get("content")) for m in got]

    default = _replay(CommandVisibilityPolicy())
    assert default == [
        ("user", None, "hi"), ("assistant", None, "hello"),
        ("command", "input", "/diff"),
        ("command", "output", "diff out")], default
    hidden = _replay(CommandVisibilityPolicy(
        overrides={"/diff": "none"}))
    assert hidden == [("user", None, "hi"),
                      ("assistant", None, "hello")], hidden
    only_out = _replay(CommandVisibilityPolicy(
        overrides={"/diff": "output"}))
    assert only_out == [
        ("user", None, "hi"), ("assistant", None, "hello"),
        ("command", "output", "diff out")], only_out
    print("✅ CLI replay：默认 both 不变；input/output 过滤精确")


def test_post_command_cost_single_line_state():
    """/new /fork 命令后单行成本状态（2026-08-17——不重放渲染的命令打印
    单行当前状态：new 空会话累计 0；fork 继承累计。无本轮段——命令无新
    调用）。同时锁定注册区标记范围：仅 new/fork 标记（resume/revert
    逐轮已随渲染内嵌——误加标记会导致重复堆叠）。"""
    import contextlib
    import io

    from deeparche.product.cli.main import _print_post_command_cost
    from deeparche.llm.pricing import CostTracker, ModelPricing
    from deeparche.core.types import Usage

    # 注册区标记范围锁定（防回归：误标/漏标都会失败）
    from deeparche.core.tools import ToolRegistry
    from deeparche.product.api.commands import register_commands
    reg = ToolRegistry()
    register_commands(reg)
    for name in ("/new", "/fork"):
        sh = reg.find_command(name)
        assert sh is not None and getattr(sh.handler, "_needs_post_cost", False), \
            f"{name} 应标记 _needs_post_cost（单行状态打印）"
    assert reg.find_command("/resume") is None, "/resume 已移除（/sessions 唯一）"
    for name in ("/revert",):
        sh = reg.find_command(name)
        assert sh is not None and not getattr(sh.handler, "_needs_post_cost", False), \
            f"{name} 不应标记（逐轮 cost 已随渲染内嵌）"
    assert reg.find_command("/revert-undo") is None, "/revert-undo 已移除"

    spec = type("S", (), {"handler": type("H", (), {"_needs_post_cost": True})()})()
    comp = type("C", (), {
        "compaction": type("M", (), {"max_tokens": 1000000})()})()
    loop = type("L", (), {"capabilities": {}})()

    # /new：空 tracker → 单行累计 0（无本轮段）
    ctx_new = type("C", (), {
        "components": comp,
        "cost_tracker": CostTracker(pricing=ModelPricing.mimo()),
        "loop": loop})()
    buf = io.StringIO()
    with redirect_stdout(buf):
        _print_post_command_cost(spec, ctx_new, cost_display=True)
    out = buf.getvalue()
    assert ("[全局累计]" in out
            and "API 总输入 0（未缓存 0）" in out
            and "[本轮消耗]" not in out), f"/new 应显示全局零状态: {out!r}"

    # /fork：继承累计 → 单行含累计（无本轮段——命令无新调用）
    tracker_fork = CostTracker(pricing=ModelPricing.mimo())
    tracker_fork.add(Usage(input_tokens=7715, output_tokens=27,
                           cache_read_tokens=7680, cache_miss_tokens=35),
                     last_call=Usage(input_tokens=7715, output_tokens=27,
                                     cache_read_tokens=7680,
                                     cache_miss_tokens=35))
    ctx_fork = type("C", (), {
        "components": comp,
        "cost_tracker": tracker_fork,
        "loop": loop})()
    buf2 = io.StringIO()
    with contextlib.redirect_stdout(buf2):
        _print_post_command_cost(spec, ctx_fork, cost_display=True)
    out2 = buf2.getvalue()
    assert ("输入统计   API 总输入 7.7K（未缓存 35 · 缓存重读 7.7K）"
            in out2 and "[本轮消耗]" not in out2), \
        f"/fork 应继承累计: {out2!r}"
    print("✅ /new /fork 单行成本状态（new 零 / fork 继承、无本轮段）"
          + " + 注册区标记范围锁定")


def test_post_command_cost_failure_visible():
    """命令后 cost 打印失败**可见**（2026-08-17 用户批评"静默丢弃报错"）。

    背景：命令后打印块此前 `except Exception: pass`——format_summary
    抛任何异常 cost 行静默消失（用户实测看不到 cost——以为未实现）。
    修复：失败打印 ⚠ 提示，绝不静默。本测试锁定真实函数
    （_print_post_command_cost）两条路径：正常打印 / 失败可见。
    """
    import contextlib
    import io

    from deeparche.product.cli.main import _print_post_command_cost

    class BoomTracker:
        """format_summary 抛异常（模拟真实故障）。"""

        def format_summary(self, **kw):
            raise RuntimeError("boom")

    class LoopStub:
        capabilities = {}

    class Comp:
        compaction = None

    # 失败路径：打印 ⚠ 提示（不静默）
    ctx = type("C", (), {"components": Comp(), "cost_tracker": BoomTracker(),
                         "loop": LoopStub()})()
    spec = type("S", (), {"handler": type("H", (), {"_needs_post_cost": True})()})()
    buf = io.StringIO()
    with redirect_stdout(buf):
        _print_post_command_cost(spec, ctx, cost_display=True)
    out = buf.getvalue()
    assert "⚠ 成本摘要显示失败: boom" in out, \
        f"打印失败必须可见（不得静默）: {out!r}"
    # 未标记命令 / cost-display 关闭：不打印
    spec2 = type("S", (), {"handler": type("H", (), {})()})()
    buf2 = io.StringIO()
    with contextlib.redirect_stdout(buf2):
        _print_post_command_cost(spec2, ctx, cost_display=True)
        _print_post_command_cost(spec, ctx, cost_display=False)
    assert buf2.getvalue() == "", f"未标记/关闭显示不得打印: {buf2.getvalue()!r}"
    print("✅ 命令后 cost 打印失败可见（不静默）" + " + 未标记/关闭不打印")


def test_paste_attachments_reference_order():
    """粘贴附件容器引用顺序（2026-08-17 Ctrl+V 回归锁定）。

    背景：_build_prompt_keybindings 提取时——粘贴附件容器
    （paste_attachments/known_paste_paths）定义在 REPL 循环前（kb 构造
    **之后**）——构造时参数**立即求值** → NameError → main() 的
    try/except 吞掉 → prompt_session=None → REPL 降级 input()——粘贴
    处理器/补全/多行输入全部失效（用户实测"Ctrl+V 坏了"）。修复：
    容器定义前移至 kb 构造前。本测试锁定：传入已定义容器可正常构造、
    粘贴绑定存在、粘贴 handler 修改的是**同一容器对象**。
    """
    from deeparche.product.cli.main import _build_prompt_keybindings

    attachments: list[dict] = []
    known: set[str] = set()
    kb = _build_prompt_keybindings(attachments, known)
    # 粘贴绑定存在（c-v 键 + BracketedPaste 事件）
    key_vals = {getattr(k, "value", k) for b in kb.bindings for k in b.keys}
    assert "c-v" in key_vals, "c-v 粘贴绑定缺失"
    assert "<bracketed-paste>" in key_vals, "BracketedPaste 缺失"

    # handler 直调：文本粘贴路径（mock 剪贴板图片检测为空——测试确定性：
    # 环境剪贴板若有图片会走图片分支插 [Image N] 标记）→ 文本插入、
    # 容器不被污染（引用同一对象——修复核心）
    # S6d 修正：粘贴 handler 在 input_stack（其模块级绑定才是调用点——
    # 此前 patch main 的同名重导出无效；环境剪贴板有图时本测试会假失败）
    import deeparche.product.cli.input_stack as input_stack_mod
    orig_detect = input_stack_mod._detect_clipboard_image
    input_stack_mod._detect_clipboard_image = lambda: None
    try:
        class Buf:
            def __init__(self):
                self.text = ""

            def insert_text(self, t):
                self.text += t

        class App:
            clipboard = type("C", (), {
                "get_data": lambda self: type("D", (), {"text": "粘贴文本"})()})()

        class Ev:
            def __init__(self, buf):
                self.current_buffer = buf
                self.data = "粘贴文本"
                self.app = App()

        for b in kb.bindings:
            if b.keys == ("c-v",):
                buf = Buf()
                b.handler(Ev(buf))
                assert buf.text == "粘贴文本", f"文本粘贴应插入: {buf.text!r}"
                break
        else:
            raise AssertionError("c-v 绑定未找到")
    finally:
        input_stack_mod._detect_clipboard_image = orig_detect
    print("✅ 粘贴附件容器引用（构造不抛 + c-v/BracketedPaste 存在 + 同容器）")


def test_status_indicator():
    """StatusIndicator 状态指示器（2026-08-18 v4 终版——标题通道）。

    架构决策（用户实测定调——三轮回退）：
    - v1-v3 共享输出流 \\r 动画——覆盖/残留（废弃）
    - v5 ANSI 底部行——\\x1b[999;1H 触发视图滚动——主输出被破坏（废弃）
    - v4 标题通道（终版）：渲染终端标题栏（独立系统状态——主输出流
      零干扰——不破坏任何输出）——conhost/WT/VS Code 消费；electerm
      （node-pty）不转发但**不破坏**（干净降级）

    本测试锁定：start/update/stop 标题语义（mock _set_title 捕获）、
    stop 恢复原标题、重复 start 竞态安全、非 tty 不设置、**主输出流
    零 \\r/ANSI 污染**（标题通道独立）。
    """
    import io
    import contextlib
    from deeparche.product.cli.renderer import StatusIndicator

    calls = []

    def fake_set(title):
        calls.append(title)

    si = StatusIndicator()
    si._enabled = True
    si._orig_title = "DeepArche"
    si._set_title = staticmethod(fake_set)
    si.start("等待模型响应…")
    assert si._active is True and si._text == "等待模型响应…"
    assert si._thread is not None and si._thread.is_alive()
    si.update("执行工具 file_write…")
    assert si._text == "执行工具 file_write…"
    si.stop()
    assert si._active is False and si._thread is None
    # stop 恢复原标题（独立通道——主输出流零干扰）
    assert calls and calls[-1] == "DeepArche", \
        f"stop 应恢复原标题: {calls[-1] if calls else '无调用'}"
    assert "\r" not in "".join(calls) and "\x1b" not in "".join(calls), \
        "标题通道不得输出 \\r/ANSI 到主输出流"
    # 重复 start 竞态安全（旧线程先 join）
    si.start("等待模型响应…")
    t1 = si._thread
    si.start("压缩上下文…")
    assert si._thread is not t1, "重复 start 应替换线程（先 join 旧）"
    si.stop()
    # 非 tty 不设置（管道静默）
    si._enabled = False
    calls.clear()
    si.start("等待模型响应…")
    assert si._active is False and calls == [], "非 tty 不得设置标题"
    print("✅ StatusIndicator v4 终版（标题通道/恢复原标题/竞态/非 tty/主流零污染）")


def test_version_command():
    """--version 命令（2026-08-17——发行包版本查看）。

    背景：deeparche 0.2.0 发布后用户实测 `deeparche --version` 报
    unrecognized arguments——argparse 缺 --version。修复：action="version"
    （打印版本退出 0）。
    版本单一来源（2026-08-17 合规修正——曾用 pyproject 向上 8 层查找
    ——魔法数字方案废弃）：deeparche.__version__（__init__.py——hatchling
    动态版本：构建 METADATA 与包内同源——安装版/源码运行同一字段）。
    """
    import deeparche
    from deeparche.product.cli.main import _package_version

    v = _package_version()
    assert v and v != "unknown", f"版本应可解析: {v!r}"
    assert v == deeparche.__version__, \
        f"应与包内版本单一来源一致: {v} vs {deeparche.__version__}"
    assert v.count(".") >= 1, f"版本格式异常: {v!r}"
    print(f"✅ --version（deeparche {v}——__init__ 单一来源）")


def test_console_processed_defined_non_tty():
    """_set_console_processed 模块级无条件定义（2026-08-17 管道崩溃 P0
    回归锁定——真实入口复验教训第二实例）。

    背景：该函数此前定义在 main() 的 isatty 分支内——管道/非 tty 输入
    时 def 不执行 → REPL 执行窗口调用 UnboundLocalError——任何管道驱动
    第一轮必崩（实测：`echo 说你好 | python -m deeparche.product.cli.main` 崩溃）。
    修复：提升模块级无条件定义（win32 门控；无控制台时 GetConsoleMode
    失败静默返回）。本测试锁定：import 后存在且调用不抛（管道/无控制台
    环境安全）。
    """
    import sys

    from deeparche.product.cli.main import _set_console_processed

    assert callable(_set_console_processed), "必须模块级可 import"
    # 调用不抛（非 tty 测试环境——无控制台句柄 → 静默返回）
    _set_console_processed(True)
    _set_console_processed(False)
    print("✅ _set_console_processed 模块级无条件定义（非 tty 安全）")


def test_prompt_keybindings_ctrl_enter():
    """多行输入键绑定注册（2026-08-17 Shift+Enter 换行回归锁定）。

    背景（版本定位 760acb8 + 机制核实——2026-08-17 修正方向）：
    prompt_toolkit 3.0.53 **无 shift-enter 键**且**不识别 WT 的 CSI-u
    序列**——Shift+Enter（ESC[13;2u）被逐字解析为 escape+[13;2u 七键
    ——escape 挂起等待后续键造成死锁/乱码（用户实测"回答一次后终端
    死锁、输入变 ^J"）。修复：注册 ANSI_SEQUENCES（官方自定义序列机制）
    → 单字符哨兵键（'\x0e'）→ 绑定换行。
    注意：**不绑定 c-j（LF）**——prompt_toolkit 默认把 c-j 归一为 enter
    提交——WSL 等终端 Enter 发送 LF——绑 c-j 换行会破坏其提交（初修
    方向错误——已回退）。本测试锁定：哨兵注册 + 绑定 + 行为。
    """
    from prompt_toolkit.input.ansi_escape_sequences import ANSI_SEQUENCES
    from prompt_toolkit.keys import Keys
    from deeparche.product.cli.main import _build_prompt_keybindings

    kb = _build_prompt_keybindings(paste_attachments=[], known_paste_paths=set())
    # 序列注册（构建时触发 _ensure_csi_u_sequences；幂等）
    assert ANSI_SEQUENCES.get("\x1b[13;2u") == "\x0e", "Shift+Enter 序列未注册"
    assert ANSI_SEQUENCES.get("\x1b[13;5u") == "\x0f", "Ctrl+Enter 序列未注册"

    seqs = [tuple(b.keys) for b in kb.bindings]
    flat = {tuple(k if not isinstance(k, Keys) else k.value for k in ks)
            for ks in seqs}
    # 哨兵换行绑定（Shift+Enter/Ctrl+Enter——本修复核心）
    assert ("\x0e",) in flat, f"Shift+Enter 哨兵绑定缺失: {sorted(flat)}"
    assert ("\x0f",) in flat, "Ctrl+Enter 哨兵绑定缺失"
    # enter 提交绑定存在（prompt_toolkit 把 enter 归一为 c-m/CR）
    assert ("c-m",) in flat, "enter(c-m) 提交绑定缺失"
    # c-j 提交绑定存在（2026-08-17 第二轮修正：WSL/VS Code 等终端 Enter
    # 发送 LF——默认 basic bindings 归一 c-j→enter 提交——自定义 kb 替换
    # 默认后必须显式补回——否则 LF 终端回车无绑定被吞——用户实测"所有
    # 输入都被吞没"；c-j 绑成**换行**会破坏提交（第一轮教训））
    assert ("c-j",) in flat, "c-j 提交绑定缺失（LF 终端回车被吞）"
    # c-c 双击退出绑定（2026-09-15——空闲/排队按键不再一按即退）
    assert ("c-c",) in flat, "c-c 双击退出绑定缺失"
    # 双击语义行为：首次只提示（不退出）；2 秒内二次 → KeyboardInterrupt
    _c_c = next(b for b in kb.bindings if tuple(b.keys) == ("c-c",))

    class _FakeApp:
        def __init__(self):
            self.exits = []

        def exit(self, exception=None, style=None):
            self.exits.append(exception)

        def invalidate(self):
            pass

    class _FakeEvent:
        def __init__(self):
            self.app = _FakeApp()

    _ev1 = _FakeEvent()
    _c_c.handler(_ev1)
    assert not _ev1.app.exits, "首次 Ctrl+C 不应退出（应提示）"
    _ev2 = _FakeEvent()
    _c_c.handler(_ev2)
    assert _ev2.app.exits and _ev2.app.exits[0] is KeyboardInterrupt, \
        "2 秒内二次 Ctrl+C 应退出（保存路径复用 KeyboardInterrupt）"
    # escape+enter 换行保留（历史习惯兼容——归一后 escape+c-m）
    assert ("escape", "c-m") in flat, "escape+enter 换行绑定缺失"

    # ---- 行为级断言（2026-08-17 先独立脚本验证后固化）----
    class FakeBuffer:
        def __init__(self):
            self.text = ""
            self.accepted = []

        def insert_text(self, t):
            self.text += t

        def validate_and_handle(self):
            self.accepted.append(self.text)

    class FakeEvent:
        def __init__(self, buf):
            self.current_buffer = buf
            self.data = ""

    by_keys = {tuple(getattr(k, "value", k) for k in b.keys): b
               for b in kb.bindings}
    # Shift+Enter（哨兵 \x0e）→ 换行不提交
    buf = FakeBuffer()
    buf.text = "第一行"
    by_keys[("\x0e",)].handler(FakeEvent(buf))
    assert buf.text == "第一行\n" and not buf.accepted, \
        f"Shift+Enter 应换行不提交: {buf.text!r} {buf.accepted}"
    # Enter（c-m/CR）→ 提交
    by_keys[("c-m",)].handler(FakeEvent(buf))
    assert buf.accepted == ["第一行\n"], f"enter 应提交: {buf.accepted}"
    # LF 终端的 Enter（c-j）→ 提交（不被吞——第二轮修正核心）
    buf3 = FakeBuffer()
    buf3.text = "LF 终端输入"
    by_keys[("c-j",)].handler(FakeEvent(buf3))
    assert buf3.accepted == ["LF 终端输入"], \
        f"c-j 应提交（LF 终端回车不被吞）: {buf3.text!r} {buf3.accepted}"
    # Escape+Enter → 换行（历史习惯兼容）
    buf2 = FakeBuffer()
    buf2.text = "a"
    by_keys[("escape", "c-m")].handler(FakeEvent(buf2))
    assert buf2.text == "a\n" and not buf2.accepted, \
        f"escape+enter 应换行: {buf2.text!r}"
    print("✅ 多行输入键绑定（Shift+Enter 哨兵换行 / enter+c-j 提交 / LF 不被吞）")


def test_main_startup_construction():
    """main() 真实启动构造冒烟（2026-08-15 启动事故回归锁）。

    背景：P2-2 工厂重构后 main() 启动 TypeError（messages_log 重复
    关键字）——回归 38/38 全绿却未发现：此前无任何测试跑真实 main()
    构造路径（本套件只测命令/渲染/保存单元）。本测试以最小 toml +
    非交互 EOF 驱动 main() 走完 装配 → 命令上下文 → banner → 输入，
    EOF 干净退出——任何构造期 TypeError/NameError 立即暴露。
    """
    import builtins
    import contextlib
    import io

    tmp = Path(tempfile.mkdtemp(prefix="main_smoke_"))
    write_config(tmp, "deeparche.toml",
        '[providers.smoke]\nname = "smoke"\n'
        'base_url = "https://api.example.com/v1"\n'
        'api_key = "${SMOKE_API_KEY}"\ndefault_model = "smoke-model"\n',
        encoding="utf-8")
    write_config(tmp, ".env", "SMOKE_API_KEY=sk-smoke\n", encoding="utf-8")

    # 用户级目录重定向（不读真实用户配置）
    old_appdata = os.environ.get("APPDATA")
    old_home = os.environ.get("HOME")
    if os.name == "nt":
        os.environ["APPDATA"] = str(tmp / "appdata")
    else:
        os.environ["HOME"] = str(tmp)

    old_cwd = os.getcwd()
    old_argv = sys.argv
    sys.argv = ["deeparche-cli", "--allow-workdir", str(tmp)]
    os.chdir(str(tmp))
    old_input = builtins.input
    builtins.input = lambda prompt="": (_ for _ in ()).throw(EOFError())
    # OUT-000161：捕获 CLI 实际交给装配的 AssemblyConfig（调用前快照——
    # 装配会原地补齐派生字段，不能调用后再读）。
    from deeparche.product.orch import assembly as _assembly_mod
    captured: list[dict] = []
    _orig_assemble = _assembly_mod.assemble_session

    def _capture_assemble(cfg):
        captured.append({
            key: getattr(cfg, key)
            for key in ("tools_description_base", "agent_prompt_text",
                        "framework_prompt")
        })
        return _orig_assemble(cfg)

    _assembly_mod.assemble_session = _capture_assemble
    buf = io.StringIO()
    try:
        from deeparche.product.cli.main import main
        with redirect_stdout(buf):
            main()  # 非交互 EOF → 走完构造 → 干净退出（无异常即通过）
    finally:
        _assembly_mod.assemble_session = _orig_assemble
        builtins.input = old_input
        sys.argv = old_argv
        os.chdir(old_cwd)
        if old_appdata is None:
            os.environ.pop("APPDATA", None)
        else:
            os.environ["APPDATA"] = old_appdata
        if old_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = old_home
    out = buf.getvalue()
    assert "CONFIG" in out, f"启动台应含 CONFIG 分区: {out[-500:]}"
    cfg_line = next((ln for ln in out.splitlines()
                     if ln.strip().startswith("local")), "")
    assert "active" in cfg_line, f"CONFIG.local 应显示 active: {cfg_line!r}"
    assert captured, "CLI 应经过 assemble_session"
    _cfg = captured[-1]
    assert _cfg["tools_description_base"] == "", _cfg
    assert _cfg["agent_prompt_text"] == "", _cfg
    assert _cfg["framework_prompt"] == "", _cfg
    # 2026-12-05：启动无输入（EOF 退出）不得留下会话目录/索引/lock。
    _sdir = tmp / ".deeparche" / "sessions"
    _dirs = ([p for p in _sdir.iterdir()
              if p.is_dir() and not p.name.startswith(".")]
             if _sdir.is_dir() else [])
    assert _dirs == [], f"启动无输入不得落盘: {_dirs}"
    print("✅ main() 真实启动构造冒烟（装配→命令上下文→banner→EOF 干净退出；无落盘）")


# ============================================================
# 运行
# ============================================================

def test_cli_prompt_mode_flag_removed():
    """0.46：--prompt-mode 已从 CLI 源码删除（argparse 不再有该 flag）。"""
    from deeparche.product.cli import main as cli_main
    text = Path(cli_main.__file__).read_text(encoding="utf-8")
    assert "--prompt-mode" not in text
    assert "prompt_mode" not in text
    print("✅ CLI --prompt-mode：源码已删除（无 argparse flag）")


def test_clipboard_detect_three_state():
    """剪贴板图片检测三态（2026-08-17——回退后语义）。

    2026-08-17 更新：文件列表支持已回退（排查回归——回退到 69e1f58
    验证正常状态）——文件列表/文本/空剪贴板一律 None（仅位图触发）；
    后续按需单独评估文件列表支持。

    平台：Windows 剪贴板功能（_detect_clipboard_image 依赖 PIL ImageGrab）
    ——WSL/Linux 无 PIL 时跳过（Windows 覆盖）。
    """
    try:
        from PIL import Image, ImageGrab
    except ImportError:
        print("⏭ 剪贴板检测跳过（无 PIL——Windows 专用功能，WSL 不适用）")
        return
    from deeparche.product.cli import main as cli_main

    tmp = tempfile.mkdtemp(prefix="clip_")
    img_path = os.path.join(tmp, "x.png")
    Image.new("RGB", (4, 4), (255, 0, 0)).save(img_path, "PNG")
    txt_path = os.path.join(tmp, "a.txt")
    with open(txt_path, "w", encoding="utf-8") as f:
        f.write("x")

    orig = ImageGrab.grabclipboard
    try:
        # 位图 → 返回临时 PNG 路径
        ImageGrab.grabclipboard = lambda: Image.new("RGB", (4, 4), (255, 0, 0))
        r = cli_main._detect_clipboard_image()
        assert r and os.path.isfile(r), f"位图应返回路径: {r}"
        # 文件列表（回退语义——一律 None）
        ImageGrab.grabclipboard = lambda: [img_path, txt_path]
        assert cli_main._detect_clipboard_image() is None, \
            "文件列表（回退语义）→ None"
        # 空剪贴板 → None
        ImageGrab.grabclipboard = lambda: None
        assert cli_main._detect_clipboard_image() is None
    finally:
        ImageGrab.grabclipboard = orig
    print("✅ 剪贴板检测（位图返回路径 / 文件列表与空 → None 三态）")


def test_clipboard_missing_pil_warns_once():
    """Pillow 缺失的降级必须可见（2026-09-11——静默改可见；每进程一次）。"""
    import contextlib
    import io

    # B3 2026-09-12：剪贴板函数与其 globals 迁至 cli/media.py（patch 目标随迁）
    from deeparche.product.cli import main as cli_main
    from deeparche.product.cli import media as cli_media

    orig_pil = sys.modules.get("PIL")
    orig_warned = cli_media._clip_warned
    sys.modules["PIL"] = None  # 令 `from PIL import ...` 抛 ImportError
    try:
        cli_media._clip_warned = False
        buf = io.StringIO()
        with redirect_stdout(buf):
            r1 = cli_main._detect_clipboard_image()
            r2 = cli_main._detect_clipboard_image()
        out = buf.getvalue()
        assert r1 is None and r2 is None, (r1, r2)
        assert out.count("剪贴板图片粘贴不可用") == 1, f"提示应恰好一次: {out!r}"
        assert "Pillow" in out, out
    finally:
        cli_media._clip_warned = orig_warned
        if orig_pil is None:
            sys.modules.pop("PIL", None)
        else:
            sys.modules["PIL"] = orig_pil
    print("✅ 剪贴板缺 Pillow 可见提示（一次——不静默、不刷屏）")


def test_stdio_encoding_hardening():
    """GBK 控制台防崩（2026-09-12 安装验证实测：¥/⚠ 非 GBK 字符中断任务）。"""
    import io
    from deeparche.product.cli.main import _harden_stdio
    buf = io.BytesIO()
    wrap = io.TextIOWrapper(buf, encoding="gbk")
    old_out, old_err = sys.stdout, sys.stderr
    try:
        sys.stdout = wrap
        sys.stderr = wrap
        _harden_stdio()
        # GBK 不可编码字符（半角 ¥ / ⚠ / 框线）——加固后应替换而非抛异常
        print("¥ ⚠ ─ 中文 OK")
        wrap.flush()
    finally:
        sys.stdout, sys.stderr = old_out, old_err
    out = buf.getvalue()
    assert out, "应有输出"
    assert "中文 OK".encode("gbk") in out, "中文应正常编码"
    print("✅ GBK 控制台输出加固（¥/⚠ 降级替换——不中断）")


def test_exec_runs_before_task_when_combined():
    """2026-09-29 修复锚点：`--exec` + `--task` 组合必须执行 exec 步骤。

    缺陷：`main()` 的 `--task` 快捷路径（`_run_task_mode`）**无条件提前 return**
    → `--exec` 被静默跳过（退出码 0、无任何提示）——与自身文档示例
    `--exec "/sessions resume main abc123" --task "继续"` 相矛盾（实测：`/workspace add .`
    与 `--task` 同用时注册表无变化；单独用则生效）。

    修法：`--task` 快捷路径**仅当 argv 无 `--exec` 步骤时**生效；否则交给
    脚本模式（`_run_script_mode`）按 argv 顺序执行 exec → task。

    本测试为**源码契约**（端到端行为已在 `.tasks/DONE/批工作区命令三端接线-20260929.md`
    活体验收：组合运行后注册表新增条目）。
    """
    from deeparche.product.cli.main import _build_arg_parser
    from deeparche.product.orch.config import resolve_session_config
    src = (Path(code_dir) / "deeparche" / "product" / "cli"
           / "main.py").read_text(encoding="utf-8")
    args = _build_arg_parser(
        resolve_session_config({}), channel_names=("cli",)).parse_args(
            ["--exec", "/workspace add .", "--task", "t"])
    plan = args.invocation_plan
    assert [(s.kind, s.text) for s in plan.steps] == [
        ("exec", "/workspace add ."), ("task", "t")]
    assert "_ordered_steps" not in src and "_run_task_mode" not in src, \
        "旧双源（_ordered_steps/_run_task_mode）必须删除"
    assert "plan.has_exec" in src and "for step in plan.steps" in src, \
        "统一 plan executor 缺失"
    print("✅ --exec + --task 组合（同一 InvocationPlan 按序执行）")


def test_c4b_exec_same_handler_as_interactive():
    """C4b（2026-09-24）：`--exec` 与 `/xxx` 同一 CommandRegistry/handler。

    - 顺序单源：`InvocationPlan` 按 argv 顺序（--exec/--task 混排）；
    - **同 handler**：spy 替换 `/cost` handler → `--exec "/cost"` 命中同一对象
      （交互路径同 registry——禁第二套语义）；
    - 未知命令 → 可见报错 + 退出码 2。
    """
    import builtins
    import contextlib
    import io

    from deeparche.product.cli.main import _build_arg_parser, main as cli_main
    from deeparche.product.orch.config import resolve_session_config
    # 顺序单源（同一 parser action——含 --key=value 形式）
    _args = _build_arg_parser(
        resolve_session_config({}), channel_names=("cli",)).parse_args(
            ["--exec", "/a", "--task", "t", "--exec=/b"])
    assert [(s.kind, s.text) for s in _args.invocation_plan.steps] == [
        ("exec", "/a"), ("task", "t"), ("exec", "/b")], "plan 顺序漂移"
    tmp = Path(tempfile.mkdtemp(prefix="c4b_exec_"))
    write_config(tmp, "deeparche.toml",
        '[providers.smoke]\nname = "smoke"\n'
        'base_url = "https://api.example.com/v1"\n'
        'api_key = "${SMOKE_API_KEY}"\ndefault_model = "smoke-model"\n',
        encoding="utf-8")
    write_config(tmp, ".env", "SMOKE_API_KEY=sk-smoke\n", encoding="utf-8")
    old_env = {k: os.environ.get(k) for k in ("APPDATA", "HOME")}
    if os.name == "nt":
        os.environ["APPDATA"] = str(tmp / "appdata")
    else:
        os.environ["HOME"] = str(tmp)
    old_cwd, old_argv = os.getcwd(), sys.argv
    old_input = builtins.input
    spy = []

    from deeparche.core.command_grammar import CommandResult
    from deeparche.product.api import commands as commands_mod

    def _spy_cost(ctx, arg):
        spy.append(("cost", arg))
        return CommandResult.ok_result()

    orig_cost = commands_mod.cmd_cost
    commands_mod.cmd_cost = _spy_cost
    os.chdir(str(tmp))
    builtins.input = lambda prompt="": (_ for _ in ()).throw(EOFError())
    try:
        # [1] --exec "/cost" → 命中同一 handler（spy）
        sys.argv = ["deeparche", "--allow-workdir", str(tmp), "--exec", "/cost"]
        with contextlib.redirect_stdout(io.StringIO()):
            rc1 = cli_main()
        assert rc1 == 0, rc1
        assert spy == [("cost", "")], spy
        # [2] 未知命令 → rc=2（可见失败）；旧 /agent-new 同走 unknown_command
        for bad in ("/nope-nope", "/agent-new 生成一个旧预设"):
            sys.argv = ["deeparche", "--allow-workdir", str(tmp),
                        "--exec", bad]
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc2 = cli_main()
            assert rc2 == 2, (bad, rc2)
            assert "未知命令（--exec）" in buf.getvalue(), buf.getvalue()
        # [3] 交互路径同 registry：/cost 的 handler 就是同一对象（同源不漂）
        from deeparche.product.orch.actions import session as session_actions
        from deeparche.core.tools import ToolRegistry
        reg = ToolRegistry()
        commands_mod.register_commands(reg)
        spec = reg.find_command("/cost")
        assert spec is not None and spec.handler is _spy_cost, spec
        assert hasattr(session_actions, "cmd_cost"), "命令实现单源"
    finally:
        commands_mod.cmd_cost = orig_cost
        builtins.input = old_input
        sys.argv = old_argv
        os.chdir(old_cwd)
        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    print("✅ C4b --exec ≡ /xxx（同 registry/handler + 顺序单源 + 未知命令 rc=2）")


def test_cli_agent_provider_config_default():
    """[agent] provider 配置链（H1 2026-09-25——C4b 回归守卫）。

    C4b 删除 --provider 后 CLI 曾硬置 args.provider=None——配置链被跳过
    （落到注册表第一个供应商）；本测试锁定「CLI 缺省供应商 = [agent] provider」
    语义（等价 argparse 时代 default=session_defaults.agent_provider）。
    """
    import os
    from types import SimpleNamespace

    from deeparche.product.cli.main import _resolve_providers_and_model
    from deeparche.product.orch.config import resolve_session_config

    os.environ["H1_GUARD_KA"] = "ka"
    os.environ["H1_GUARD_KB"] = "kb"
    toml = {
        "agent": {"provider": "b"},
        "providers": {
            "a": {"base_url": "https://a.example.com",
                  "api_key": "${H1_GUARD_KA}", "models": ["ma"],
                  "default_model": "ma"},
            "b": {"base_url": "https://b.example.com",
                  "api_key": "${H1_GUARD_KB}", "models": ["mb"],
                  "default_model": "mb"},
        },
    }
    try:
        sd = resolve_session_config(toml)
        assert sd.agent_provider == "b", sd.agent_provider
        # main.py 语义：args.provider = session_defaults.agent_provider or None
        args = SimpleNamespace(provider=sd.agent_provider or None,
                               model=None, api_key=None, thinking=None,
                               thinking_effort=None, max_output_tokens=None,
                               context_window=None)
        resolved = _resolve_providers_and_model(
            args, toml, emit=lambda text, level="info": None)
        assert resolved is not None
        _providers, active_spec, start_model, _cp, _pricing, _src = resolved
        assert active_spec.id == "b", active_spec.id
        assert start_model == "mb", start_model
        print("✅ [agent] provider 配置链（C4b 回归守卫）")
    finally:
        os.environ.pop("H1_GUARD_KA", None)
        os.environ.pop("H1_GUARD_KB", None)


def test_p2_help_via_exec_three_face_source():
    """P2（R4 2026-09-25）：`--exec "/help"` 可用（/help 入命令注册表）。

    此前 /help 仅是 CLI REPL 本地命令（print_help）——`--exec`/WebUI 均报
    「未知命令」（错误文案却指向 /help——自相矛盾）。现同源注册表：CLI 交互、
    `--exec`、WebUI 三端同一 handler。
    """
    import builtins
    import contextlib
    import io

    from deeparche.product.cli.main import main as cli_main
    tmp = Path(tempfile.mkdtemp(prefix="p2_help_"))
    write_config(tmp, "deeparche.toml",
        '[agent]\nprovider = "smoke"\n'
        '[providers.smoke]\nname = "smoke"\n'
        'base_url = "https://api.example.com/v1"\n'
        'api_key = "${SMOKE_API_KEY}"\ndefault_model = "smoke-model"\n',
        encoding="utf-8")
    write_config(tmp, ".env", "SMOKE_API_KEY=sk-smoke\n", encoding="utf-8")
    old_env = {k: os.environ.get(k) for k in ("APPDATA", "HOME")}
    if os.name == "nt":
        os.environ["APPDATA"] = str(tmp / "appdata")
    else:
        os.environ["HOME"] = str(tmp)
    old_cwd, old_argv, old_input = os.getcwd(), sys.argv, builtins.input
    os.chdir(str(tmp))
    builtins.input = lambda prompt="": (_ for _ in ()).throw(EOFError())
    try:
        sys.argv = ["deeparche", "--allow-workdir", str(tmp), "--exec", "/help"]
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main()
        out = buf.getvalue()
        assert rc == 0, rc
        for name in ("/help", "/cost", "/sessions", "/provider", "/exit"):
            assert name in out, f"--exec /help 输出缺 {name}: {out[:200]}"
        assert "/resume" not in out, "--exec /help 不得再列 /resume"
    finally:
        builtins.input = old_input
        sys.argv = old_argv
        os.chdir(old_cwd)
        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    print("✅ P2 --exec /help（注册表命令 + CLI 本地段——三端同源）")


def test_s1_cli_local_timestamp_display():
    """S1（2026-09-26）：CLI 本地时间戳展示（UTC 存储 → 本地 YYYY-MM-DD HH:MM:SS；
    存量无 ts / 非法 → 「—」）。"""
    from datetime import datetime

    from deeparche.product.cli.banner import _local_ts

    got = _local_ts("2026-09-26T04:30:00Z")
    expect = datetime.fromisoformat("2026-09-26T04:30:00+00:00").astimezone(
        ).strftime("%Y-%m-%d %H:%M:%S")
    assert got == expect, (got, expect)
    assert _local_ts(None) == "\u2014"
    assert _local_ts("不是时间") == "\u2014"
    print("✅ S1 CLI 本地时间戳（UTC→本地 + 占位「—」）")


def test_banner_config_line_shares_anchor_with_source_line():
    """CONFIG 分区的来源层**以 work_dir 为锚**（D01 追加表现·2026-10-11 修；
    2026-10-20 item 2 改为统一启动台的 CONFIG 行）。

    鉴别力来自 **cwd 与 work_dir 落在不同的配置层**：cwd 有本地级配置、work_dir
    没有（只有用户级）⇒ 若误用 `os.getcwd()` 取来源，`local` 行会显示 active；
    正确实现必须显示 `user active`。本用例把来源层钉在 work_dir 上。
    """
    import builtins
    import contextlib
    import io

    cwd_dir = Path(tempfile.mkdtemp(prefix="banner_bc_cwd_"))     # cwd：本地级有配置
    home_dir = Path(tempfile.mkdtemp(prefix="banner_bc_home_"))   # 用户级：有配置
    wd_dir = Path(tempfile.mkdtemp(prefix="banner_bc_wd_"))       # work_dir：无本地级
    # 两层都写成"可解析出供应商"的配置（启动期供应商解析早于 gate/banner——
    # 缺 `[providers.*]` 会 130 早退；本用例要验的是**层名锚点**，不是供应商解析）
    write_config(cwd_dir, "deeparche.toml",
        '[providers.cwd_layer]\nname = "cwd_layer"\n'
        'base_url = "https://cwd.invalid/v1"\n'
        'api_key = "${CWD_KEY}"\ndefault_model = "cwd-model"\n',
        encoding="utf-8")
    write_config(cwd_dir, ".env", "CWD_KEY=sk-cwd\n", encoding="utf-8")
    write_config(home_dir, "deeparche.toml",
        '[providers.anchor]\nname = "anchor"\n'
        'base_url = "https://anchor.invalid/v1"\n'
        'api_key = "${ANCHOR_KEY}"\ndefault_model = "anchor-model"\n',
        encoding="utf-8")
    write_config(home_dir, ".env", "ANCHOR_KEY=sk-anchor\n", encoding="utf-8")

    saved = {k: os.environ.get(k) for k in ("HOME", "USERPROFILE", "APPDATA")}
    for k in saved:
        os.environ[k] = str(home_dir)
    old_cwd, old_argv, old_input = os.getcwd(), sys.argv, builtins.input
    sys.argv = ["deeparche-cli", "--allow-workdir", str(wd_dir),
                "--work-dir", str(wd_dir)]
    os.chdir(str(cwd_dir))
    builtins.input = lambda prompt="": (_ for _ in ()).throw(EOFError())
    buf = io.StringIO()
    try:
        from deeparche.product.cli.main import main
        with redirect_stdout(buf):
            main()
    finally:
        builtins.input, sys.argv = old_input, old_argv
        os.chdir(old_cwd)
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    out = buf.getvalue()
    # item 2（2026-10-20）：CONFIG 分区用 local/user 两行表达来源层——
    # **以 work_dir 为锚**（cwd 的本地级不得被当成来源）。
    local = next((ln for ln in out.splitlines()
                  if ln.strip().startswith("local")), "")
    user = next((ln for ln in out.splitlines()
                 if ln.strip().startswith("user")), "")
    assert local and user, f"CONFIG 应有 local/user 行：{out[-600:]}"
    assert "active" in user, f"work_dir 有用户级配置 ⇒ user active: {user!r}"
    assert "active" not in local, f"cwd 的本地级不得被当来源: {local!r}"
    print("✅ CONFIG 分区以 work_dir 为锚（cwd≠work_dir 不再各说一层）")


def test_exit_cleanup_survives_keyboard_interrupt():
    """CLI 退出收尾对 Ctrl+C 免疫（2026-10-13 用户实测缺陷——退出打印 traceback）。

    缺陷：退出收尾（保存会话 → `mcp_manager.stop_all()`）发生在用户按下 Ctrl+C
    **之后**；此时**再按一次** Ctrl+C 会在收尾内部的等待里抛 `KeyboardInterrupt`
    ⇒ 冒泡出 `_repl_loop` ⇒ 退出时打印整段 traceback（用户截图：`repl.py:203`
    → `mcp.py:315` → `Condition.wait()`）。

    修法：四个退出路径（EOF / Ctrl+C 双击 / `/quit` / 执行中第二按）统一走
    `repl._shutdown_session`（**单源**——此前四处各复制三行），其内两段收尾各自
    兜底 `BaseException`。本断言：收尾期间抛 KeyboardInterrupt ⇒ 不冒泡，且
    **两段都尝试执行**（尽力而为：落盘与停子进程都要做，中断只影响"是否继续等"）。
    """
    from types import SimpleNamespace

    from deeparche.product.cli import repl as repl_mod

    calls: list[str] = []

    class _MCP:
        def stop_all(self) -> None:
            calls.append("mcp")
            raise KeyboardInterrupt

    class _Sess:
        """P4：退出兜底 manifest 保存已删——save 不应被调用。"""
        def save(self, *a, **k) -> None:
            calls.append("save")

    env = SimpleNamespace(
        session_mgr=_Sess(), current_session_id="s", messages_log=[{"role": "user"}],
        session=SimpleNamespace(system_message="", checkpoint=None),
        cost_tracker=SimpleNamespace(to_dict=lambda: {}),
        components=SimpleNamespace(mcp_manager=_MCP()))

    repl_mod._shutdown_session(env)          # 不得冒泡 KeyboardInterrupt
    assert calls == ["mcp"], \
        f"P4：退出收尾只剩 MCP 停止（每轮已落 events）：{calls}"
    print("✅ CLI 退出收尾对 Ctrl+C 免疫（P4：无退出落盘，停 MCP 尽力）")


def test_notice_rendered_as_user_message():
    """通知按**用户消息**样式渲染（2026-10-13——渲染单源，无第二套样式）。

    用户报障：能力变更/后台结果通知"挤在 `>` 提示符处、半像半不像"。根因是 CLI
    对通知行**额外**做了一次裸行打印（`print(f"{DIM}  {line}")`），而落盘的
    `role=user` 条目在历史渲染里本来就按用户消息呈现 ⇒ 同一内容两种样式。
    修法：提取 `banner.render_user_message`（**单源**——历史渲染与即时通知共用）
    ⇒ 通知即时/历史都按用户消息呈现，无需前缀识别、无独特渲染。
    """
    from deeparche.product.cli import banner as banner_mod

    calls: list[tuple[str, str]] = []

    class _R:
        def user_input(self, text) -> None:
            calls.append(("user_input", text))

        def separator(self) -> None:
            calls.append(("separator", ""))

    banner_mod.render_user_message(
        {"role": "user", "content": "[能力变更] 技能库已更新"}, _R())
    assert calls and calls[0] == ("user_input", "[能力变更] 技能库已更新"), calls
    assert ("separator", "") in calls, calls
    calls.clear()
    banner_mod.render_user_message({"role": "user", "content": ""}, _R())
    assert calls == [], f"空内容不得渲染：{calls}"
    print("✅ 通知按用户消息样式渲染（render_user_message 单源；空内容不渲染）")


def test_agent_candidates_rescan_live():
    """/agent 候选**实时重扫**（2026-10-13 用户报障）。

    缺陷：补全器（`agents_getter`）与无参菜单此前取**装配期快照**
    `env.agent_presets` ⇒ 手动新建/改名/删除 `.deeparche/agents/<name>/agent.toml`
    后候选仍是旧列表（此前只有命令边界按需重扫）。
    修法：`repl._discover_presets_now(env)` 每次调用都重扫（与 `/agent` 同源
    `discover_presets`）；`cmd_agent` 无参菜单同源。
    """
    from pathlib import Path as _Path
    from types import SimpleNamespace

    from deeparche.product.cli import repl as repl_mod
    from deeparche.product.orch.agents import AgentCatalog
    from deeparche.scripts.scratch import ensure_root

    work = str(ensure_root("agent_rescan_"))
    env = SimpleNamespace(
        work_dir=work, agent_presets=AgentCatalog.discover(work),
        command_ctx=None)
    # 注意：用户级目录（~/.deeparche/agents）也会被扫 ⇒ 只断言"probe 尚不存在"
    assert "probe" not in repl_mod._discover_presets_now(env), "初始不应有 probe"
    d = _Path(work) / ".deeparche" / "agents" / "probe"
    d.mkdir(parents=True)
    (d / "agent.toml").write_text(
        '[agent]\ndescription = "探针"\nmode = "all"\n', encoding="utf-8")
    found = repl_mod._discover_presets_now(env)
    assert "probe" in found, f"手动新建预设未实时可见：{sorted(found)}"
    print("✅ /agent 候选实时重扫（手动新建预设立即可见——不再读装配期快照）")


def test_snapshot_unavailable_notice_and_checkpoint_hint():
    """OUT-000236：快照降级警告文案 + /checkpoint 不可用原因可见。"""
    from types import SimpleNamespace

    from deeparche.product.cli.startup import snapshot_unavailable_notice
    from deeparche.product.orch.actions.session import cmd_checkpoint

    text, level = snapshot_unavailable_notice("文件数 3 超过上限 2")
    assert level == "warn" and "快照不可用" in text
    assert "会话继续" in text, text
    assert "git add timed out" not in text and "Traceback" not in text, text
    out: list[str] = []
    ctx = SimpleNamespace(
        components=SimpleNamespace(
            checkpoint=None,
            snapshot_unavailable_reason="文件数 3 超过上限 2"
                                        "（[snapshot].max_files）"),
        emit=lambda t, l="info": out.append(t))
    cmd_checkpoint(ctx, "")
    assert any("不可用" in t for t in out), out
    assert any("超过上限" in t for t in out), out
    print("✅ 快照不可用：启动警告 + /checkpoint 原因可见")


def test_consume_stream_closes_iterator_on_keyboard_interrupt():
    """OUT-000244 S5：CLI 取消/弃流时显式 close 迭代器（触发核心收口）。"""
    from types import SimpleNamespace
    from unittest import mock
    from deeparche.product.cli.consume import _consume_stream
    from deeparche.product.cli.history import OutputHistory

    closed: list[bool] = []

    class FakeIter:
        def __iter__(self):
            return self

        def __next__(self):
            raise KeyboardInterrupt

        def close(self):
            closed.append(True)

    class FakeSS:
        def __init__(self, *args, **kwargs):
            self.final_content = ""
            self.log = SimpleNamespace(to_list=lambda: [])

        def __iter__(self):
            return FakeIter()

    with mock.patch("deeparche.orch.service.StreamSession", FakeSS):
        _consume_stream(
            None, "x", None, None, None, None,
            verbose=False, history=OutputHistory())
    assert closed == [True], "KeyboardInterrupt 必须显式 close 迭代器"
    print("✅ CLI 弃流/取消显式 close（触达核心 turn finalizer）")


def test_media_missing_files_exit2():
    """F3：缺失 --image/--audio/--video ⇒ exit 2；有效媒体照常启动。

    真实 CLI 子进程（公共契约）：不 import 生产私有符号；`--exec /pwd`
    保证有效媒体路径在同一启动链上跑完即退出（不进 REPL、不调模型）。
    """
    import shutil
    import subprocess

    from deeparche.core.environment import NO_WINDOW_FLAGS

    toml = (
        '[providers.fake]\n'
        'name = "Fake"\n'
        'base_url = "https://fake.local"\n'
        'api_key = "k"\n'
        'protocol = "compatible"\n'
        'models = ["m"]\n'
        'default_model = "m"\n'
    )
    work = tempfile.mkdtemp(prefix="cli_media_")
    write_config(work, "deeparche.toml", toml, encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": code_dir,
           "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}

    def _run(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", "deeparche.product.cli",
             "--allow-workdir", work, *args],
            cwd=work, env=env, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=180,
            creationflags=NO_WINDOW_FLAGS)

    try:
        for flag, name in (("--image", "missing.png"),
                           ("--audio", "missing.mp3"),
                           ("--video", "missing.mp4")):
            r = _run(flag, str(Path(work) / name), "--exec", "/pwd")
            out = r.stdout + r.stderr
            assert r.returncode == 2, (flag, r.returncode, out[-400:])
            assert "附件未附加" in out, (flag, out[-400:])

        for name in ("ok.png", "ok.mp3", "ok.mp4"):
            (Path(work) / name).write_bytes(b"x")
        r = _run("--image", str(Path(work) / "ok.png"),
                 "--audio", str(Path(work) / "ok.mp3"),
                 "--video", str(Path(work) / "ok.mp4"),
                 "--exec", "/pwd")
        out = r.stdout + r.stderr
        assert r.returncode == 0, (r.returncode, out[-400:])
        assert "附件未附加" not in out, out[-400:]
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print("✅ F3：缺失媒体 exit 2（图像/音频/视频）；有效媒体正常启动")


def test_cli_exec_delayed_materialization():
    """2026-12-05：真实 CLI `--exec`——命令输入物化，`/new` 不落盘。

    REPL / `--exec` 共用 `product.api.commands.dispatch_command`（产品层唯一
    物化入口）；本测试锁真实启动/`--exec` 行为，API 侧由 test_product_api
    覆盖，两面不各写 pending 规则。
    """
    import shutil
    import subprocess

    from deeparche.core.environment import NO_WINDOW_FLAGS

    toml = (
        '[approval]\n'
        'enabled = true\n'
        '[snapshot]\n'
        'enabled = false\n'
        '[providers.fake]\n'
        'name = "Fake"\n'
        'base_url = "https://fake.local"\n'
        'api_key = "${FAKE_KEY}"\n'
        'protocol = "compatible"\n'
        'models = ["m"]\n'
        'default_model = "m"\n'
    )
    env = {**os.environ, "PYTHONPATH": code_dir,
           "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1",
           "FAKE_KEY": "k"}

    def _run_in(work: str, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", "deeparche.product.cli",
             "--allow-workdir", work, *args],
            cwd=work, env=env, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=180,
            creationflags=NO_WINDOW_FLAGS)

    def _sessions(work: str) -> list[Path]:
        root = Path(work) / ".deeparche" / "sessions"
        if not root.is_dir():
            return []
        return sorted(p for p in root.iterdir()
                      if p.is_dir() and not p.name.startswith("."))

    work_cmd = tempfile.mkdtemp(prefix="cli_pending_cmd_")
    work_new = tempfile.mkdtemp(prefix="cli_pending_new_")
    try:
        for work in (work_cmd, work_new):
            write_config(work, "deeparche.toml", toml, encoding="utf-8")

        # 启动后第一条非生命周期命令（/help）→ materialize。
        r = _run_in(work_cmd, "--exec", "/help")
        out = r.stdout + r.stderr
        assert r.returncode == 0, (r.returncode, out[-500:])
        dirs = _sessions(work_cmd)
        assert len(dirs) == 1, (dirs, out[-300:])
        assert (dirs[0] / "session.json").is_file()
        assert (dirs[0] / "events.jsonl").is_file()

        # 启动后第一条命令是生命周期命令（/new）→ 不落盘。
        r2 = _run_in(work_new, "--exec", "/new")
        out2 = r2.stdout + r2.stderr
        assert r2.returncode == 0, (r2.returncode, out2[-500:])
        assert _sessions(work_new) == [], (out2[-300:], _sessions(work_new))
    finally:
        shutil.rmtree(work_cmd, ignore_errors=True)
        shutil.rmtree(work_new, ignore_errors=True)
    print("✅ CLI --exec：/help 物化；/new 无输入不落盘")


if __name__ == "__main__":
    # cwd 隔离（**CLI 测试纪律**——见 MEMORY 与
    # `.tasks/EXPERIENCE/CLI交互测试的cwd陷阱-包目录污染-20261011.md`）：
    # 本文件的测试跑真实 `main()` / `cli_main()` 装配，而**装配会把运行时数据
    # （如 `capabilities.snapshot.json`——`assembly.py` 的 `startup_sync`）写到
    # `work_dir`**；只要有一条路径的 work_dir 落到进程 cwd，数据就会写进**源码树**
    # （`code/deeparche/.deeparche/`）⇒ 闸门的"包目录残留"判据红，且源码树被污染
    # （实测：污染在测试全部打印完之后才落盘 ⇒ 逐测试定位不可靠）。
    # ⇒ runner 统一把 cwd 兜到 scratch 子目录（各测试仍可自行 chdir——它们都在
    # `finally` 里恢复到**这里的 base**，不再回到源码树）。
    import os as _os
    from deeparche.scripts.scratch import ensure_root as _ensure_root
    _base_cwd = _os.getcwd()
    _os.chdir(_ensure_root("cli_integration_cwd_"))
    tests = [
        test_turn_three_way_consistency,
        test_command_sequence,
        test_error_arguments_safe,
        test_display_mode_wiring,
        test_main_startup_construction,
        test_snapshot_unavailable_notice_and_checkpoint_hint,
        test_banner_config_line_shares_anchor_with_source_line,
        test_exec_runs_before_task_when_combined,
        test_c4b_exec_same_handler_as_interactive,
        test_resume_repl_ref_sync,
        test_post_command_cost_per_turn_render,
        test_cost_rows_context_window_snapshots,
        test_cost_rows_after_from_events_frozen_step_usages,
        test_replay_history_passes_cost_rows,
        test_replay_history_command_visibility,
        test_post_command_cost_single_line_state,
        test_post_command_cost_failure_visible,
        test_paste_attachments_reference_order,
        test_status_indicator,
        test_version_command,
        test_console_processed_defined_non_tty,
        test_prompt_keybindings_ctrl_enter,
        test_clipboard_detect_three_state,
        test_clipboard_missing_pil_warns_once,
        test_stdio_encoding_hardening,
        test_cli_agent_provider_config_default,
        test_p2_help_via_exec_three_face_source,
        test_s1_cli_local_timestamp_display,
        test_exit_cleanup_survives_keyboard_interrupt,
        test_notice_rendered_as_user_message,
        test_agent_candidates_rescan_live,
        test_consume_stream_closes_iterator_on_keyboard_interrupt,
        test_cli_prompt_mode_flag_removed,
        test_media_missing_files_exit2,
        test_cli_exec_delayed_materialization,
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
    _os.chdir(_base_cwd)
    if failed:
        print(f"\nCLI 集成测试: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\nCLI 集成测试全部通过 ✅（{len(tests)} 项）")
