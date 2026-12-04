#!/usr/bin/env python3
"""存储 role 体系守卫（2026-10-17——判别位放在 role 上）。

背景：底座（`core`/`orch`）只提供**机制**，role 词表属**产品**
（`product/orch/roles.py`）。本文件锁住这条分工与三条不变量。

判据（逐条可实测；任一条命中即红）
  R1 协议不冲突：内部 role 名与 LLM 协议占用名**零相交**
  R2 形状单源  ：`command_message` / `notice_message` 形状 + kind 校验
  R3 模型隔离  ：`command` 记录不进 turns、不进 `build_messages`
  R4 通知可见  ：`notice` 记录（role=user + kind）**仍在**模型视图
                 （映射不变——模型必须知道工具面变了）
  R5 出网 fail-loud：未映射 `Turn.role` ⇒ `build_messages` 报错（不静默透传）
  R6 事件投影 ：command/internal 记录经 events→transcript 回放
  R7 回退隔离  ：`command` 记录不影响 `resolve_turn_targets` 的 user 计数
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
sys.path.insert(0, str(Path(__file__).parent))

from deeparche.core.context import ContextManager  # noqa: E402
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

from deeparche.core.context import (  # noqa: E402
    PROTOCOL_RESERVED_NAMES, TURN_ROLES, ContextManager)
from deeparche.core.types import Part, Turn  # noqa: E402
from deeparche.tests.support.context_fixture import context_from_messages  # noqa: E402
from deeparche.product.orch.roles import (  # noqa: E402
    COMMAND_KINDS, COMMAND_ROLE, assert_no_protocol_conflict, command_message,
    notice_message)
from deeparche.product.orch.system_notice import unwrap  # noqa: E402


def _ctx(turns: list[Turn]) -> ContextManager:
    ctx = ContextManager(system_message="SYS")
    ctx.reset_with_turns(turns)
    return ctx


def test_r1_internal_role_no_protocol_conflict():
    """R1：内部 role 与协议占用名零相交（新增 role 前必查）。"""
    assert_no_protocol_conflict()
    assert COMMAND_ROLE not in PROTOCOL_RESERVED_NAMES, COMMAND_ROLE
    # 词表一致性：合法 kind 与文档一致（防漂移）
    assert COMMAND_KINDS == ("input", "output"), COMMAND_KINDS


def test_r2_shapes_and_kind_validation():
    """R2：两条命令记录形状 + 非法 kind 必须可见。"""
    a = command_message("input", "/revert 2", command_name="/revert",
                        arg="2", call_id="c1")
    b = command_message("output", "已回退 2 轮", call_id="c1")
    assert a["role"] == COMMAND_ROLE and a["kind"] == "input", a
    assert b["role"] == COMMAND_ROLE and b["kind"] == "output", b
    assert a["call_id"] == b["call_id"] == "c1", (a, b)
    assert a["ts"] and a["id"], a                 # stamp_message 已补
    try:
        command_message("bogus", "x")
        raise AssertionError("非法 kind 未报错")
    except ValueError:
        pass
    n = notice_message("mcp", "MCP 已更新：−2")
    assert n["role"] == "user" and n["kind"] == "mcp", n
    assert unwrap(n["content"]) == "MCP 已更新：−2", n


def test_r3_command_not_in_model_view():
    """R3：命令记录（审计）**不进**模型上下文。"""
    log = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "ok"},
        command_message("input", "/revert 2", call_id="c1"),
        command_message("output", "已回退 2 轮", call_id="c1"),
    ]
    ctx = context_from_messages("SYS", log)
    turns = ctx.turns
    assert [t.role for t in turns] == ["user", "assistant"], turns
    msgs = ctx.build_messages()
    roles = [m["role"] for m in msgs]
    assert set(roles) <= TURN_ROLES, roles
    assert "已回退 2 轮" not in str(msgs), msgs


def test_r4_notice_still_model_visible():
    """R4：通知**必须**仍进模型视图（映射回 user——认知偏差修复不能退化）。"""
    log = [notice_message("mcp", "MCP 已更新：−2"),
           {"role": "user", "content": "next"}]
    ctx = context_from_messages("SYS", log)
    turns = ctx.turns
    assert [t.role for t in turns] == ["user", "user"], turns
    msgs = ctx.build_messages()
    assert [m["role"] for m in msgs] == ["system", "user", "user"], msgs
    assert "MCP 已更新" in msgs[1]["content"], msgs[1]
    assert "<system_notice" in msgs[1]["content"], msgs[1]


def test_r5_build_messages_fail_loud_on_unmapped_role():
    """R5：未映射 role 必须**报错**（不静默以原名发给模型）。"""
    ctx = _ctx([Turn(role="bogus", parts=[Part(type="text", text="x")])])
    try:
        ctx.build_messages()
        raise AssertionError("未映射 role 未报错")
    except ValueError as exc:
        assert "bogus" in str(exc), exc


def test_r7_revert_points_ignore_command():
    """R7：命令记录**不是**回退点（T4：目标只从事件/展示视图取）。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.types import Part, Turn
    from deeparche.product.orch.revert import resolve_turn_targets

    ctx = ContextManager("SYS")
    ctx.ensure_epoch("SYS", [])
    ctx.add_user("u1")
    ctx.add_assistant(Turn(role="assistant", parts=[Part(type="text", text="a1")]))
    ctx.append_control("sys_command", {"direction": "input", "text": "/revert 1",
                                       "call_id": "c1"}, critical=True)
    ctx.append_control("sys_command", {"direction": "output", "text": "ok",
                                       "call_id": "c1"}, critical=True)
    ctx.add_user("u2")
    ctx.add_assistant(Turn(role="assistant", parts=[Part(type="text", text="a2")]))
    events = list(ctx.events)
    assert len(resolve_turn_targets(events, 1)) == 1
    assert len(resolve_turn_targets(events, 2)) == 2
    try:
        resolve_turn_targets(events, 3)
        raise AssertionError("命令记录被当成回退点")
    except ValueError:
        pass


