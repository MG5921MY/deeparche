#!/usr/bin/env python3
"""
api 层测试套件（2026-08-05——四层架构核心的专项测试覆盖）。

覆盖模块：
- api/events.py：DisplayEvent 协议（类型常量 + 事件字段）
- api/log.py：SessionLog 消息日志（统一字段规范）
- api/stream.py：StreamSession 统一消费器（过滤/计时/收集/规范化）
- api/contract.py：渲染安全契约（转义/截断）
- api/approval.py：审批决策服务（remember 规则/降级/审计/上限）
- api/turn.py：回合收尾服务（入库/取消/快照/标题/保存）
- api/commands.py：命令注册表（注册/查找/别名/分发冒烟）

运行：python tests/test_api.py
"""

import os
import sys
import time

code_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, code_dir)
from deeparche.tests._test_bootstrap import setup_stdout  # 导入即钉扎临时根（.tmp/scratch/）

from deeparche.orch.log import SessionLog
from deeparche.core.tools import ToolRegistry
from deeparche.core.types import CANCELLED_MARKER, StreamEvent, Usage
from deeparche.orch.service import (
    TYPE_DONE,
    TYPE_ERROR,
    TYPE_REASONING,
    TYPE_REASONING_END,
    TYPE_STEP_READY,
    TYPE_TEXT,
    TYPE_TOOL_CALL,
    TYPE_TOOL_RESULT,
    DisplayEvent,
    StreamSession,
)
from deeparche.product.api.commands import CommandContext, register_commands

# ============================================================
# 1. events.py——DisplayEvent 协议
# ============================================================

def test_display_event_protocol():
    """DisplayEvent 字段完整（展示层唯一消费契约）。"""
    ev = DisplayEvent(type=TYPE_TEXT, delta="你好", first_chunk=True)
    assert ev.type == TYPE_TEXT and ev.delta == "你好" and ev.first_chunk is True
    # 类型常量齐备
    for t in (TYPE_REASONING, TYPE_TEXT, TYPE_TOOL_CALL, TYPE_TOOL_RESULT,
              TYPE_DONE, TYPE_ERROR, TYPE_STEP_READY):
        assert isinstance(t, str) and t
    # extra 预留扩展
    ev2 = DisplayEvent(type=TYPE_DONE, content="x", extra={"finish_reason": "length"})
    assert ev2.extra["finish_reason"] == "length"
    print("✅ DisplayEvent 协议（类型常量 + 字段 + extra）")


def test_stream_step_ready_display_event():
    """G1-G6：step_ready 转换 → DisplayEvent（不返回 []；无 cost/pricing）。"""
    usage = Usage(input_tokens=7, output_tokens=3, calls=1)
    loop = FakeLoop([
        StreamEvent(type="step_ready", usage=usage, extra={
            "step_id": "evt-1:0", "step_index": 0,
            "assistant_event_id": "evt-1", "turn_id": None}),
        StreamEvent(type="done", content="ok", usage=usage),
    ])
    ss = StreamSession(loop, "hi")
    evs = list(ss)
    steps = [e for e in evs if e.type == TYPE_STEP_READY]
    assert len(steps) == 1, [e.type for e in evs]
    ev = steps[0]
    assert ev.step_id == "evt-1:0" and ev.step_index == 0
    assert ev.assistant_event_id == "evt-1"
    assert ev.turn_id is None
    assert ev.usage is usage
    assert ev.cost is None, "step_ready 不得携带成本投影"
    assert evs[-1].type == TYPE_DONE
    print("✅ step_ready → DisplayEvent（引用字段 + 单次 usage；无 cost）")


# ============================================================
# 2. log.py——SessionLog 消息日志
# ============================================================

def test_session_log_structure():
    """SessionLog 消息结构（统一字段——/revert /sessions resume 数据源）。"""
    log = SessionLog()
    log.append_user("你好")
    log.append_tool_call("t1", "file_read", {"path": "a.py"}, reasoning="想")
    log.append_tool_result("t1", "file_read", "内容")
    log.append_assistant("完成", reasoning="想", has_tool_calls=False)
    entries = log.to_list()
    assert entries[0] == {"role": "user", "content": "你好"}
    assert entries[1]["role"] == "assistant"
    assert entries[1]["reasoning_content"] == "想"  # 统一 reasoning_content 字段
    tc = entries[1]["tool_calls"][0]
    assert tc["function"]["name"] == "file_read"
    assert tc["function"]["arguments"] == '{"path": "a.py"}'  # JSON 序列化
    assert entries[2] == {"role": "tool", "tool_call_id": "t1",
                          "name": "file_read", "content": "内容"}
    assert entries[3]["role"] == "assistant" and entries[3]["content"] == "完成"
    # 扩展/迭代
    log2 = SessionLog()
    log2.extend(entries)
    assert len(log2) == 4
    assert list(log2) == entries
    print("✅ SessionLog 消息日志（统一结构 + extend/迭代）")


# ============================================================
# 3. stream.py——StreamSession 统一消费器
# ============================================================

class FakeLoop:
    """fake AgentLoop——run_stream 产出预置事件序列。"""

    def __init__(self, events):
        self._events = events

    def run_stream(self, user_input, media_parts=None):
        for e in self._events:
            yield e


