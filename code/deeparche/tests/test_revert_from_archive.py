"""Phase 4a 跨窗口回滚（OUT-000346 / PLAN-000281）。

锁定：
- `FileSessionStore.load_window_at(target_seq)` 用最近 prior window +
  `through..target` 构造分支；无 prior window ⇒ 显式全量分支（branch_full）；
- 分支不混入目标之后的 summary/compaction；
- `/revert` 目标在窗口前：分支 Context + apply_revert，模型字节与全量投影一致；
- `/revert undo` 同样走分支上下文；
- messages_log 只由目标分支派生；
- prior window 路径不调用 `load_events`；
- 文件快照/undo 栈语义不变。

运行：python tests/test_revert_from_archive.py
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

from deeparche.core.context import ContextManager, KIND_BRANCH  # noqa: E402
from deeparche.core.event_window import (  # noqa: E402
    ContextWindowCheckpoint, ContextWindowError)
from deeparche.core.loop import AgentLoop  # noqa: E402
from deeparche.core.tools import ToolRegistry  # noqa: E402
from deeparche.core.types import Part, Turn, Usage  # noqa: E402
from deeparche.llm.pricing import CostTracker  # noqa: E402
from deeparche.orch.event_journal import EventJournal  # noqa: E402
from deeparche.orch.session import FileSessionStore  # noqa: E402
from deeparche.orch.transcript import (  # noqa: E402
    DisplayProjector, turn_dicts)
from deeparche.product.orch.actions.base import (  # noqa: E402
    CommandContext, save_session)
from deeparche.product.orch.actions.revert import (  # noqa: E402
    cmd_sessions_revert)
from deeparche.product.orch.revert import (  # noqa: E402
    TimelineIndex, begin_turn_snapshot, record_turn_snapshot, undo_head)
from deeparche.tests.support.context_fixture import prompt_spec_dict  # noqa: E402


def _canon(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))


@contextlib.contextmanager
def _no_load_events():
    """分支路径守卫：`load_events` 一经调用立即失败。"""
    import deeparche.orch.event_journal as journal_mod

    original = journal_mod.load_events

    def _boom(*args, **kwargs):
        raise AssertionError("分支回滚路径调用了 load_events（全量读取）")

    journal_mod.load_events = _boom
    try:
        yield
    finally:
        journal_mod.load_events = original


def _root() -> Path:
    return Path(tempfile.mkdtemp(prefix="revert_archive_")) / "sessions"


def _build_session(store: FileSessionStore, sid: str = "s1", *,
                   pairs: int = 16,
                   compact_at: tuple[int, ...] = (4, 8)) -> dict:
    """建立带两次中间压缩的真实事件会话。"""
    ctx = ContextManager("SYS")
    journal = EventJournal(store.sessions_dir, sid)
    ctx.attach_event_journal(journal)
    ctx.ensure_epoch("SYS", [])
    user_ids: dict[int, str] = {}
    for i in range(pairs):
        ctx.add_user(f"u{i}")
        user_ids[i] = str(ctx.turns[-1].event_id)
        ctx.add_assistant(
            Turn(role="assistant",
                 parts=[Part(type="text", text=f"a{i}")]),
            usage=Usage(input_tokens=100 + i, output_tokens=1))
        if i in compact_at:
            ctx.apply_compaction({
                "summary": f"SUM{i}", "source": "model", "index": i,
                "tail_start_id": user_ids[i],
                "pinned_ids": [], "prefix_ids": [],
            })
    ctx.build_request(mark_sent=True)
    ctx.mark_delivered()
    ledger = ctx.export_usage()
    # Phase 5b：活动 Context 只保留热窗口；全量历史从 EventJournal 读取。
    ctx.flush_event_journal()
    events = list(journal.iter_events())
    journal.close()
    store.save_index(
        sid, system_prompt="SYS", system_spec=prompt_spec_dict("SYS"),
        cost_data={}, checkpoint={"usage_ledger": ledger},
        message_count=0, count_is_estimate=False)
    return {"events": events, "ledger": ledger, "user_ids": user_ids}


def _visible_records(events) -> list:
    return [r for r in DisplayProjector.project(events) if r.visible]


def _expected_targets(events, n: int) -> list[tuple[str | None, str | None]]:
    """按 DisplayProjector 计算 `/revert n` 的逐步 (target, branch_head)。"""
    records = _visible_records(events)
    users = [r for r in records if r.kind == "turn" and r.role == "user"]
    head = records[-1] if records else None
    out: list[tuple[str | None, str | None]] = []
    for k in range(1, n + 1):
        rec = users[-k]
        idx = next(i for i, r in enumerate(records) if r is rec)
        prev = records[idx - 1] if idx > 0 else None
        out.append((prev.event_id if prev is not None else None,
                    head.event_id if head is not None else None))
        head = prev
    return out


def _expected_target(events, n: int) -> tuple[str | None, str | None]:
    """按 DisplayProjector 计算 `/revert n` 的最终 target / 首步 branch head。"""
    targets = _expected_targets(events, n)
    return targets[-1][0], targets[0][1]


def _seq_of(events, event_id: str) -> int:
    return next(int(e["seq"]) for e in events if e["event_id"] == event_id)


def _open_command_ctx(store: FileSessionStore, golden: dict,
                      sid: str = "s1", *, checkpoint=None):
    """窗口化 resume 后构造 CommandContext（写前日志挂同一 session）。"""
    loaded = store.load_window(sid)
    assert loaded is not None and loaded["windowed"] is True
    checkpoint_obj = ContextWindowCheckpoint.from_dict(loaded["context_window"])
    context = ContextManager.from_window(
        "SYS", loaded["events"], checkpoint_obj,
        usage_ledger=golden["ledger"], archive=loaded["event_archive"])
    journal = EventJournal(store.sessions_dir, sid)
    context.attach_event_journal(journal)

    class _Session:
        session_id = sid
        system_message = "SYS"
        checkpoint = {"usage_ledger": golden["ledger"]}

        def _bind_system_spec(self, spec):
            self.system_message = spec.render()

    session = _Session()
    components = SimpleNamespace(
        context=context, loop=None, checkpoint=checkpoint,
        compaction=None, session=session)
    loop = AgentLoop(None, context, ToolRegistry())
    components.loop = loop
    ctx = CommandContext(
        loop=loop, context=context, session=session,
        components=components, tools=ToolRegistry(),
        master_tools=ToolRegistry(),
        cost_tracker=CostTracker(pricing=None), session_mgr=store,
        writer_owner="test-root-owner",
        current_session_id=sid,
        messages_log=turn_dicts(DisplayProjector.project(context.events)))
    ctx._confirm_impl = lambda prompt, command, args: True
    out: list[str] = []
    ctx.emit = lambda text, level="info": out.append(text)
    return ctx, journal, out


def _restart(store: FileSessionStore, sid: str = "s1"):
    """模拟进程重启：只经 load_window + rebuild_core（不读全量）。"""
    from deeparche.orch.resume import rebuild_core

    loaded = store.load_window(sid)
    assert loaded is not None, "会话不存在"
    loop = AgentLoop(None, ContextManager("SYS"), ToolRegistry())
    context, loop = rebuild_core(
        loaded, loaded.get("transcript") or [], 0,
        loop=loop, tools=ToolRegistry(), require_spec=True,
        owner_id="test-root-owner", session_store=store)
    return loaded, context, loop


def _close_journal(context) -> None:
    journal = getattr(context, "event_journal", None)
    if journal is not None:
        journal.close()


def test_load_window_at_prior_window_and_full_branch():
    """load_window_at：prior window 分支 / 无 prior window 全量分支。"""
    store = FileSessionStore(_root())
    full = _build_session(store)["events"]

    # a5（u6 之前）在 comp1 之后、comp2 之前 ⇒ 用 comp1 窗口分支。
    prev = _expected_target(full, 10)[0]
    target_seq = _seq_of(full, prev)
    with _no_load_events():
        loaded = store.load_window_at("s1", target_seq)
    assert loaded is not None
    assert loaded["windowed"] is True and loaded["branch_full"] is False
    summaries = [e["payload"].get("summary") for e in loaded["events"]
                 if e["kind"] == "sys_compaction"]
    assert "SUM4" in summaries and "SUM8" not in summaries
    assert loaded["context_window"]["summary_event_id"] in {
        e["event_id"] for e in loaded["events"]}
    assert all(int(e["seq"]) <= target_seq
               or e["kind"] == "sys_compaction"
               for e in loaded["events"])
    assert loaded["next_seq"] > target_seq

    # 目标 = 压缩事件本身（through 边界）：窗口仍可用，窗口边界事件必须
    # 一并返回（其 seq = through+1 > target，但属 schema 必需）。
    comp1 = next(e for e in full
                 if e["kind"] == "sys_compaction"
                 and e["payload"].get("summary") == "SUM4")
    with _no_load_events():
        at_comp = store.load_window_at("s1", int(comp1["seq"]))
    assert at_comp is not None and at_comp["windowed"] is True
    assert at_comp["window_through"] == int(comp1["seq"])
    assert any(e["kind"] == "sys_compaction"
               and int(e["seq"]) == int(comp1["seq"])
               for e in at_comp["events"])

    # a0（u1 之前）在 comp1 之前 ⇒ 无 prior window：显式全量分支。
    prev0 = _expected_target(full, 15)[0]
    seq0 = _seq_of(full, prev0)
    with _no_load_events():
        full_branch = store.load_window_at("s1", seq0)
    assert full_branch is not None
    assert full_branch["windowed"] is False
    assert full_branch["branch_full"] is True
    assert "分支" in full_branch["branch_note"]
    assert all(int(e["seq"]) <= seq0 for e in full_branch["events"])
    print("✅ load_window_at：prior window 分支 + 无 prior window 全量分支")


def test_load_window_at_fails_visible_on_missing_schema():
    """有 compaction 无 window ⇒ load_window_at fail-visible（不兼容双读）。"""
    store = FileSessionStore(_root())
    ctx = ContextManager("SYS")
    journal = EventJournal(store.sessions_dir, "old")
    ctx.attach_event_journal(journal)
    ctx.ensure_epoch("SYS", [])
    ctx.add_user("u0")
    ctx.add_assistant(Turn(role="assistant",
                           parts=[Part(type="text", text="a0")]))
    ctx.append_control("sys_compaction", {
        "summary": "old", "source": "model", "index": 1,
        "tail_start_id": None, "pinned_ids": [], "prefix_ids": [],
    }, critical=True)
    comp_seq = int(ctx.events[-1].seq)
    ctx.flush_event_journal()
    journal.close()
    try:
        store.load_window_at("old", comp_seq)
    except ContextWindowError as exc:
        assert "schema" in str(exc) or "sys_context_window" in str(exc), exc
    else:
        raise AssertionError("缺窗口 schema 必须 fail-visible")
    print("✅ load_window_at：旧/缺窗口 schema fail-visible")


def test_revert_to_prior_window_branch_bytes_and_messages():
    """/revert 目标在窗口前（prior window）：分支字节/消息与全量投影一致。"""
    store = FileSessionStore(_root())
    golden = _build_session(store)
    full = golden["events"]
    ctx, journal, _out = _open_command_ctx(store, golden)
    n = 10
    target, _head = _expected_target(full, n)
    with _no_load_events():
        cmd_sessions_revert(ctx, f"both turn {n}")
    branch_summaries = [e.payload.get("summary")
                        for e in ctx.context.events
                        if e.kind == "sys_compaction"]
    assert "SUM8" not in branch_summaries, branch_summaries
    assert "SUM4" in branch_summaries, branch_summaries
    expected = ContextManager.from_events("SYS", full)
    expected.apply_revert(target)
    assert _canon(ctx.context.build_messages(mark_sent=False)) == _canon(
        expected.build_messages(mark_sent=False))
    assert ctx.loop.context is ctx.context, "loop 必须 bind 分支 Context"
    assert ctx.components.context is ctx.context, "components.context 必须跟随"
    assert ctx.components.loop is ctx.loop, "components.loop 必须同一实例"
    assert _canon(ctx.messages_log) == _canon(
        turn_dicts(DisplayProjector.project(ctx.context.events)))
    assert "SUM8" not in _canon(ctx.messages_log)
    assert ctx.session.checkpoint["revert_stack"][-1][
        "target_event_id"] == target
    journal.close()
    print("✅ /revert 窗口前：prior window 分支字节/模型一致（不读全量）")


def test_revert_without_prior_window_full_branch():
    """无 prior window：显式全量分支只到 target，仍与全量投影字节一致。"""
    store = FileSessionStore(_root())
    golden = _build_session(store)
    full = golden["events"]
    ctx, journal, _out = _open_command_ctx(store, golden)
    target, _head = _expected_target(full, 15)
    loaded = store.load_window_at("s1", _seq_of(full, target))
    assert loaded is not None and loaded["branch_full"] is True
    with _no_load_events():
        cmd_sessions_revert(ctx, "both turn 15")
    assert not [e for e in ctx.context.events
                if e.kind == "sys_compaction"], "全量分支不得含目标后压缩"
    expected = ContextManager.from_events("SYS", full)
    expected.apply_revert(target)
    assert _canon(ctx.context.build_messages(mark_sent=False)) == _canon(
        expected.build_messages(mark_sent=False))
    journal.close()
    print("✅ /revert 无 prior window：显式全量分支字节一致")


def test_revert_in_current_window_uses_in_place():
    """目标在 durable 窗口边界之后：仍在当前 Context 上 apply_revert。"""
    store = FileSessionStore(_root())
    golden = _build_session(store)
    full = golden["events"]
    ctx, journal, _out = _open_command_ctx(store, golden)
    original = ctx.context
    target, _head = _expected_target(full, 1)
    cmd_sessions_revert(ctx, "both turn 1")
    assert ctx.context is original, "窗口内目标不得重建 Context"
    expected = ContextManager.from_events("SYS", full)
    expected.apply_revert(target)
    assert _canon(ctx.context.build_messages(mark_sent=False)) == _canon(
        expected.build_messages(mark_sent=False))
    assert _canon(ctx.messages_log) == _canon(
        turn_dicts(DisplayProjector.project(ctx.context.events)))
    journal.close()
    print("✅ /revert 窗口内：in-place（不重建）且字节一致")


def test_revert_undo_branch_and_messages():
    """/revert undo：视图头目标走分支上下文，messages_log 同步。"""
    store = FileSessionStore(_root())
    golden = _build_session(store)
    full = golden["events"]
    ctx, journal, _out = _open_command_ctx(store, golden)
    cmd_sessions_revert(ctx, "both turn 10")          # 目标在 comp1 窗口（分支）
    head, head_seq = undo_head(ctx.session.checkpoint, 1)
    assert head == ctx.session.checkpoint["revert_stack"][-1][
        "branch_head_event_id"]
    with _no_load_events():
        cmd_sessions_revert(ctx, "undo 1")
    expected = ContextManager.from_events("SYS", full)
    expected.apply_revert(head)
    assert _canon(ctx.context.build_messages(mark_sent=False)) == _canon(
        expected.build_messages(mark_sent=False))
    assert ctx.loop.context is ctx.context, "loop 必须 bind 撤销目标 Context"
    assert ctx.components.context is ctx.context, "components.context 必须跟随"
    assert ctx.components.loop is ctx.loop, "components.loop 必须同一实例"
    assert _canon(ctx.messages_log) == _canon(
        turn_dicts(DisplayProjector.project(ctx.context.events)))
    assert len(ctx.session.checkpoint["revert_stack"]) == 9, \
        "undo 1 只撤销一个单轮条目（/revert 10 = 10 条）"
    journal.close()
    print("✅ /revert undo：分支上下文 + messages_log 一致")


def _expected_messages(events: list[dict], target: str | None):
    expected = ContextManager.from_events("SYS", events)
    expected.apply_revert(target)
    return expected.build_messages(mark_sent=False)


def _branch_events(journal) -> list[dict]:
    return [e for e in journal.iter_events()
            if e.get("kind") == KIND_BRANCH]


def test_revert_in_window_save_resume_durable_branch():
    """P1-1：窗口内 /revert -> save -> resume（durable sys_branch）。"""
    store = FileSessionStore(_root())
    golden = _build_session(store)
    full = golden["events"]
    ctx, journal, _out = _open_command_ctx(store, golden)
    target, _head = _expected_target(full, 1)
    with _no_load_events():
        cmd_sessions_revert(ctx, "both turn 1")
        ctx.context.flush_event_journal()
        branches = _branch_events(journal)
        assert len(branches) == 1, branches
        assert not [e for e in journal.iter_events()
                    if e.get("kind") == "sys_revert"], \
            "B3：不得再产生 sys_revert 第二事件"
        payload = branches[0]["payload"]
        for key in ("branch_id", "target_event_id", "target_seq",
                    "source_window_id", "branch_head_event_id", "reason"):
            assert key in payload, (key, payload)
        assert "revert_event_id" not in payload, payload
        assert payload["reason"] == "revert"
        assert payload["target_event_id"] == target
        journal.close()
        loaded, resumed, _loop = _restart(store)
        try:
            assert loaded["branch"] is not None
            assert loaded["branch"]["reason"] == "revert"
            assert loaded["branch_full"] is False
            assert _canon(resumed.build_messages(mark_sent=False)) == _canon(
                _expected_messages(full, target))
            assert not any(t.event_id == branches[0]["event_id"]
                           for t in resumed.turns), "sys_branch 不得成为模型 turn"
        finally:
            _close_journal(resumed)
    print("✅ /revert 窗口内：durable sys_branch -> save -> resume 字节一致")


def test_cross_window_revert_save_resume_durable_branch():
    """P1-2：跨窗口 /revert -> save -> resume；目标后的旧摘要不混入。"""
    store = FileSessionStore(_root())
    golden = _build_session(store)
    full = golden["events"]
    ctx, journal, _out = _open_command_ctx(store, golden)
    target, _head = _expected_target(full, 10)
    with _no_load_events():
        cmd_sessions_revert(ctx, "both turn 10")
        ctx.context.flush_event_journal()
        journal.close()
        loaded, resumed, _loop = _restart(store)
        try:
            assert loaded["branch"] is not None
            assert loaded["branch"]["target_event_id"] == target
            assert loaded["branch_full"] is False
            summaries = [e["payload"].get("summary")
                         for e in loaded["events"]
                         if e["kind"] == "sys_compaction"]
            assert "SUM4" in summaries and "SUM8" not in summaries, summaries
            messages = resumed.build_messages(mark_sent=False)
            assert _canon(messages) == _canon(
                _expected_messages(full, target))
            joined = _canon(messages)
            assert "SUM8" not in joined, "目标后的旧压缩不得混入分支"
            assert "u15" not in joined, "目标后的旧 turn 不得混入分支"
        finally:
            _close_journal(resumed)
    print("✅ /revert 跨窗口：save -> resume；旧 summary/turn 不混入")


def test_revert_undo_save_resume_durable_branch():
    """P1-2：/revert undo -> save -> resume（reason=undo）。"""
    store = FileSessionStore(_root())
    golden = _build_session(store)
    full = golden["events"]
    ctx, journal, _out = _open_command_ctx(store, golden)
    cmd_sessions_revert(ctx, "both turn 10")
    head, _head_seq = undo_head(ctx.session.checkpoint, 1)
    with _no_load_events():
        cmd_sessions_revert(ctx, "undo 1")
        ctx.context.flush_event_journal()
        branches = _branch_events(journal)
        assert branches and branches[-1]["payload"]["reason"] == "undo"
        journal.close()
        loaded, resumed, _loop = _restart(store)
        try:
            assert loaded["branch"]["reason"] == "undo"
            assert _canon(resumed.build_messages(mark_sent=False)) == _canon(
                _expected_messages(full, head))
            assert "SUM8" not in _canon(
                resumed.build_messages(mark_sent=False))
        finally:
            _close_journal(resumed)
    print("✅ /revert undo：save -> resume（durable undo 分支）")


def test_branch_new_turn_survives_resume():
    """P1-2：分支后继续新 turn -> resume 含目标分支 + 新 turn。"""
    store = FileSessionStore(_root())
    golden = _build_session(store)
    full = golden["events"]
    ctx, journal, _out = _open_command_ctx(store, golden)
    _target, _head = _expected_target(full, 10)
    cmd_sessions_revert(ctx, "both turn 10")
    ctx.context.add_user("branch-new-user")
    ctx.context.add_assistant(Turn(
        role="assistant", parts=[Part(type="text", text="branch-new-assistant")]))
    live = ctx.context.build_messages(mark_sent=False)
    save_session(ctx)
    with _no_load_events():
        ctx.context.flush_event_journal()
        journal.close()
        loaded, resumed, _loop = _restart(store)
        try:
            assert loaded["branch"] is not None
            resumed_messages = resumed.build_messages(mark_sent=False)
            assert _canon(resumed_messages) == _canon(live)
            assert "branch-new-user" in _canon(resumed_messages)
            assert "SUM8" not in _canon(resumed_messages)
            assert "u7" not in _canon(resumed_messages)
        finally:
            _close_journal(resumed)
    print("✅ 分支后新 turn：save -> resume 保留分支 + 新 turn")


def test_branch_persistent_survives_resume():
    """P1-5：分支 persistent -> 新 turn -> save -> resume 仍包含。"""
    store = FileSessionStore(_root())
    golden = _build_session(store)
    full = golden["events"]
    ctx, journal, _out = _open_command_ctx(store, golden)
    ctx.context.inject_persistent("PERSIST-RULES")
    _target, _head = _expected_target(full, 10)
    cmd_sessions_revert(ctx, "both turn 10")
    assert [p["text"] for p in ctx.context.list_persistent()] == [
        "PERSIST-RULES"], "分支不得丢失 persistent"
    ctx.context.add_user("after-persist")
    ctx.context.add_assistant(Turn(
        role="assistant", parts=[Part(type="text", text="ok")]))
    live = ctx.context.build_messages(mark_sent=False)
    assert "PERSIST-RULES" in _canon(live)
    save_session(ctx)
    checkpoint = (store.load_window("s1") or {}).get("checkpoint") or {}
    assert [p["text"] for p in checkpoint.get("persistent") or []] == [
        "PERSIST-RULES"], checkpoint.get("persistent")
    with _no_load_events():
        ctx.context.flush_event_journal()
        journal.close()
        loaded, resumed, _loop = _restart(store)
        try:
            assert [p["text"] for p in resumed.list_persistent()] == [
                "PERSIST-RULES"]
            assert _canon(resumed.build_messages(mark_sent=False)) == _canon(
                live)
        finally:
            _close_journal(resumed)
    print("✅ 分支 persistent：新 turn -> save -> resume 仍包含")


def test_full_branch_without_prior_window_save_resume():
    """P1-2：无 prior window -> 显式全量分支 -> save -> resume。"""
    store = FileSessionStore(_root())
    golden = _build_session(store)
    full = golden["events"]
    ctx, journal, _out = _open_command_ctx(store, golden)
    target, _head = _expected_target(full, 15)
    with _no_load_events():
        cmd_sessions_revert(ctx, "both turn 15")
        ctx.context.flush_event_journal()
        journal.close()
        loaded, resumed, _loop = _restart(store)
        try:
            assert loaded["branch"] is not None
            assert loaded["branch_full"] is True
            assert loaded["branch_note"]
            assert not [e for e in loaded["events"]
                        if e["kind"] == "sys_compaction"]
            assert _canon(resumed.build_messages(mark_sent=False)) == _canon(
                _expected_messages(full, target))
        finally:
            _close_journal(resumed)
    print("✅ 无 prior window：显式全量分支 -> save -> resume")


def test_unbounded_branch_save_resume():
    """P1-1：无 compaction 会话的 /revert -> save -> resume（无窗口分支）。"""
    store = FileSessionStore(_root())
    ctx0 = ContextManager("SYS")
    journal = EventJournal(store.sessions_dir, "s1")
    ctx0.attach_event_journal(journal)
    ctx0.ensure_epoch("SYS", [])
    for i in range(6):
        ctx0.add_user(f"u{i}")
        ctx0.add_assistant(Turn(role="assistant",
                                parts=[Part(type="text", text=f"a{i}")]))
    ledger = ctx0.export_usage()
    ctx0.flush_event_journal()
    full = list(journal.iter_events())
    journal.close()
    store.save_index("s1", system_prompt="SYS",
                     system_spec=prompt_spec_dict("SYS"), cost_data={},
                     checkpoint={"usage_ledger": ledger}, message_count=0, count_is_estimate=False)

    loaded = store.load_window("s1")
    assert loaded is not None and loaded["unbounded"] is True
    context = ContextManager.from_unbounded(
        "SYS", loaded["events"], usage_ledger=ledger)
    wjournal = EventJournal(store.sessions_dir, "s1")
    context.attach_event_journal(wjournal, sync=False)

    class _Session:
        session_id = "s1"
        system_message = "SYS"
        checkpoint: dict = {}

        def _bind_system_spec(self, spec):
            self.system_message = spec.render()

    session = _Session()
    session.checkpoint = {"usage_ledger": ledger}
    comps = SimpleNamespace(context=context, loop=None, checkpoint=None,
                            compaction=None, session=session)
    loop = AgentLoop(None, context, ToolRegistry())
    comps.loop = loop
    cmd_ctx = CommandContext(
        loop=loop, context=context, session=session, components=comps,
        tools=ToolRegistry(), master_tools=ToolRegistry(),
        cost_tracker=CostTracker(pricing=None), session_mgr=store,
        current_session_id="s1",
        messages_log=turn_dicts(DisplayProjector.project(context.events)))
    cmd_ctx._confirm_impl = lambda prompt, command, args: True
    cmd_ctx.emit = lambda text, level="info": None
    target, _head = _expected_target(full, 2)
    with _no_load_events():
        cmd_sessions_revert(cmd_ctx, "both turn 2")
        assert _branch_events(wjournal)
        wjournal.close()
        loaded2, resumed, _loop = _restart(store)
        try:
            assert loaded2["branch"] is not None
            assert loaded2["branch_full"] is True
            assert _canon(resumed.build_messages(mark_sent=False)) == _canon(
                _expected_messages(full, target))
        finally:
            _close_journal(resumed)
    print("✅ 无窗口会话：/revert -> save -> resume（显式全量分支）")


def test_branch_then_new_window_resumes_via_window():
    """P1-2：branch 后新 compaction（窗口更新）-> resume 走窗口原路径。"""
    store = FileSessionStore(_root())
    golden = _build_session(store)
    full = golden["events"]
    ctx, journal, _out = _open_command_ctx(store, golden)
    cmd_sessions_revert(ctx, "both turn 10")
    ctx.context.add_user("post-branch")
    post_user_id = str(ctx.context.turns[-1].event_id)
    ctx.context.add_assistant(Turn(
        role="assistant", parts=[Part(type="text", text="post-branch-a")]))
    ctx.context.apply_compaction({
        "summary": "NEWSUM", "source": "model", "index": 9,
        "tail_start_id": post_user_id, "pinned_ids": [], "prefix_ids": [],
    })
    live = ctx.context.build_messages(mark_sent=False)
    save_session(ctx)
    with _no_load_events():
        ctx.context.flush_event_journal()
        journal.close()
        loaded, resumed, _loop = _restart(store)
        try:
            assert loaded["branch"] is None, "新窗口必须走窗口原路径"
            assert loaded["context_window"] is not None
            assert loaded["windowed"] is True
            assert _canon(resumed.build_messages(mark_sent=False)) == _canon(
                live)
            assert "NEWSUM" in _canon(
                resumed.build_messages(mark_sent=False))
        finally:
            _close_journal(resumed)
    print("✅ branch 后新窗口：resume 走 from_window 原路径（字节一致）")


def test_revert_file_snapshot_across_window():
    """跨窗口回滚的文件快照/undo 栈语义不变。"""
    if shutil.which("git") is None:
        print("  [跳过] git 不可用")
        return
    from deeparche.product.orch.checkpoint import SnapshotRepo

    work = tempfile.mkdtemp(prefix="revwin_")
    repo = SnapshotRepo(work, data_dir=os.path.join(work, ".snap"))
    store = FileSessionStore(_root())
    ctx_mgr = ContextManager("SYS")
    journal = EventJournal(store.sessions_dir, "s1")
    ctx_mgr.attach_event_journal(journal)
    ctx_mgr.ensure_epoch("SYS", [])
    checkpoint = {"baseline": repo.baseline()}
    components = SimpleNamespace(checkpoint=repo)
    user_ids: dict[int, str] = {}

    def _write(content: str) -> None:
        with open(os.path.join(work, "out.txt"), "w",
                  encoding="utf-8") as fh:
            fh.write(content)

    def _pair(i: int) -> None:
        ctx_mgr.add_user(f"u{i}")
        user_ids[i] = str(ctx_mgr.turns[-1].event_id)
        ctx_mgr.add_assistant(Turn(role="assistant", parts=[Part(
            type="tool_call", tool_call_id=f"c{i}", tool_name="write",
            tool_arguments={"path": "out.txt", "content": f"v{i}"})]))
        ctx_mgr.add_tool_result(f"c{i}", "write", "ok")
        ctx_mgr.add_assistant(Turn(role="assistant", parts=[Part(
            type="text", text=f"done{i}")]))
        ctx_mgr.close_turn("test")
        begin_turn_snapshot(checkpoint, components, ctx_mgr.events[-1].seq)
        _write(f"v{i}")
        record_turn_snapshot(checkpoint, components, ctx_mgr.events[-1].seq)

    for i in range(4):
        _pair(i)
    ctx_mgr.apply_compaction({
        "summary": "SUM", "source": "model", "index": 1,
        "tail_start_id": user_ids[3], "pinned_ids": [], "prefix_ids": []})
    for i in range(4, 8):
        _pair(i)
    ledger = ctx_mgr.export_usage()
    # Phase 5b：压缩后活动 Context 只保留热窗口；全量历史从 journal 读取。
    ctx_mgr.flush_event_journal()
    full = list(journal.iter_events())
    journal.close()
    store.save_index("s1", system_prompt="SYS",
                     system_spec=prompt_spec_dict("SYS"), cost_data={},
                     checkpoint={**checkpoint, "usage_ledger": ledger},
                     message_count=0, count_is_estimate=False)

    loaded = store.load_window("s1")
    ck = ContextWindowCheckpoint.from_dict(loaded["context_window"])
    wctx = ContextManager.from_window(
        "SYS", loaded["events"], ck, usage_ledger=ledger,
        archive=loaded["event_archive"])
    wjournal = EventJournal(store.sessions_dir, "s1")
    wctx.attach_event_journal(wjournal)

    class _Session:
        session_id = "s1"
        system_message = "SYS"
        checkpoint: dict = {}

        def _bind_system_spec(self, spec):
            self.system_message = spec.render()

    session = _Session()
    session.checkpoint = {**checkpoint, "usage_ledger": ledger}
    comps = SimpleNamespace(context=wctx, loop=None, checkpoint=repo,
                            compaction=None, session=session)
    loop = AgentLoop(None, wctx, ToolRegistry())
    comps.loop = loop
    cmd_ctx = CommandContext(
        loop=loop, context=wctx, session=session, components=comps,
        tools=ToolRegistry(), master_tools=ToolRegistry(),
        cost_tracker=CostTracker(pricing=None), session_mgr=store,
        current_session_id="s1", messages_log=[])
    cmd_ctx._confirm_impl = lambda prompt, command, args: True
    cmd_ctx.emit = lambda text, level="info": None
    target, _head = _expected_target(full, 4)   # a3（comp 之前）
    with _no_load_events():
        cmd_sessions_revert(cmd_ctx, "both turn 4")
    assert open(os.path.join(work, "out.txt"), encoding="utf-8").read() == "v3"
    cmd_sessions_revert(cmd_ctx, "undo 4")
    _after_undo = open(os.path.join(work, "out.txt"), encoding="utf-8").read()
    assert _after_undo == "v7", _after_undo

    # files-only + undo：文件来回，**上下文/窗口/分支零改动**（scope-aware）
    branch_before = len(_branch_events(wjournal))
    window_before = wctx.context_window
    messages_before = _canon(wctx.build_messages(mark_sent=False))
    with _no_load_events():
        cmd_sessions_revert(cmd_ctx, "files turn 1")
    assert open(os.path.join(work, "out.txt"), encoding="utf-8").read() == "v6"
    assert wctx.context_window is window_before, "files-only 不得换 window"
    assert _canon(wctx.build_messages(mark_sent=False)) == messages_before
    with _no_load_events():
        cmd_sessions_revert(cmd_ctx, "undo 1")
    _after_undo = open(os.path.join(work, "out.txt"), encoding="utf-8").read()
    assert _after_undo == "v7", _after_undo
    assert len(_branch_events(wjournal)) == branch_before, \
        "files-only undo 不得写 sys_branch"
    assert wctx.context_window is window_before, "files-only undo 不得换/清 window"
    assert _canon(wctx.build_messages(mark_sent=False)) == messages_before, \
        "files-only undo 不得 replay/改上下文"
    wjournal.close()
    shutil.rmtree(work, ignore_errors=True)
    print("✅ 跨窗口回滚：文件快照回退 + undo 恢复（语义不变）")


def test_revert_no_snapshot_uses_journal_page_segment():
    """PLAN-000500：无 turn delta 时不得从事件页派生文件（0 兼容）。"""
    if shutil.which("git") is None:
        print("  [跳过] git 不可用")
        return
    from deeparche.product.orch.checkpoint import SnapshotRepo

    work = tempfile.mkdtemp(prefix="revpage_")
    repo = SnapshotRepo(work, data_dir=os.path.join(work, ".snap"))
    baseline = repo.baseline()
    store = FileSessionStore(_root())
    ctx_mgr = ContextManager("SYS")
    journal = EventJournal(store.sessions_dir, "s1")
    ctx_mgr.attach_event_journal(journal)
    ctx_mgr.ensure_epoch("SYS", [])
    for i in range(2):
        ctx_mgr.add_user(f"u{i}")
        ctx_mgr.add_assistant(Turn(role="assistant", parts=[Part(
            type="tool_call", tool_call_id=f"c{i}", tool_name="write",
            tool_arguments={"path": f"out{i + 1}.txt", "content": "x"})]))
        ctx_mgr.add_tool_result(f"c{i}", "write", "ok")
        with open(os.path.join(work, f"out{i + 1}.txt"), "w",
                  encoding="utf-8") as fh:
            fh.write("x")
    ledger = ctx_mgr.export_usage()
    full = [e.to_dict() for e in ctx_mgr.events]
    ctx_mgr.flush_event_journal()
    journal.close()
    store.save_index("s1", system_prompt="SYS",
                     system_spec=prompt_spec_dict("SYS"), cost_data={},
                     checkpoint={"baseline": baseline,
                                 "usage_ledger": ledger},
                     message_count=0, count_is_estimate=False)

    context = ContextManager.from_events("SYS", full, usage_ledger=ledger)
    wjournal = EventJournal(store.sessions_dir, "s1")
    context.attach_event_journal(wjournal)

    class _Session:
        session_id = "s1"
        system_message = "SYS"
        checkpoint = {}

        def _bind_system_spec(self, spec):
            self.system_message = spec.render()

    session = _Session()
    session.checkpoint = {"baseline": baseline, "usage_ledger": ledger}
    comps = SimpleNamespace(context=context, loop=None, checkpoint=repo,
                            compaction=None, session=session)
    loop = AgentLoop(None, context, ToolRegistry())
    comps.loop = loop
    cmd_ctx = CommandContext(
        loop=loop, context=context, session=session, components=comps,
        tools=ToolRegistry(), master_tools=ToolRegistry(),
        cost_tracker=CostTracker(pricing=None), session_mgr=store,
        current_session_id="s1", messages_log=[])
    cmd_ctx._confirm_impl = lambda prompt, command, args: True
    cmd_ctx.emit = lambda text, level="info": None
    with _no_load_events():
        cmd_sessions_revert(cmd_ctx, "both turn 1")
    assert os.path.exists(os.path.join(work, "out2.txt")), \
        "无 turn delta 不得凭事件消息删除文件"
    assert os.path.exists(os.path.join(work, "out1.txt"))
    _stack = session.checkpoint.get("revert_stack") or []
    assert len(_stack) == 1 and _stack[0]["files"] == [], _stack
    wjournal.close()
    shutil.rmtree(work, ignore_errors=True)
    print("✅ 无轮次快照：不派生文件（gap 语义；对话照常回退）")


def test_load_window_at_revert_outside_window_falls_back():
    """段内 revert 目标不在 prior window ⇒ 该窗口不可承接 → 显式全量分支。"""
    store = FileSessionStore(_root())
    ctx = ContextManager("SYS")
    journal = EventJournal(store.sessions_dir, "s1")
    ctx.attach_event_journal(journal)
    ctx.ensure_epoch("SYS", [])
    user_ids: dict[int, str] = {}
    for i in range(10):
        ctx.add_user(f"u{i}")
        user_ids[i] = str(ctx.turns[-1].event_id)
        ctx.add_assistant(Turn(role="assistant", parts=[Part(
            type="text", text=f"a{i}")]))
        if i == 4:
            ctx.apply_compaction({
                "summary": "SUM", "source": "model", "index": 1,
                "tail_start_id": user_ids[4],
                "pinned_ids": [], "prefix_ids": []})
    # 窗口之后 revert 到窗口之前（a1）：热窗口已 evict 该目标，生产路径由
    # /revert 预检走分支重建。此处用全量分支 Context 写入 revert + 后续
    # 事件（load_window_at 的段内 revert 回退语义由下方断言验证）。
    ctx.flush_event_journal()
    base_events = list(journal.iter_events())
    branch = ContextManager.from_branch(
        "SYS", base_events, next_seq=int(base_events[-1]["seq"]) + 1)
    ctx.detach_event_journal()
    branch.attach_event_journal(journal, sync=False)
    branch.apply_revert(user_ids[1])
    for i in range(10, 13):
        branch.add_user(f"u{i}")
        branch.add_assistant(Turn(role="assistant", parts=[Part(
            type="text", text=f"a{i}")]))
    branch.flush_event_journal()
    full = list(journal.iter_events())
    journal.close()
    target_seq = int(full[-1]["seq"])
    with _no_load_events():
        loaded = store.load_window_at("s1", target_seq)
    assert loaded is not None
    assert loaded["windowed"] is False and loaded["branch_full"] is True
    assert "更早窗口" in loaded["branch_note"] or "全量" in loaded["branch_note"]
    assert all(int(e["seq"]) <= target_seq for e in loaded["events"])
    print("✅ load_window_at：段内 revert 目标不可承接 → 显式全量分支")


def test_timeline_index_matches_display_on_reset_and_revert():
    """TimelineIndex 的目标坐标与 DisplayProjector 在 reset/revert 边界一致。"""
    ctx = ContextManager("SYS")
    ctx.ensure_epoch("SYS", [])
    ctx.add_user("u0")
    ctx.add_assistant(Turn(role="assistant",
                           parts=[Part(type="text", text="a0")]))
    ctx.add_user("u1")
    ctx.add_assistant(Turn(role="assistant",
                           parts=[Part(type="text", text="a1")]))
    ctx.apply_revert(str(ctx.turns[0].event_id))
    ctx.add_user("rb")
    ctx.add_assistant(Turn(role="assistant",
                           parts=[Part(type="text", text="arb")]))
    ctx.inject("notice", kind="mcp")
    ctx.add_user("u2")
    ctx.add_assistant(Turn(role="assistant",
                           parts=[Part(type="text", text="a2")]))
    events = list(ctx.events)
    index = TimelineIndex.from_events(events)
    expected = _visible_records(events)
    assert [(n.event_id, n.kind, n.role) for n in index.records()] == [
        (r.event_id, r.kind, r.role) for r in expected]
    for n in (1, 2, 3):
        want = _expected_targets(events, n)
        got = index.turn_targets(n)
        assert [(t["target_event_id"], t["branch_head_event_id"])
                for t in got] == want, (got, want)
    # reset：非控制记录全部移除（TimelineIndex 与展示同语义）。
    ctx.clear()
    ctx.add_user("after-reset")
    events2 = list(ctx.events)
    idx2 = TimelineIndex.from_events(events2)
    expected2 = _visible_records(events2)
    assert [n.event_id for n in idx2.records()] == [
        r.event_id for r in expected2]
    print("✅ TimelineIndex：reset/revert 后目标坐标与展示投影一致")


if __name__ == "__main__":
    setup_stdout()
    for _fn in (
        test_load_window_at_prior_window_and_full_branch,
        test_load_window_at_fails_visible_on_missing_schema,
        test_revert_to_prior_window_branch_bytes_and_messages,
        test_revert_without_prior_window_full_branch,
        test_revert_in_current_window_uses_in_place,
        test_revert_undo_branch_and_messages,
        test_revert_in_window_save_resume_durable_branch,
        test_cross_window_revert_save_resume_durable_branch,
        test_revert_undo_save_resume_durable_branch,
        test_branch_new_turn_survives_resume,
        test_branch_persistent_survives_resume,
        test_full_branch_without_prior_window_save_resume,
        test_unbounded_branch_save_resume,
        test_branch_then_new_window_resumes_via_window,
        test_revert_file_snapshot_across_window,
        test_revert_no_snapshot_uses_journal_page_segment,
        test_load_window_at_revert_outside_window_falls_back,
        test_timeline_index_matches_display_on_reset_and_revert,
    ):
        _fn()