def test_r8_replay_renders_notice_not_raw_xml():
    """R8：重放渲染——通知按**系统样式**（剥壳），不再给用户看裸标签；
    真人发言仍是用户样式；命令记录渲染为命令行 / 输出。"""
    import contextlib
    import io

    from deeparche.product.cli.banner import _render_history
    from deeparche.product.cli.renderer import DisplayRenderer

    log = [notice_message("mcp", "MCP 已更新：−2"),
           {"role": "user", "content": "真人发言"},
           command_message("input", "/revert 2", call_id="c1"),
           command_message("output", "已回退 2 轮", call_id="c1")]
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        _render_history(log, DisplayRenderer())
    out = buf.getvalue()
    assert "系统通知 [mcp]" in out, out
    assert "MCP 已更新" in out, out
    assert "<system_notice" not in out, out      # 裸标签不再出现（核心回归）
    assert "真人发言" in out, out                # 真人发言仍渲染
    assert "/revert 2" in out, out               # 命令行
    assert "已回退 2 轮" in out, out             # 命令输出


def test_r9_revert_points_exclude_notice():
    """R9：系统通知**不是**回退点（`/revert N` 只数真人输入）。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.types import Part, Turn
    from deeparche.product.orch.revert import resolve_turn_targets

    ctx = ContextManager("SYS")
    ctx.ensure_epoch("SYS", [])
    ctx.add_user("u1")
    ctx.add_assistant(Turn(role="assistant", parts=[Part(type="text", text="a1")]))
    ctx.inject("工具面变更", kind="mcp")
    ctx.add_user("u2")
    ctx.add_assistant(Turn(role="assistant", parts=[Part(type="text", text="a2")]))
    events = list(ctx.events)
    assert len(resolve_turn_targets(events, 1)) == 1
    assert len(resolve_turn_targets(events, 2)) == 2
    try:
        resolve_turn_targets(events, 3)
        raise AssertionError("通知被当成回退点")
    except ValueError:
        pass


def test_r10_auto_title_not_blocked_by_notice():
    """R10：通知不再阻断自动命名（此前 `len(users) != 1` ⇒ 永不触发）。"""
    from deeparche.product.orch.auto_title import should_attempt

    log = [{"role": "user", "content": "帮我看看这个"},
           {"role": "assistant", "content": "好的"},
           notice_message("background", "后台任务完成")]

    class _S:
        checkpoint: dict = {}

    ok, why = should_attempt(session=_S(), session_mgr=None, session_id="s1",
                             messages_log=log)
    assert ok and why == "first_user_message", (ok, why)


def test_r11_live_and_replay_notice_consistent():
    """R11：**对话时 == 重放时**——`flush_turn_boundary` 落盘的通知与
    返回的展示行，剥壳后是**同一正文**（存储修好 ⇒ 渲染才可能一致）。"""
    from deeparche.product.orch.turn_boundary import flush_turn_boundary

    class _BG:
        def drain_results(self) -> list[str]:
            return ["子代理完成：T1"]

        def tick(self) -> None:
            return None

    from deeparche.core.context import ContextManager
    from deeparche.product.orch.transcript_view import refresh_messages_log

    log: list[dict] = []
    context = ContextManager("SYS")
    lines = flush_turn_boundary(background_runner=_BG(), context=context,
                                messages_log=log)
    refresh_messages_log(context, log)
    assert [k for k, _ in lines] == ["background"], lines
    assert len(log) == 1, log
    assert log[0]["role"] == "user" and log[0]["kind"] == "background", log[0]
    assert unwrap(lines[0][1]) == unwrap(log[0]["content"]) == "子代理完成：T1"


def _cmd_ctx(sessions_dir: Path | None = None) -> Any:
    """命令审计用的最小真实上下文（`CommandContext` 的可导入字段子集）。"""

    class _Store:
        def __init__(self, d: Path) -> None:
            self.sessions_dir = d

    class _Ctx:
        def __init__(self) -> None:
            self.messages_log: list[dict] = []
            self.session_mgr = _Store(sessions_dir) if sessions_dir else None
            self.current_session_id = "sess1" if sessions_dir else ""
            self.cost_tracker = None
            self.loop = None
            self.context = ContextManager("SYS")
            self.emit = lambda text, level="info": None

    return _Ctx()


class _DemoSpec:
    name = "/demo"

    def handler(self, ctx: Any, arg: str):
        from deeparche.core.command_grammar import CommandResult
        ctx.emit(f"演示输出：{arg}")
        ctx.emit("第二行", "dim")
        return CommandResult.ok_result()


def test_r12_run_command_records_audit_pair():
    """R12：命令执行经**单源**入口落盘 `input`+`output`（配对、捕获 emit），
    且**不进模型视图**。"""
    from deeparche.product.orch.command_audit import run_command

    ctx = _cmd_ctx()
    run_command(ctx, _DemoSpec(), "参数")
    from deeparche.product.orch.transcript_view import refresh_messages_log
    refresh_messages_log(ctx.context, ctx.messages_log)
    assert len(ctx.messages_log) == 2, ctx.messages_log
    a, b = ctx.messages_log
    assert a["role"] == COMMAND_ROLE and a["kind"] == "input", a
    assert a["command_name"] == "/demo" and a["arg"] == "参数", a
    assert b["kind"] == "output" and b["call_id"] == a["call_id"], (a, b)
    assert "演示输出：参数" in b["content"] and "第二行" in b["content"], b
    # 审计记录不进模型上下文
    _mc = context_from_messages("SYS", [{"role": "user", "content": "hi"}] + ctx.messages_log)
    assert [t.role for t in _mc.turns] == ["user"], _mc.turns
    assert [m["role"] for m in _mc.build_messages()] == ["system", "user"]


def test_r14_compaction_typed_field():
    """R14/CMP-2A：压缩摘要落盘 = 纯摘要 + typed `compaction` 字段（无 XML）。"""
    from deeparche.core.compaction import compaction_mark
    from deeparche.product.orch.checkpoint import append_compaction_summary

    info = {"index": 3, "source": "model", "summary": "摘要正文",
            "tail_count": 2}
    log: list[dict] = []
    assert append_compaction_summary(log, info), log
    assert len(log) == 1, log
    msg = log[0]
    assert msg["content"] == "摘要正文", msg["content"]
    assert msg["kind"] == "compaction", msg
    assert msg["compaction"]["index"] == 3, msg
    assert msg["compaction"]["source"] == "model", msg
    assert msg["compaction"]["summary"] == "摘要正文", msg
    assert msg["compaction"]["tail_count"] == 2, msg
    mark = compaction_mark(msg["compaction"])
    assert mark is not None and mark.body == "摘要正文", mark
    assert compaction_mark(None) is None


def test_r14b_banner_renders_typed_compaction_card():
    """CMP-2A：banner 历史渲染只读 typed `compaction` 字段（无 XML 解析）。"""
    import contextlib
    import io

    from deeparche.product.cli.banner import _render_history
    from deeparche.product.cli.renderer import DisplayRenderer

    log = [{
        "role": "user", "content": "纯摘要正文", "kind": "compaction",
        "compaction": {"index": 2, "source": "model",
                       "summary": "纯摘要正文"},
    }]
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        _render_history(log, DisplayRenderer())
    out = buf.getvalue()
    assert "上下文压缩 #2（模型摘要）" in out, out
    assert "纯摘要正文" in out, out
    assert "<compaction-summary" not in out, out


def test_r15_internal_record_shape_and_isolation():
    """R15：内部记录（用户可见、**模型不可见**）形状 + kind 校验 + 模型隔离。"""
    from deeparche.product.orch.roles import (BOUNDARY_INTERNAL_PREFIX,
                                              INTERNAL_KINDS, INTERNAL_ROLE,
                                              INTERNAL_ROLES, internal_message)

    assert_no_protocol_conflict()
    assert INTERNAL_ROLE not in PROTOCOL_RESERVED_NAMES, INTERNAL_ROLE
    assert set(INTERNAL_ROLES) == {COMMAND_ROLE, INTERNAL_ROLE}, INTERNAL_ROLES
    assert "title" in INTERNAL_KINDS and "approval" in INTERNAL_KINDS
    m = internal_message("title", "会话已命名：主题评审", title="主题评审")
    assert m["role"] == INTERNAL_ROLE and m["kind"] == "title", m
    assert m["title"] == "主题评审" and m["ts"] and m["id"], m
    try:
        internal_message("bogus", "x")
        raise AssertionError("非法 kind 未报错")
    except ValueError:
        pass
    # 模型不可见（与 command 同族：非协议 role ⇒ 底座通用跳过）
    _mc = context_from_messages("SYS", [{"role": "user", "content": "hi"}, m])
    assert [t.role for t in _mc.turns] == ["user"], _mc.turns
    assert BOUNDARY_INTERNAL_PREFIX == "internal:"


def test_r16_internal_event_queue_to_boundary_record():
    """R16：产生点**排队** ⇒ 回合边界**单点**落盘 + 返回展示行（零 plumbing）。"""
    from deeparche.product.orch.internal_events import drain, queue
    from deeparche.product.orch.roles import INTERNAL_ROLE
    from deeparche.product.orch.turn_boundary import flush_turn_boundary

    from deeparche.core.context import ContextManager
    from deeparche.product.orch.transcript_view import refresh_messages_log

    drain()                                     # 清残留（模块级队列）
    queue("title", "会话已命名：主题评审", title="主题评审")
    log: list[dict] = []
    context = ContextManager("SYS")
    lines = flush_turn_boundary(messages_log=log, context=context)
    assert drain() == [], "取走即清空（不重复通知）"
    refresh_messages_log(context, log)
    assert len(log) == 1 and log[0]["role"] == INTERNAL_ROLE, log
    assert log[0]["kind"] == "title" and log[0]["title"] == "主题评审", log[0]
    assert lines and lines[-1][0] == "internal:title", lines
    assert lines[-1][1] == "会话已命名：主题评审", lines


def test_r17_approval_not_in_internal_queue():
    """R17（M1.2）：approval 不再走 sys_internal/模块队列；事实是 sys_approval。"""
    from deeparche.product.orch.approval import audited_decision
    from deeparche.product.orch.internal_events import drain

    drain()
    wd = str(Path(tempfile.mkdtemp(prefix="roles_appr_")))
    out = audited_decision(wd, "shell_execute", "allow",
                           summary="echo hi", approver="rule",
                           session_id="s1", request_id="apr-x")
    assert out == "allow", out
    assert drain() == [], "approval 不得再进入 internal 模块队列"
    from deeparche.product.orch.approval import audit_path
    assert "session: s1" in audit_path(wd).read_text(encoding="utf-8")
    assert "request: apr-x" in audit_path(wd).read_text(encoding="utf-8")

def test_r18_boundary_dispatch_internal_vs_notice():
    """R18：边界行分派**单点**——内部记录走内部样式（不剥壳），通知走通知样式
    （剥壳）；对话时与重放共用同一判定。"""
    from deeparche.product.cli.renderer import DisplayRenderer

    inner = DisplayRenderer.boundary_text("internal:title", "会话已命名：X")
    assert "系统记录 [title]" in inner and "会话已命名：X" in inner, inner
    note = DisplayRenderer.boundary_text(
        "mcp", '<system_notice kind="mcp">\nMCP 已更新\n</system_notice>')
    assert "系统通知 [mcp]" in note and "MCP 已更新" in note, note
    assert "<system_notice" not in note, note


def test_r20_compaction_notice_is_internal_not_assistant_text():
    """R20：压缩的**用户可见提示**走**内部记录**（模型不可见）——不再是
    assistant 正文。此前由 `core/loop` 以 `text` 事件发出 ⇒ 并入 assistant
    正文（模型可见 + 改文案会动缓存 + 重放与卡片重复显示）。
    （loop 事件序列由 `test_run_stream_anchor` 锁定；此处锁 kind 登记 +
    形状 + 模型隔离。）"""
    from deeparche.product.orch.roles import (INTERNAL_KINDS, INTERNAL_ROLE,
                                              internal_message)

    assert "compaction" in INTERNAL_KINDS, INTERNAL_KINDS
    m = internal_message("compaction", "上下文已压缩 #1（模型摘要）", chars=120)
    assert m["role"] == INTERNAL_ROLE and m["kind"] == "compaction", m
    assert m["chars"] == 120, m
    _mc = context_from_messages("SYS", [{"role": "user", "content": "hi"}, m])
    assert [t.role for t in _mc.turns] == ["user"], _mc.turns


def _marker_text(n: int) -> str:
    return f"摘要{n}"


def _mk_marker(n: int, pinned: list | None = None, tail: int = 0) -> dict:
    from deeparche.orch.messages import stamp_message
    f = {"index": n, "source": "model", "summary": _marker_text(n),
         "tail_count": tail, "pinned": pinned or []}
    return stamp_message({"role": "user", "content": _marker_text(n),
                          "kind": "compaction", "compaction": f})


def test_g1_g6_no_copies_render_equals_storage():
    """G1/G6：typed CompactionEvent 投影 = [摘要] + pinned + tail；无副本。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.types import Part, Turn

    c = ContextManager("SYS")
    c.add_user("u1")
    u1 = c.turns[-1].event_id
    c.add_assistant(Turn(role="assistant", parts=[Part(type="text", text="a1")]))
    c.add_user("u2")
    u2 = c.turns[-1].event_id
    c.add_assistant(Turn(role="assistant", parts=[Part(type="text", text="a2")]))
    c.apply_compaction({"summary": "摘要1", "source": "model",
                        "tail_start_id": u2,
                        "pinned_ids": [u1], "prefix_ids": [], "index": 1})
    view = [t.text or "" for t in c.turns]
    assert view[0] == "摘要1", view
    assert view[1:] == ["u1", "u2", "a2"], view
    assert "a1" not in view, view