def test_stream_reasoning_to_text():
    """reasoning → text：reasoning_end 前置 + first_chunk + 过滤。"""
    loop = FakeLoop([
        StreamEvent(type="reasoning", delta="思考一"),
        StreamEvent(type="reasoning", delta="思考二"),
        StreamEvent(type="text", delta="正文"),
    ])
    ss = StreamSession(loop, "hi")
    evs = list(ss)
    assert evs[0].type == TYPE_REASONING and evs[0].delta == "思考一"
    assert evs[1].type == TYPE_REASONING and evs[1].delta == "思考二"
    assert evs[2].type == TYPE_REASONING_END  # 思考→正文转换标记
    assert evs[3].type == TYPE_TEXT and evs[3].first_chunk is True
    assert evs[3].delta == "正文"
    assert ss.final_content == "正文"
    assert ss.reasoning_text == "思考一思考二"
    print("✅ StreamSession reasoning→text（reasoning_end + first_chunk + 收集）")


def test_stream_tool_flow():
    """tool_call/tool_result：reasoning_end + 消息收集 + 统一 duration_ms。"""
    loop = FakeLoop([
        StreamEvent(type="reasoning", delta="想"),
        StreamEvent(type="tool_call", tool_name="file_read",
                    tool_arguments={"path": "a.py"}, tool_call_id="t1"),
        StreamEvent(type="tool_result", tool_name="file_read",
                    tool_call_id="t1", tool_result="内容", tool_status="ok",
                    duration_ms=12),
    ])
    ss = StreamSession(loop, "hi")
    evs = list(ss)
    assert evs[0].type == TYPE_REASONING and evs[0].delta == "想"
    assert evs[1].type == TYPE_REASONING_END  # 思考→工具转换标记
    assert evs[2].type == TYPE_TOOL_CALL
    assert evs[2].tool_call_id == "t1"
    assert evs[3].type == TYPE_TOOL_RESULT
    assert evs[3].tool_status == "ok" and evs[3].duration_ms == 12
    assert not hasattr(evs[3], "elapsed"), "不得保留旧端到端 elapsed"
    # 消息收集（tool 消息 + assistant tool_call 带 reasoning）
    entries = ss.log.to_list()
    assert entries[0]["role"] == "assistant" and entries[0]["tool_calls"]
    assert entries[0]["reasoning_content"] == "想"
    assert entries[1]["role"] == "tool" and entries[1]["tool_call_id"] == "t1"
    print("✅ StreamSession 工具流（reasoning_end + 消息收集 + 计时）")


def test_stream_confirm_and_done():
    """confirm_request（reasoning_end 前置）+ done（finish_reason + 过滤残留）。"""
    loop = FakeLoop([
        StreamEvent(type="reasoning", delta="想"),
        StreamEvent(type="confirm_request", tool_name="shell_execute",
                    tool_arguments={"command": "dir"}, reason="工作区外"),
        StreamEvent(type="done", content="完成", usage=Usage(input_tokens=10),
                    finish_reason="length"),
    ])
    ss = StreamSession(loop, "hi")
    evs = list(ss)
    assert evs[0].type == TYPE_REASONING and evs[0].delta == "想"
    assert evs[1].type == TYPE_REASONING_END
    assert evs[2].type == "confirm_request"
    assert evs[2].reason == "工作区外"
    assert evs[3].type == TYPE_DONE
    assert evs[3].content == "完成"
    assert evs[3].extra["finish_reason"] == "length"
    assert ss.final_content == "完成"
    print("✅ StreamSession confirm_request + done（finish_reason 透传）")


def test_stream_error_and_flush():
    """error 事件 + 异常路径 + 过滤残留 flush。"""
    loop = FakeLoop([StreamEvent(type="error", delta="LLM 挂了")])
    ss = StreamSession(loop, "hi")
    evs = list(ss)
    assert any(e.type == TYPE_ERROR for e in evs)

    class BoomLoop:
        def run_stream(self, user_input, media_parts=None):
            raise RuntimeError("内核炸了")
            yield  # pragma: no cover

    ss2 = StreamSession(BoomLoop(), "hi")
    evs2 = list(ss2)
    assert evs2 and evs2[-1].type == TYPE_ERROR and "内核炸了" in evs2[-1].delta
    print("✅ StreamSession error/异常路径")


def test_stream_env_filter():
    """EnvDetailsFilter 过滤（环境泄漏防护——api 内置）。"""
    loop = FakeLoop([
        StreamEvent(type="text", delta="正常内容"),
        StreamEvent(type="text", delta="<environment_details>"),
        StreamEvent(type="text", delta="敏感信息</environment_details>"),
        StreamEvent(type="text", delta="继续"),
    ])
    ss = StreamSession(loop, "hi")
    evs = list(ss)
    joined = "".join(e.delta for e in evs if e.type == TYPE_TEXT)
    assert "正常内容" in joined and "继续" in joined
    assert "environment_details" not in joined
    print("✅ StreamSession 环境泄漏过滤")


