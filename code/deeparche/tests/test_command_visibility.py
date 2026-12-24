"""命令展示可见性策略与产品展示投影（OUT-000566）。

锁定：
- `[display.commands]` 级别语义：both / input / output / none；
- overrides 精确命令名；未知命令 override 保持 dormant（不阻塞）；
- 非法 level fail-visible；
- live：raw chunks 永远落 sys_command；当前输出/错误始终上屏（不受 policy gate）；
- `[display.commands]` 只作用于历史/重放/产品展示视图；
- replay：消费产品展示过滤（resume/revert 共用 helper）；
- ProductRuntime Snapshot/history_page 返回过滤后的产品视图；
- EventLog / DisplayProjector / visible / audit / `/t` / 模型上下文不被改动。

运行：python tests/test_command_visibility.py
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402

from deeparche.core.command_grammar import (  # noqa: E402
    ArgSpec, CommandGrammar, CommandResult)
from deeparche.core.context import ContextManager  # noqa: E402
from deeparche.core.types import Part, Turn  # noqa: E402
from deeparche.orch.event_journal import EventJournal  # noqa: E402
from deeparche.orch.session import FileSessionStore  # noqa: E402
from deeparche.orch.transcript import (  # noqa: E402
    DisplayProjector, conversation_count)
from deeparche.product.api import (  # noqa: E402
    Attachment, SessionRef)
from deeparche.product.api.runtime import (  # noqa: E402
    EVENTS_SINCE_DEFAULT_LIMIT, WorkspaceAssembler)
from deeparche.product.orch.command_audit import run_command  # noqa: E402
from deeparche.product.orch.command_visibility import (  # noqa: E402
    CommandVisibilityPolicy, filter_messages, filter_records)
from deeparche.product.orch.transcript_view import (  # noqa: E402
    TranscriptWindow, filter_display_records, to_messages)


def _policy(default="both", **overrides) -> CommandVisibilityPolicy:
    return CommandVisibilityPolicy(default=default, overrides=overrides)


def _command_events(ctx: ContextManager) -> list[dict]:
    return [dict(e.payload) for e in ctx.events if e.kind == "sys_command"]


def _append_command(ctx: ContextManager, command: str, text: str,
                    call_id: str) -> None:
    ctx.append_control("sys_command", {
        "direction": "input", "command": command, "arg": "",
        "call_id": call_id, "text": command,
    }, critical=True)
    ctx.append_control("sys_command", {
        "direction": "output", "command": command, "arg": "",
        "call_id": call_id, "text": text,
    }, critical=True)


def _new_journal_ctx(sid: str = "s1"):
    root = Path(tempfile.mkdtemp(prefix="cmdvis_")) / "sessions"
    ctx = ContextManager("SYS")
    journal = EventJournal(root, sid)
    ctx.attach_event_journal(journal)
    ctx.ensure_epoch("SYS", [])
    return root, ctx, journal


def test_policy_levels_and_exact_overrides():
    """both/input/output/none + 精确匹配 + 未知命令 dormant。"""
    p = _policy(**{"/diff": "none", "/cost": "output"})
    assert p.visibility_for("/diff", "input") is False
    assert p.visibility_for("/diff", "output") is False
    assert p.visibility_for("/cost", "input") is False
    assert p.visibility_for("/cost", "output") is True
    assert p.visibility_for("/other", "input") is True
    assert p.visibility_for("/other", "output") is True

    # 精确命令名：前缀/大小写/空白都不匹配（命中 default）。
    assert p.visibility_for("/dif", "output") is True
    assert p.visibility_for("/DIFF", "output") is True
    assert p.visibility_for("/diff extra", "output") is True

    # 未知命令 override dormant：不报错、不生效于其他命令。
    dormant = _policy(**{"/not-a-registered-command": "none"})
    assert dormant.visibility_for("/not-a-registered-command", "input") is False
    assert dormant.visibility_for("/cost", "output") is True

    for level, want_input, want_output in (
            ("both", True, True), ("input", True, False),
            ("output", False, True), ("none", False, False)):
        q = _policy(default=level)
        assert q.visibility_for("/x", "input") is want_input
        assert q.visibility_for("/x", "output") is want_output
    print("✅ 级别语义 / overrides 精确 / 未知命令 dormant")


def test_invalid_levels_fail_visible():
    """非法 default/override/direction 必须报错，不静默回退。"""
    for bad in ("all", "", "BOTH", None, 1):
        try:
            CommandVisibilityPolicy(default=bad)
        except ValueError as exc:
            assert "[display.commands].default" in str(exc), exc
        else:
            raise AssertionError(f"非法 default 未报错: {bad!r}")
    try:
        CommandVisibilityPolicy(overrides={"/x": "hidden"})
    except ValueError as exc:
        assert "[display.commands].overrides./x" in str(exc), exc
    else:
        raise AssertionError("非法 override 未报错")
    try:
        CommandVisibilityPolicy().visibility_for("/x", "sideways")
    except ValueError as exc:
        assert "方向" in str(exc), exc
    else:
        raise AssertionError("非法方向未报错")
    print("✅ 非法 level/direction fail-visible")


def test_filter_records_and_messages_pair_output_by_call_id():
    """output 缺命令名时按 call_id 配对；默认 both 不改任何记录。"""
    root, ctx, journal = _new_journal_ctx()
    try:
        ctx.add_user("u")
        ctx.add_assistant(Turn(role="assistant", parts=[
            Part(type="text", text="a")]))
        # output 故意不带 command（配对路径）。
        ctx.append_control("sys_command", {
            "direction": "input", "command": "/diff", "call_id": "c1",
            "text": "/diff"}, critical=True)
        ctx.append_control("sys_command", {
            "direction": "output", "call_id": "c1",
            "text": "diff output"}, critical=True)
        records = DisplayProjector.project(ctx.events)
        canonical = list(records)
        filtered = filter_records(records, _policy(**{"/diff": "none"}))
        assert [r.kind for r in filtered] == ["turn", "turn"]
        assert len(records) == len(canonical), "过滤不得改动原记录列表"
        assert all(r.visible for r in records if r.kind == "sys_command")

        msgs = to_messages(records)
        hidden = filter_messages(msgs, _policy(**{"/diff": "none"}))
        assert [m["role"] for m in hidden] == ["user", "assistant"]
        shown = filter_messages(msgs, _policy())
        assert [m["role"] for m in shown] == [
            "user", "assistant", "command", "command"]
        print("✅ records/messages 过滤 + call_id 配对 + 原记录不变")
    finally:
        journal.close()


def test_live_output_always_visible():
    """live：raw chunks 永远落 sys_command；当前输出始终上屏（不受 policy）。"""
    root, cm, journal = _new_journal_ctx()
    try:
        screen: list[str] = []
        ctx = SimpleNamespace(
            context=cm,
            command_visibility=_policy(default="none"),
            emit=lambda text, level="info": screen.append(str(text)))

        class Hidden:
            name = "/hidden"
            grammar = None

            @staticmethod
            def handler(c, arg):
                c.emit("out-1")
                c.emit("out-2", "warn")
                return CommandResult.ok_result()

        run_command(ctx, Hidden(), "")
        assert screen == ["out-1", "out-2"], f"即时输出未上屏: {screen}"
        payloads = _command_events(cm)
        assert [p["direction"] for p in payloads] == ["input", "output"]
        assert payloads[0]["command"] == "/hidden"
        assert payloads[1]["command"] == "/hidden"
        assert payloads[1]["text"] == "out-1\nout-2", payloads[1]
        print("✅ live：审计完整 + 当前输出始终上屏")
    finally:
        journal.close()


def test_live_errors_always_visible():
    """live：parse error / handler error 始终上屏，且审计输入输出完整。"""
    root, cm, journal = _new_journal_ctx()
    try:
        screen: list[str] = []
        ctx = SimpleNamespace(
            context=cm,
            command_visibility=_policy(default="none"),
            emit=lambda text, level="info": screen.append(str(text)))

        class Needy:
            name = "/needy"
            grammar = CommandGrammar(positionals=(ArgSpec(
                name="value", required=True),))

            @staticmethod
            def handler(c, arg):
                raise AssertionError("parse error 不得进入 handler")

        result = run_command(ctx, Needy(), "")
        assert result.status == "user_error", result
        assert any("缺少参数：value" in line for line in screen), screen
        payloads = _command_events(cm)
        assert [p["direction"] for p in payloads] == ["input", "output"]
        assert payloads[0]["text"] == "/needy"
        assert "缺少参数：value" in payloads[1]["text"], payloads[1]

        screen.clear()

        class Boom:
            name = "/boom"
            grammar = None

            @staticmethod
            def handler(c, arg):
                raise RuntimeError("kaboom")

        result = run_command(ctx, Boom(), "")
        assert result.status == "internal_error", result
        assert any("命令执行失败" in line for line in screen), screen
        payloads = _command_events(cm)
        assert [p["direction"] for p in payloads[-2:]] == ["input", "output"]
        assert payloads[-2]["text"] == "/boom"
        assert "kaboom" in payloads[-1]["text"], payloads[-1]
        print("✅ live：parse/handler 错误始终上屏 + 审计完整")
    finally:
        journal.close()


def test_cost_none_live_visible_replay_hidden():
    """/cost override none：live 显示；sys_command 完整；历史/重放隐藏。"""
    root, cm, journal = _new_journal_ctx()
    try:
        screen: list[str] = []
        policy = _policy(**{"/cost": "none"})
        ctx = SimpleNamespace(
            context=cm,
            command_visibility=policy,
            emit=lambda text, level="info": screen.append(str(text)))

        class Cost:
            name = "/cost"
            grammar = None

            @staticmethod
            def handler(c, arg):
                c.emit("cost: ¥1.23")
                return CommandResult.ok_result()

        run_command(ctx, Cost(), "")
        assert screen == ["cost: ¥1.23"], f"/cost live 未显示: {screen}"
        payloads = _command_events(cm)
        assert [p["direction"] for p in payloads] == ["input", "output"]
        assert payloads[0]["text"] == "/cost"
        assert payloads[1]["text"] == "cost: ¥1.23"

        records = DisplayProjector.project(cm.events)
        filtered = filter_records(records, policy)
        assert not any(r.kind == "sys_command" for r in filtered), (
            "replay/历史仍显示 /cost")
        msgs = to_messages(records)
        hidden = filter_messages(msgs, policy)
        assert not any(m.get("role") == "command" for m in hidden), hidden
        print("✅ /cost none：live 显示；sys_command 完整；replay/历史隐藏")
    finally:
        journal.close()


def _service_host(root: Path, sid: str, policy):
    ref = SessionRef(str(root.parent), sid, 1)
    attachment = Attachment(attachment_id="att-1", session_ref=ref,
                            role="controller")

    class Host:
        session_mgr = FileSessionStore(root)
        session_id = sid
        _attachment = attachment
        _command_visibility = policy

        def _require_attachment(self, attachment_id, *, write=False):
            assert attachment_id == "att-1", attachment_id
            return attachment

        def _display_journal(self):
            return WorkspaceAssembler._display_journal(self)

        def _display_window(self):
            return WorkspaceAssembler._display_window(self)

        def session_snapshot(self, attachment_id):
            return WorkspaceAssembler.session_snapshot(self, attachment_id)

        def history_page(self, attachment_id, **kwargs):
            return WorkspaceAssembler.history_page(
                self, attachment_id, **kwargs)

        def events_since(self, attachment_id, after_seq, limit=EVENTS_SINCE_DEFAULT_LIMIT):
            return WorkspaceAssembler.events_since(
                self, attachment_id, after_seq, limit)

    return Host(), attachment.attachment_id


def test_product_view_filtered_while_audit_complete():
    """Snapshot/history_page 过滤产品视图；events_since 仍读完整事件。"""
    root, ctx, journal = _new_journal_ctx()
    try:
        ctx.add_user("u")
        ctx.add_assistant(Turn(role="assistant", parts=[
            Part(type="text", text="a")]))
        _append_command(ctx, "/diff", "diff output", "c1")
        _append_command(ctx, "/cost", "cost output", "c2")
        ctx.flush_event_journal()
        canonical = DisplayProjector.project(ctx.events)
        assert sum(1 for r in canonical if r.kind == "sys_command") == 4

        svc, aid = _service_host(
            root, "s1", _policy(**{"/diff": "none"}))
        snap = svc.session_snapshot(aid)
        from deeparche.product.orch.transcript_view import display_record
        commands = [display_record(r) for r in snap.state["transcript"].records
                    if r.kind == "sys_command"]
        assert [r["payload"]["command"] for r in commands] == [
            "/cost", "/cost"], commands

        page = svc.history_page(aid)
        commands = [display_record(r) for r in page.records
                    if r.kind == "sys_command"]
        assert [r["payload"]["command"] for r in commands] == [
            "/cost", "/cost"], commands

        batch = svc.events_since(aid, 0, 100)
        audit = [e for e in batch.items if e.kind == "sys_command"]
        assert [e.payload["command"] for e in audit] == [
            "/diff", "/diff", "/cost", "/cost"], audit
        assert [e.payload["text"] for e in audit] == [
            "/diff", "diff output", "/cost", "cost output"]
        print("✅ Snapshot/history_page 过滤；events_since/审计完整")
    finally:
        journal.close()


def test_default_both_and_model_context_unchanged():
    """默认 both 行为不变；命令记录不进模型消息/对话计数。"""
    root, ctx, journal = _new_journal_ctx()
    try:
        ctx.add_user("u")
        ctx.add_assistant(Turn(role="assistant", parts=[
            Part(type="text", text="a")]))
        _append_command(ctx, "/diff", "diff output", "c1")
        records = DisplayProjector.project(ctx.events)
        default_policy = _policy()
        kept = filter_records(records, default_policy)
        assert [r.to_dict() for r in kept] == [r.to_dict() for r in records]

        msgs = to_messages(records)
        assert [m["role"] for m in filter_messages(msgs, default_policy)] == [
            "user", "assistant", "command", "command"]

        built = json.dumps(ctx.build_messages(), ensure_ascii=False)
        assert "/diff" not in built and "diff output" not in built
        assert conversation_count(records) == 2, conversation_count(records)
        print("✅ 默认 both 行为不变；模型上下文/对话计数不受命令展示影响")
    finally:
        journal.close()


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_t_output_history_and_channel_do_not_parse_policy():
    """/t/OutputHistory 不接入；Channel 不解析策略（只消费产品数据）。"""
    pkg = Path(__file__).parent.parent
    history_src = _read(pkg / "product" / "cli" / "history.py")
    renderer_src = _read(pkg / "product" / "cli" / "renderer.py")
    channel_src = "\n".join(
        _read(p) for p in sorted((pkg / "product" / "channels").glob("*.py")))
    host_src = "\n".join(
        _read(p) for p in sorted((pkg / "product" / "host").glob("*.py")))
    for name, src in (
            ("history.py", history_src), ("renderer.py", renderer_src),
            ("channels", channel_src), ("host", host_src)):
        assert "command_visibility" not in src, f"{name} 不应解析命令可见性"
        assert "display.commands" not in src, f"{name} 不应解析 display.commands"
    # /t 的 OutputHistory 写入只在 _record；命令渲染不走 _record。
    begin = renderer_src.index("    def command_line(")
    end = renderer_src.index("    # ---- 思考内容 ----")
    block = renderer_src[begin:end]
    assert "self._record(" not in block, "命令输入/输出不得写入 OutputHistory"
    print("✅ /t/OutputHistory 不接入；Channel/host 不解析策略")


def test_transcript_window_filter_is_page_local():
    """分页输出边界过滤：cursor 仍是事件 seq；过滤不改 TranscriptWindow。"""
    root, ctx, journal = _new_journal_ctx()
    try:
        ctx.add_user("u1")
        ctx.add_assistant(Turn(role="assistant", parts=[
            Part(type="text", text="a1")]))
        _append_command(ctx, "/diff", "diff output", "c1")
        ctx.add_user("u2")
        ctx.add_assistant(Turn(role="assistant", parts=[
            Part(type="text", text="a2")]))
        ctx.flush_event_journal()
        window = TranscriptWindow(EventJournal(root, "s1"), page_events=100,
                                  max_cached_pages=2)
        page = window.tail(100)
        assert any(r.kind == "sys_command" for r in page.records)
        filtered = filter_display_records(
            page.records, _policy(**{"/diff": "none"}))
        assert not any(r.kind == "sys_command" for r in filtered)
        assert page.end_seq > 0
        assert window.cached_pages >= 1
        print("✅ 分页边界过滤：窗口/游标语义不变")
    finally:
        journal.close()


if __name__ == "__main__":
    setup_stdout()
    tests = [
        test_policy_levels_and_exact_overrides,
        test_invalid_levels_fail_visible,
        test_filter_records_and_messages_pair_output_by_call_id,
        test_live_output_always_visible,
        test_live_errors_always_visible,
        test_cost_none_live_visible_replay_hidden,
        test_product_view_filtered_while_audit_complete,
        test_default_both_and_model_context_unchanged,
        test_t_output_history_and_channel_do_not_parse_policy,
        test_transcript_window_filter_is_page_local,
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
        print(f"\n命令可见性测试: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\n命令可见性测试全部通过 ✅（{len(tests)} 项）")