def test_g7_marker_position_is_chronological():
    """G7：typed CompactionEvent 追加在压缩点；tail_start_id 锚定 recent。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.types import Part, Turn

    c = ContextManager("SYS")
    c.add_user("u1")
    c.add_assistant(Turn(role="assistant", parts=[Part(type="text", text="a1")]))
    c.add_user("u2")
    u2 = c.turns[-1].event_id
    c.add_assistant(Turn(role="assistant", parts=[Part(type="text", text="a2")]))
    c.apply_compaction({"summary": "摘要1", "source": "model",
                        "tail_start_id": u2,
                        "pinned_ids": [], "prefix_ids": [], "index": 1})
    assert c.events[-1].kind == "sys_compaction", c.events[-1]
    view = [t.text or "" for t in c.turns]
    assert view[0] == "摘要1" and view[1:] == ["u2", "a2"], view
    assert "u1" not in view and "a1" not in view, view


def test_g4_view_sequence_and_anchor_is_position():
    """G4：锚点 = tail_start_id（事件 ID）——不同锚点产生不同视图。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.types import Part, Turn

    def _mk():
        c = ContextManager("SYS")
        c.add_user("u1")
        c.add_assistant(Turn(role="assistant", parts=[Part(type="text", text="a1")]))
        c.add_user("u2")
        c.add_assistant(Turn(role="assistant", parts=[Part(type="text", text="a2")]))
        return c

    c0 = _mk()
    c0.apply_compaction({"summary": "摘要1", "source": "model",
                         "tail_start_id": None,
                         "pinned_ids": [], "prefix_ids": [], "index": 1})
    assert [t.text or "" for t in c0.turns] == ["摘要1"]

    c = _mk()
    u2 = c.turns[2].event_id
    c.apply_compaction({"summary": "摘要1", "source": "model",
                        "tail_start_id": u2,
                        "pinned_ids": [], "prefix_ids": [], "index": 1})
    v = [t.text or "" for t in c.turns]
    assert v[1:] == ["u2", "a2"], v