def test_stream_env_filter_context_sync():
    """done 后以过滤文本回写 context 最后 assistant turn（落库/内存一致）。

    背景（第四轮审计 P2 遗留）：落库走 final_content（过滤后），而 loop
    已在内存中用原始文本 add_assistant——resume 后历史字节与原会话不一致。
    修复：done 后同步（reasoning 保留）；取消轮（CANCELLED_MARKER）不触碰。
    """
    from deeparche.core.types import CANCELLED_MARKER, Part, Turn

    class FakeCtx:
        def __init__(self):
            self.turns = [Turn(role="assistant", parts=[
                Part(type="reasoning", text="想"),
                Part(type="text", text="正常回答\n<environment_details>\nOS: Windows\n</environment_details>"),
            ])]

        def set_assistant_text(self, text):
            t = self.turns[-1]
            t.parts = [p for p in t.parts if p.type != "text"] + [
                Part(type="text", text=text)]

    class FakeLoop2:
        def __init__(self):
            self.context = FakeCtx()

        def run_stream(self, user_input, media_parts=None):
            yield StreamEvent(type="text", delta="正常回答")
            yield StreamEvent(type="text", delta="\n<environment_details>\n")
            yield StreamEvent(type="text", delta="OS: Windows\n</environment_details>")
            yield StreamEvent(type="done",
                              content="正常回答\n<environment_details>\nOS: Windows\n</environment_details>",
                              usage=Usage(input_tokens=10), finish_reason="stop")

    loop = FakeLoop2()
    ss = StreamSession(loop, "hi")
    list(ss)
    assert "<environment_details>" not in ss.final_content
    turn = loop.context.turns[-1]
    assert turn.text == ss.final_content, "内存 turn 应与落库（过滤后）一致"
    assert any(p.type == "reasoning" and p.text == "想" for p in turn.parts), \
        "reasoning 片段应保留"

    # 取消轮：CANCELLED_MARKER 不触碰内存 turn
    class FakeLoop3:
        def __init__(self):
            self.context = FakeCtx()

        def run_stream(self, user_input, media_parts=None):
            yield StreamEvent(type="text", delta="部分")
            yield StreamEvent(type="done", content=CANCELLED_MARKER, finish_reason="")

    loop3 = FakeLoop3()
    original = loop3.context.turns[-1].text
    ss3 = StreamSession(loop3, "hi")
    list(ss3)
    assert loop3.context.turns[-1].text == original, "取消轮不应改写内存 turn"

    # 多轮（叙述+工具）：同步源是 done content（本轮）——不混入跨轮累积值
    class FakeCtxMulti:
        def set_assistant_text(self, text):
            t = self.turns[-1]
            t.parts = [p for p in t.parts if p.type != "text"] + [
                Part(type="text", text=text)]

        def __init__(self):
            self.turns = [
                Turn(role="assistant", parts=[
                    Part(type="text", text="我先读一下相关文件。"),
                    Part(type="tool_call", tool_name="file_read",
                         tool_arguments={"path": "a.py"}, tool_call_id="t1"),
                ]),
                Turn(role="assistant", parts=[
                    Part(type="text",
                         text="完成\n<environment_details>\nOS: Windows\n</environment_details>"),
                ]),
            ]

    class FakeLoop4:
        def __init__(self):
            self.context = FakeCtxMulti()

        def run_stream(self, user_input, media_parts=None):
            yield StreamEvent(type="text", delta="我先读一下相关文件。")
            yield StreamEvent(type="tool_call", tool_name="file_read",
                              tool_arguments={"path": "a.py"}, tool_call_id="t1")
            yield StreamEvent(type="tool_result", tool_name="file_read",
                              tool_call_id="t1", tool_result="内容", tool_status="ok")
            yield StreamEvent(type="text", delta="完成")
            yield StreamEvent(type="text", delta="\n<environment_details>\nOS: Windows\n</environment_details>")
            yield StreamEvent(type="done",
                              content="完成\n<environment_details>\nOS: Windows\n</environment_details>",
                              usage=Usage(input_tokens=10), finish_reason="stop")

    loop4 = FakeLoop4()
    ss4 = StreamSession(loop4, "hi")
    list(ss4)
    last_turn = loop4.context.turns[-1]
    assert "<environment_details>" not in last_turn.text
    assert last_turn.text == "完成\n", \
        f"最后 turn 应只含本轮过滤文本（不混入中间叙述）: {last_turn.text!r}"
    assert "我先读一下" in loop4.context.turns[0].text, "中间轮叙述不受影响"
    print("✅ StreamSession env 过滤 → context 同步（落库/内存一致 + 取消不触碰）")


# ============================================================
# 4. contract.py——渲染安全契约
# ============================================================

def test_contract_escape_and_truncate():
    """escape_markup（TUI 防 MarkupError）+ truncate（资源防护）。"""
    from deeparche.orch.service.contract import escape_markup, truncate
    escaped = escape_markup("含 [危险] 内容 [/]")
    # rich.markup.escape：`[` → `\[`（`]` 单独出现无解析意义不转义）——
    # 原样显示不解析（MarkupError 防护）
    assert "\\[" in escaped
    assert "危险" in escaped  # 内容保留
    assert escape_markup("") == ""
    t = truncate("x" * 5000, max_chars=100)
    assert len(t) == 100 + len("... [已截断]")
    assert truncate("短", max_chars=100) == "短"
    assert truncate(None) == ""
    print("✅ contract 渲染安全（转义 + 截断）")


# ============================================================
# 5. approval.py——审批决策服务
# ============================================================

def test_approval_remember_rules():
    """审批决策（2026-08-25 权限内核 v3——旧 apply_decision 机制已删除——
    remember 语义迁移至 PermissionService reply 的 approve_prefix/
    approve_session——核心覆盖见 test_permission.py——此处验证审计日志保持）。"""
    from deeparche.product.orch.approval import log_audit
    tmp = time.strftime("%Y%m%d%H%M%S")
    audit_dir = os.path.join(os.environ.get("TEMP", "/tmp"), f"audit_{tmp}")
    os.makedirs(audit_dir, exist_ok=True)
    old = os.getcwd()
    os.chdir(audit_dir)
    try:
        log_audit(audit_dir, "file_write", "approve", '{"path": "a.py"}',
                  approver="user")
        log_path = os.path.join(audit_dir, ".deeparche", "audit.log")
        assert os.path.isfile(log_path)
        content = open(log_path, encoding="utf-8").read()
        assert "file_write" in content and "approve" in content
    finally:
        os.chdir(old)
    print("✅ 审批审计（v3 log_audit——决策记录落盘）")


# ============================================================
# 6. turn.py——回合收尾服务
# ============================================================

def test_turn_finalize():
    """finalize_turn：入库（user/tool/assistant）+ 取消 + 保存。"""
    from deeparche.orch.turn import finalize_turn, prepare_turn

    class FakeCheckpoint(dict):
        """checkpoint 替身（dict 语义——finalize_turn 会写中断标记/清键）。"""

        def __init__(self):
            super().__init__({"revert_stack": [], "name": None})

    class FakeSession:
        def __init__(self):
            self.checkpoint = FakeCheckpoint()
            self.system_message = "sys"

    class FakeArgs:
        auto_title = False

    class FakeComponents:
        checkpoint = None
        llm = None

    # P4 复核（选项 A）：真实事件存储 + journal——不再用 fake save 证明落盘。
    import tempfile
    from pathlib import Path

    from deeparche.core.context import ContextManager
    from deeparche.core.types import CANCELLED_MARKER, Part, Turn
    from deeparche.orch.event_journal import EventJournal
    from deeparche.orch.session import FileSessionStore

    store = FileSessionStore(
        sessions_dir=Path(tempfile.mkdtemp(prefix="api_turn_")) / "sessions")
    ctx1 = ContextManager(system_message="sys")
    j1 = EventJournal(store.sessions_dir, "s1")
    ctx1.attach_event_journal(j1)
    ctx1.ensure_epoch("sys", [])
    ctx1.add_user("你好")
    ctx1.add_assistant(Turn(role="assistant", parts=[
        Part(type="reasoning", text="想"), Part(type="text", text="回复")]))
    log = []
    cancelled = finalize_turn(
        messages_log=log, user_input="你好", content="回复", reasoning_text="想",
        tool_msgs=[],
        session=FakeSession(), session_mgr=store, current_session_id="s1",
        components=FakeComponents(), cost_tracker=None, args=FakeArgs(),
        context=ctx1)
    assert cancelled is False
    from deeparche.product.orch.transcript_view import refresh_messages_log
    refresh_messages_log(ctx1, log)
    assert len(log) == 2
    # S1（2026-09-26）：事件 ts（ISO8601 UTC 显式 Z）
    import re as _re
    assert log[0]["role"] == "user" and log[0]["content"] == "你好"
    assert _re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z",
                         str(log[0].get("ts") or "")), log[0].get("ts")
    assert log[1]["reasoning_content"] == "想"
    ctx1.flush_event_journal()
    assert store.load_window("s1") is not None, "回合后应落事件索引"
    # 取消轮次（2026-08-17 取消数据保存）：中间产物入库 + stopped 标记 +
    # 保存（此前仅 user 入库——思考/工具产物丢失）
    log2 = []
    c_ctx = ContextManager(system_message="sys")
    j2 = EventJournal(store.sessions_dir, "s2")
    c_ctx.attach_event_journal(j2)
    c_ctx.ensure_epoch("sys", [])
    # context 带已入库的中间产物（loop 取消分支 add 的 assistant turn）
    c_ctx.add_user("q")
    c_ctx.add_assistant(Turn(role="assistant", parts=[
        Part(type="reasoning", text="中断前的思考"),
        Part(type="text", text="中断前的部分回复")]))
    c2 = finalize_turn(
        messages_log=log2, user_input="q", content=CANCELLED_MARKER, reasoning_text="",
        tool_msgs=[], session=FakeSession(), session_mgr=store,
        current_session_id="s2", components=FakeComponents(),
        cost_tracker=None, args=FakeArgs(), context=c_ctx)
    assert c2 is True
    _aid = c_ctx.turns[-1].event_id
    c_ctx.append_control("sys_turn_meta", {
        "target_event_id": _aid, "stopped": True, "duration_ms": 1},
        critical=True)
    refresh_messages_log(c_ctx, log2)
    assert log2[0]["role"] == "user"
    assert log2[1]["role"] == "assistant" and log2[1].get("stopped") is True, \
        f"取消轮应保留中间产物 + stopped 标记: {log2}"
    assert "中断前的部分回复" in log2[1]["content"], log2[1]
    c_ctx.flush_event_journal()
    assert store.load_window("s2") is not None, "取消轮应落事件索引（resume 可见）"
    # prepare_turn（无回退栈 → 0）
    n = prepare_turn(messages_log=[], checkpoint=FakeCheckpoint(),
                     context=type("C", (), {"turns": None})())
    assert n == 0
    print("✅ turn 回合收尾（入库/取消/准备）")


# ============================================================
# 7. commands.py——命令注册表
# ============================================================