def test_g2_index_continuous_after_restart():
    """G2（D1）：序号**从存储推导** ⇒ 进程重建后连续（不重复）。"""
    from deeparche.core.compaction import (CompactionPolicy,
                                           max_compaction_index)

    log = [_mk_marker(1), _mk_marker(2), _mk_marker(3)]
    assert max_compaction_index(log) == 3, max_compaction_index(log)
    p = CompactionPolicy(max_tokens=4096)          # 新实例 = 进程重建
    assert p._compaction_count == 0, p._compaction_count
    assert p.sync_index_from(log) == 3, p._compaction_count
    assert p.sync_index_from([_mk_marker(1)]) == 3, "只升不降"


def test_g5_revert_across_compaction_points():
    """G5：多压缩点 + RevertEvent——分支到目标事件，摘要按事件顺序重放。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.types import Part, Turn

    c = ContextManager("SYS")
    c.add_user("u1")
    c.add_assistant(Turn(role="assistant", parts=[Part(type="text", text="a1")]))
    first_id = c.turns[-1].event_id
    c.add_user("u2")
    u2 = c.turns[-1].event_id
    c.add_assistant(Turn(role="assistant", parts=[Part(type="text", text="a2")]))
    c.apply_compaction({"summary": "摘要1", "source": "model",
                        "tail_start_id": u2,
                        "pinned_ids": [], "prefix_ids": [], "index": 1})
    c.add_user("u3")
    c.add_assistant(Turn(role="assistant", parts=[Part(type="text", text="a3")]))
    c.apply_revert(first_id)
    texts = [t.text or "" for t in c.turns]
    assert texts == ["u1", "a1"], texts




def test_display_converter_registry_extension():
    """Phase 3：新展示事件类型只需注册转换器，无需改 _convert 中心分支。"""
    from types import SimpleNamespace
    from deeparche.orch.service.stream import (StreamSession,
                                               register_display_converter)

    class FakeLoop:
        def run_stream(self, user_input, media_parts=None):
            yield SimpleNamespace(type="mock-event", delta="MOCK")

        def cancel(self):
            pass

    register_display_converter("mock-event")(
        lambda session, raw: [SimpleNamespace(type="warn",
                                              delta="MOCK-ROUTED")])
    evs = list(StreamSession(FakeLoop(), "x"))
    assert any(getattr(e, "delta", "") == "MOCK-ROUTED" for e in evs), evs
    print("✅ 展示转换注册表：新 etype 只注册即路由（中心零 if/elif 修改）")


if __name__ == "__main__":
    tests = [
        test_r1_internal_role_no_protocol_conflict,
        test_r2_shapes_and_kind_validation,
        test_r3_command_not_in_model_view,
        test_r4_notice_still_model_visible,
        test_r5_build_messages_fail_loud_on_unmapped_role,
        test_r7_revert_points_ignore_command,
        test_r8_replay_renders_notice_not_raw_xml,
        test_r9_revert_points_exclude_notice,
        test_r10_auto_title_not_blocked_by_notice,
        test_r11_live_and_replay_notice_consistent,
        test_r12_run_command_records_audit_pair,
        test_r14_compaction_typed_field,
        test_r14b_banner_renders_typed_compaction_card,
        test_r15_internal_record_shape_and_isolation,
        test_r16_internal_event_queue_to_boundary_record,
        test_r17_approval_not_in_internal_queue,
        test_r18_boundary_dispatch_internal_vs_notice,
        test_r20_compaction_notice_is_internal_not_assistant_text,
        test_g1_g6_no_copies_render_equals_storage,
        test_g7_marker_position_is_chronological,
        test_g4_view_sequence_and_anchor_is_position,
        test_g2_index_continuous_after_restart,
        test_g5_revert_across_compaction_points,
        test_display_converter_registry_extension,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
            print(f"  ✓ {fn.__name__}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"  ✗ {fn.__name__}: {type(exc).__name__}: {exc}")
    print(f"\n{'全部通过 ✅' if not failed else f'失败 {failed} 项 ❌'}"
          f"（{len(tests)} 项）")
    sys.exit(1 if failed else 0)