def test_command_registry():
    """命令注册表（2026-08-26 分离注册重建）：ToolRegistry 统一管理——
    add_command 注册/查找/幂等替换（重复注册不抛错——新定义生效）。"""
    reg = ToolRegistry()
    register_commands(reg)
    names = [s.name for s in reg.list_commands()]
    # 32 = 上述 30 + /pending + /decide（2026-10-10 T3-P1 命令式审批面：非 TTY 下由用户/主代理/其他 agent 经命令作答）
    # 注：`/goal`（P3）**不在本表**——它是能力命令，由 goal pack 与工具同源注册
    # （与 /skills /mcp 同族；见 tests/test_goal_pack.py 的"pack 自持 /goal"断言）。
    # 2026-11-01：35 = 34 + /cleanup（PLAN-000073 请求投影历史清理）
    # 2026-11-06 OUT-000137：/font 随 archived WebUI 归档 ⇒ 34
    # 2026-11-30 S4：独立 /resume 命令移除（/sessions 唯一命名空间）⇒ 32
    # 2026-12-01：/revert-undo 并入 /revert undo ⇒ 31；删除 /agent-new ⇒ 30
    # 2026-12-02 P4：/reload 收编为全局 always-on 业务命令 ⇒ 31
    # 2026-12-06 PLAN-000399：/fork /revert 并入 /sessions 命名空间 ⇒ 29
    assert len(names) == 29, f"业务命令应 29 个（实际 {len(names)}）"
    for n in ("/help", "/approval", "/workspace", "/agent",
              "/sessions", "/save", "/provider", "/model", "/thinking",
              "/checkpoint", "/checkpoints",
              "/diff", "/cost", "/max-turns", "/name",
              "/compact", "/config", "/reload"):
        assert n in names, f"缺命令 {n}"
    assert "/persistent" not in names, "迁出命令不应在 api 业务命令"
    assert "/subagent-cancel" not in names, "迁出命令不应在 api 业务命令"
    assert "/resume" not in names, "独立 /resume 命令已移除（/sessions 唯一命名空间）"
    assert "/fork" not in names, "旧 /fork 已移除（/sessions fork）"
    assert "/revert" not in names, "旧 /revert 已移除（/sessions revert）"
    assert "/revert-undo" not in names, "旧 /revert-undo 已移除（/sessions revert undo）"
    assert "/agent-new" not in names, "旧 /agent-new 已移除（入口 /agent builder）"
    assert reg.find_command("/agent-new") is None, "旧命令必须 unknown_command"
    # 查找（参数剥离 + 大小写不敏感）
    assert reg.find_command("/sessions revert undo 2").name == "/sessions"
    assert reg.find_command("/sessions revert both turn 1").name == "/sessions"
    assert reg.find_command("/fork") is None
    assert reg.find_command("/revert") is None
    assert reg.find_command("/不存在") is None
    # 幂等替换（重复注册不抛错——新定义生效——防重复装配/热重载）
    from deeparche.core.tools import CommandDef
    reg.add_command(CommandDef("/persistent", "重复", lambda ctx, a: None))
    reg.add_command(CommandDef("/persistent", "替换版", lambda ctx, a: None))
    assert reg.find_command("/persistent").help == "替换版", "同名替换应生效"
    print("✅ 命令注册表（ToolRegistry 统一管理——业务命令 + 查找 + 幂等替换）")


def test_command_handlers_simple():
    """简单命令 handler 冒烟（fake ctx——emit 捕获反馈）。"""
    from deeparche.product.api.commands import register_commands

    class FakeSession:
        system_message = "sys"
        checkpoint = {}

    class FakeMgr:
        """事件感知 fake（P4/P1-6：/save 必须有事件 journal + save_index）。"""

        def __init__(self):
            import tempfile
            from pathlib import Path
            from deeparche.orch.session import FileSessionStore
            self._store = FileSessionStore(
                Path(tempfile.mkdtemp(prefix="api_ctx_")) / "sessions")
            self.sessions_dir = self._store.sessions_dir

        def save_index(self, sid, **kw):
            return self._store.save_index(sid, **kw)

        def list_sessions(self):
            return self._store.list_sessions()

    class FakeLoop:
        max_turns = 20

    class FakeTool:
        name = "file_read"
        description = "读取文件"
        read_only = True
        risk_level = "low"

    from deeparche.core.context import ContextManager
    from deeparche.orch.event_journal import EventJournal
    _mgr = FakeMgr()
    _context = ContextManager("sys")
    _journal = EventJournal(_mgr.sessions_dir, "s1")
    _context.attach_event_journal(_journal)

    ctx = CommandContext(
        session_mgr=_mgr, session=FakeSession(), context=_context,
        loop=FakeLoop(), messages_log=[], current_session_id="s1",
        args=type("A", (), {})(),
        tools=type("T", (), {"names": ["file_read"],
                             "list_all": lambda self: [FakeTool()]})(),
    )
    feedback = []
    ctx.emit = lambda t, l="info": feedback.append(t)
    reg = ToolRegistry()
    register_commands(reg)
    # /max-turns 设置
    reg.find_command("/max-turns 5").handler(ctx, "5")
    assert ctx.loop.max_turns == 5
    assert any("max_turns" in f for f in feedback)
    # 路线 A：0 = 不限制；负数拒绝
    feedback.clear()
    reg.find_command("/max-turns 0").handler(ctx, "0")
    assert ctx.loop.max_turns == 0
    assert any("不限制" in f for f in feedback), feedback
    feedback.clear()
    reg.find_command("/max-turns -1").handler(ctx, "-1")
    assert ctx.loop.max_turns == 0 and any(">= 0" in f for f in feedback), feedback
    # /sessions（空）
    feedback.clear()
    reg.find_command("/sessions").handler(ctx, "")
    assert any("没有保存" in f for f in feedback)
    # /save
    feedback.clear()
    reg.find_command("/save").handler(ctx, "")
    assert any("已保存" in f for f in feedback)
    # /name（简单命令——无复杂依赖）
    feedback.clear()
    reg.find_command("/name").handler(ctx, "测试会话")
    assert any("命名" in f or "会话" in f for f in feedback)
    _journal.close()
    print("✅ 简单命令 handler 冒烟（max-turns/sessions/save/name）")


def test_command_context_showcase():
    """CommandContext 展示注入（emit/confirm/select 回调——api 零依赖展示层）。"""
    ctx = CommandContext()
    seen = []
    ctx.emit = lambda t, l="info": seen.append((t, l))
    ctx.emit("反馈", "ok")
    assert seen == [("反馈", "ok")]
    # 默认回调安全（无展示注入不崩溃）
    ctx2 = CommandContext()
    ctx2.emit("x")  # 默认 no-op
    print("✅ CommandContext 展示注入（回调模式）")


def test_command_context_factory_overrides():
    """command_context_from 桥接工厂 overrides 契约（2026-08-15 启动事故回归锁）。

    背景：工厂基参设置 messages_log=[] + main() 又经 overrides 传入
    messages_log → TypeError "multiple values"——main() 启动即崩（回归
    全绿未发现：无测试跑真实 main()）。契约锁定：
    1. messages_log 经 overrides 传入（共享列表本体——身份保留）
    2. current_session_id 由工厂基参取自 assembly（overrides 不重复传）
    3. 标准映射字段全部接线
    """
    from deeparche.product.api.commands import command_context_from

    class FakeLoop:
        pass

    assembly = type("A", (), {
        "loop": FakeLoop(), "context": object(), "session": object(),
        "components": object(), "master_tools": object(), "tools": object(),
        "cost_tracker": object(), "background_runner": None,
        "subagent_mgr": None, "agent_presets": {},
        "default_preset": None, "start_preset": None,
        "agent_prompt_text": "",
        "subagent_configs": {}, "subagent_policy": {},
        "current_session_id": "sess-1",
    })()

    shared_log = [{"role": "user", "content": "hi"}]
    ctx = command_context_from(
        assembly, session_mgr=object(),
        messages_log=shared_log,  # overrides 唯一来源（不再重复报错）
    )
    assert ctx.messages_log is shared_log, "共享列表身份必须保留（REPL 真源同步依赖）"
    assert ctx.current_session_id == "sess-1", "会话 id 由工厂基参取自 assembly"
    assert ctx.loop is assembly.loop and ctx.tools is assembly.tools
    # 无 overrides 的独立用法（第三方展示）——dataclass 默认兜底
    ctx2 = command_context_from(assembly, session_mgr=object())
    assert ctx2.messages_log == [] and ctx2.current_session_id == "sess-1"
    print("✅ command_context_from overrides 契约（messages_log 身份保留 + 无重复关键字）")


# ============================================================
# 8. 回合结束收口（2026-08-18——子代理不空悬：api 层统一语义）
# ============================================================

class FakeSubMgr:
    """记录 finish_subagents 调用的假管理器（保存 cancel_check 契约）。"""

    def __init__(self):
        self.calls = []
        self.cancel_check = None

    def finish_subagents(self, mode, cancel_check=None, timeout=None):
        self.calls.append(mode)
        self.cancel_check = cancel_check
        if mode == "wait":
            # 模拟 wait_all 的轮询契约：cancel_check 为真 = 用户取消等待
            if cancel_check is not None and cancel_check():
                return []
            return ["[后台任务 bg-1 完成] 研究结果"]
        return []


def test_stream_finish_subagents_wait_on_done():
    """回合正常完成（done 非取消）→ finish_subagents("wait")——等待活跃
    后台子代理回传（对齐"主完成=等待所有 fork"）；结果注入 context。"""
    from deeparche.core.context import ContextManager

    class DoneLoop(FakeLoop):
        def __init__(self):
            self._events = [
                StreamEvent(type="done", content="完成",
                            usage=Usage(input_tokens=10), finish_reason="stop"),
            ]
            self._is_cancelled = False
            self.context = ContextManager(system_message="sys")

        @property
        def is_cancelled(self):
            return self._is_cancelled

    loop = DoneLoop()
    mgr = FakeSubMgr()
    ss = StreamSession(loop, "hi", subagent_mgr=mgr)
    list(ss)
    assert mgr.calls == ["wait"], f"正常完成应 wait: {mgr.calls}"
    # C1：子代理回传是持久 NoticeEvent，实时与 resume 同一投影。
    _msgs = loop.context.build_messages(mark_sent=False)
    assert any("研究结果" in (m.get("content") or "") for m in _msgs), _msgs
    print("✅ 回合正常完成 → finish_subagents(wait)（等待回传 + 注入）")


def test_stream_finish_subagents_cancel_on_cancel():
    """回合取消（done=CANCELLED_MARKER）→ finish_subagents("cancel")——
    终止子代理（不空悬——审批/回传不再丢弃）。"""
    from deeparche.core.context import ContextManager

    class CancelledLoop(FakeLoop):
        def __init__(self):
            self._events = [
                StreamEvent(type="done", content=CANCELLED_MARKER,
                            usage=Usage(input_tokens=10)),
            ]
            self._is_cancelled = True
            self.context = ContextManager(system_message="sys")

        @property
        def is_cancelled(self):
            return self._is_cancelled

    mgr = FakeSubMgr()
    ss = StreamSession(CancelledLoop(), "hi", subagent_mgr=mgr)
    list(ss)
    assert mgr.calls == ["cancel"], f"取消应 cancel: {mgr.calls}"
    print("✅ 回合取消 → finish_subagents(cancel)（终止子代理不空悬）")


def test_stream_finish_subagents_error_marker():
    """LLM 错误（error 事件 → done=CANCELLED_MARKER）→ cancel（主 agent
    异常结束 → 子代理终止——与取消同语义）。"""
    from deeparche.core.context import ContextManager

    class ErrorLoop(FakeLoop):
        def __init__(self):
            self._events = [
                StreamEvent(type="error", delta="LLM 挂了"),
                StreamEvent(type="done", content=CANCELLED_MARKER,
                            usage=Usage(input_tokens=10)),
            ]
            self._is_cancelled = False  # LLM 错误非用户取消——但同终止语义
            self.context = ContextManager(system_message="sys")

        @property
        def is_cancelled(self):
            return self._is_cancelled

    mgr = FakeSubMgr()
    ss = StreamSession(ErrorLoop(), "hi", subagent_mgr=mgr)
    list(ss)
    assert mgr.calls == ["cancel"], f"LLM 错误应 cancel: {mgr.calls}"
    print("✅ LLM 错误（CANCELLED_MARKER）→ finish_subagents(cancel)")


def test_finish_subagents_cancel_check_follows_loop():
    """finish_subagents 的取消判定消费公共 is_cancelled——父 loop.cancel()
    后 cancel_check 立即 True（wait 轮询下一拍即中断；不再读私有 _cancelled）。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry
    from deeparche.orch.stream import finish_subagents

    loop = AgentLoop(llm=None, context=ContextManager(system_message="sys"),
                     tools=ToolRegistry())
    mgr = FakeSubMgr()

    assert finish_subagents(mgr, loop, "完成") == []
    assert mgr.calls == ["wait"], mgr.calls
    assert callable(mgr.cancel_check)
    assert mgr.cancel_check() is False, "未取消时 wait 轮询必须为 False"

    loop.cancel("user")
    assert mgr.cancel_check() is True, "父 loop.cancel 后 wait 轮询必须立即 True"
    print("✅ finish_subagents wait 取消回调跟随 loop.is_cancelled（活绑定）")


def test_agent_loop_has_no_cancelled_private():
    """AgentLoop 取消唯一凭据 = TurnToken/is_cancelled；不得有 _cancelled 私有属性。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry

    loop = AgentLoop(llm=None, context=ContextManager(system_message="sys"),
                     tools=ToolRegistry())
    assert not hasattr(loop, "_cancelled"), "私有 _cancelled 不得复活（第二取消源）"
    assert loop.is_cancelled is False
    loop.cancel("user")
    assert loop.is_cancelled is True
    assert not hasattr(loop, "_cancelled")
    print("✅ AgentLoop 无 _cancelled 私有属性（取消唯一凭据 TurnToken/is_cancelled）")


def test_channel_host_delegates_is_cancelled():
    """ChannelHost（loop 模式）经 __getattr__ 委托公共 is_cancelled。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry
    from deeparche.product.orch.channel import ChannelHost

    loop = AgentLoop(llm=None, context=ContextManager(system_message="sys"),
                     tools=ToolRegistry())
    host = ChannelHost.for_loop(loop)
    assert host.is_cancelled is False
    loop.cancel("user")
    assert host.is_cancelled is True
    print("✅ ChannelHost 委托 is_cancelled（loop 模式公共契约）")


# ============================================================
# 9. /mcp restart（2026-08-18——MCP 管理：挂起/异常手动重启）
# ============================================================

def test_f2_mcp_restart_requires_exact_subcommand():
    """F2/C5：`restartx` 不得被 startswith 当成 restart。"""
    from deeparche.builtin.mcp import MCPManager

    mgr = object.__new__(MCPManager)
    mgr.restart = lambda name: []
    assert mgr._cmd_dispatch("restartx").startswith("未知子命令")
    assert mgr._cmd_dispatch("restart").startswith("用法:")
    print("✅ /mcp restart 严格子命令")


def test_command_mcp_restart():
    """/mcp 管理（2026-08-25 分离注册重建）：mcp_list/mcp_restart 工具
    （模型通道——参数化）+ /mcp 命令（用户通道——字符串分发）——合一注册。"""
    from deeparche.builtin.mcp import register_mcp_tools
    from deeparche.core.tools import ToolRegistry
    reg = ToolRegistry()

    class FakeMgr:
        """Fake MCP 管理器（duck-typing——不 import MCPManager 避免真实连接）。"""
        def __init__(self):
            self.servers = {"playwright": {"name": "playwright", "command": ["fake"],
                                           "tools": 1, "tool_names": ["navigate"]}}
        def list_servers(self):
            return list(self.servers.values())
        def restart(self, name):
            if name not in self.servers:
                raise ValueError(f"MCP server '{name}' 未运行/不存在")
            return [type("T", (), {"name": "navigate"})()]
        def _cmd_dispatch(self, arg):
            arg = (arg or "").strip()
            if arg.startswith("restart"):
                name = arg[len("restart"):].strip()
                if not name:
                    return "用法: mcp restart <名称>（先 mcp 查看服务器名）"
                try:
                    tools = self.restart(name)
                    return (f"已重启 {name}: {len(tools)} 个工具"
                            f"（{', '.join(t.name for t in tools[:5])}"
                            f"{'...' if len(tools) > 5 else ''}）")
                except Exception as exc:
                    return f"重启失败: {exc}"
            return ("- playwright: 1 个工具（navigate）")

    mgr = FakeMgr()
    register_mcp_tools(reg, mgr)
    # 工具（模型通道——参数化——审批链）
    assert reg.has("mcp_list"), "mcp_list 应注册"
    assert reg.has("mcp_restart"), "mcp_restart 应注册"
    assert not reg.has("mcp_cmd"), "mcp_cmd 已拆分（字符串分发混合工具废弃）"
    out = reg.get("mcp_list").fn()
    assert "playwright" in out and "1 个工具" in out, out
    assert reg.get("mcp_restart").risk_level == "medium", "重启走审批链"
    out2 = reg.get("mcp_restart").fn(name="playwright")
    assert "已重启 playwright" in out2, out2
    out3 = reg.get("mcp_restart").fn(name="ghost")
    assert "重启失败" in out3 or "未运行" in out3, out3
    # /mcp 命令（用户通道——字符串分发——免审批）
    assert reg.find_command("/mcp") is not None, "/mcp 命令应注册"
    seen = []
    fake_ctx = type("C", (), {"emit": lambda self, t, l="info": seen.append(t)})()
    reg.find_command("/mcp").handler(fake_ctx, "")
    assert any("playwright" in f for f in seen), seen
    seen.clear()
    reg.find_command("/mcp").handler(fake_ctx, "restart playwright")
    assert any("已重启 playwright" in f for f in seen), seen
    print("✅ /mcp 管理（mcp_list/mcp_restart 工具参数化——/mcp 命令薄封装——双通道分离）")



def test_command_new_confirm_on_history():
    """/new 有历史时确认（2026-08-18 提醒审计——破坏性操作不误触）；
    无历史直接执行。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry
    from deeparche.product.api.commands import register_commands

    class FakeSM:
        """无事件能力存储——/new 只验证状态切换（落盘走真实存储测试）。"""

        def list_sessions(self):
            return []

    def make_ctx(messages):
        loop = AgentLoop(llm=None, context=ContextManager(system_message="sys"),
                         tools=ToolRegistry())
        return CommandContext(
            session_mgr=FakeSM(),
            session=type("S", (), {"system_message": "sys",
                                   "checkpoint": {}})(),
            loop=loop, messages_log=list(messages),
            args=type("A", (), {})(),
            tools=loop.tools,
        )

    confirmed = {"n": 0}
    reg = ToolRegistry()
    register_commands(reg)
    # 有历史 + 确认 → 执行（新会话 id 生成）
    ctx = make_ctx([{"role": "user", "content": "hi"}])
    ctx.confirm = lambda prompt: (confirmed.__setitem__("n", confirmed["n"] + 1) or True)
    reg.find_command("/new").handler(ctx, "")
    assert confirmed["n"] == 1, "有历史应弹确认"
    assert ctx.messages_log == [], "确认后应清空"
    # 有历史 + 拒绝 → 保持
    ctx2 = make_ctx([{"role": "user", "content": "hi"}])
    ctx2.confirm = lambda prompt: False
    reg.find_command("/new").handler(ctx2, "")
    assert len(ctx2.messages_log) == 1, "拒绝应保持当前对话"
    # 无历史 → 不弹确认直接执行
    ctx3 = make_ctx([])
    reg.find_command("/new").handler(ctx3, "")
    assert confirmed["n"] == 1, "无历史不应弹确认"
    print("✅ /new 确认（有历史弹窗/拒绝保持/无历史直行）")


# ============================================================
# 运行
# ============================================================

if __name__ == "__main__":
    tests = [
        test_display_event_protocol,
        test_stream_step_ready_display_event,
        test_session_log_structure,
        test_stream_reasoning_to_text,
        test_stream_tool_flow,
        test_stream_confirm_and_done,
        test_stream_error_and_flush,
        test_stream_env_filter,
        test_stream_env_filter_context_sync,
        test_contract_escape_and_truncate,
        test_approval_remember_rules,
        test_turn_finalize,
        test_command_registry,
        test_command_handlers_simple,
        test_command_context_showcase,
        test_command_context_factory_overrides,
        test_stream_finish_subagents_wait_on_done,
        test_stream_finish_subagents_cancel_on_cancel,
        test_stream_finish_subagents_error_marker,
        test_finish_subagents_cancel_check_follows_loop,
        test_agent_loop_has_no_cancelled_private,
        test_channel_host_delegates_is_cancelled,
        test_f2_mcp_restart_requires_exact_subcommand,
        test_command_mcp_restart,
        test_command_new_confirm_on_history,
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
        print(f"\napi 层测试: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\napi 层测试全部通过 ✅（{len(tests)} 项）")
