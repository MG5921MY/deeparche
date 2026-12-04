"""Phase 3b 窗口化 session load / runtime resume（OUT-000344 / PLAN-000279）。

锁定：
- `FileSessionStore.load_window` 只读窗口 + through_seq 之后事件，不调用
  `load_events`；有 compaction 无 window ⇒ fail-visible；
- 无 compaction/window 的未压缩会话保持全量路径；
- `ContextManager.from_window` 用 durable checkpoint + 窗口事件重建，缺失
  prefix/pinned/tail 从 EventArchive 按 event_id 读取；模型字节与 Phase 3a 一致；
- `recover_window` repair 后走窗口化加载（不先全量）；
- `SessionRuntime.open` 的 `messages_log` 只装展示尾页，历史页由 page 读取；
- 跨窗口 revert 走 Phase 4 durable branch + `from_branch` 正常恢复；
  仅真正非法 schema/坐标保持 fail-visible。

运行：python tests/test_resume_window.py
"""

from __future__ import annotations

import contextlib
import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

from deeparche.core.context import (  # noqa: E402
    KIND_CLEANUP, KIND_CLEANUP_RESTORE, KIND_COMPACTION,
    ContextManager)
from deeparche.core.event_window import (  # noqa: E402
    ContextWindowCheckpoint, ContextWindowError)
from deeparche.core.loop import AgentLoop  # noqa: E402
from deeparche.core.request_cleanup import CleanupSettings  # noqa: E402
from deeparche.core.tools import ToolRegistry  # noqa: E402
from deeparche.core.types import Part, Turn, Usage  # noqa: E402
from deeparche.llm.pricing import CostTracker  # noqa: E402
from deeparche.orch.event_journal import EventJournal  # noqa: E402
from deeparche.orch.runtime import SessionRuntime  # noqa: E402
from deeparche.orch.session import FileSessionStore  # noqa: E402
from deeparche.orch.transcript import (  # noqa: E402
    DisplayProjector, turn_dicts, visible_count)
from deeparche.tests.support.context_fixture import prompt_spec_dict  # noqa: E402


def _canon(messages: list[dict]) -> str:
    return json.dumps(messages, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))


@contextlib.contextmanager
def _no_load_events():
    """窗口化路径守卫：`load_events` 一经调用立即失败。"""
    import deeparche.orch.event_journal as journal_mod

    original = journal_mod.load_events

    def _boom(*args, **kwargs):
        raise AssertionError("窗口化路径调用了 load_events（全量读取）")

    journal_mod.load_events = _boom
    try:
        yield
    finally:
        journal_mod.load_events = original


def _root() -> Path:
    return Path(tempfile.mkdtemp(prefix="resume_window_")) / "sessions"


def _build_session(store: FileSessionStore, sid: str = "s1", *,
                   pairs: int = 70, compact_at: int = 60,
                   pinned: tuple[int, ...] = (0,),
                   compact: bool = True,
                   close_journal: bool = True) -> dict:
    """写一个真实 events.jsonl 会话；返回黄金快照（字节/事件/窗口）。"""
    ctx = ContextManager("SYS")
    journal = EventJournal(store.sessions_dir, sid)
    ctx.attach_event_journal(journal)
    ctx.ensure_epoch("SYS", [])
    user_ids: dict[str, str] = {}
    for i in range(pairs):
        ctx.add_user(f"u{i}")
        user_ids[f"u{i}"] = str(ctx.turns[-1].event_id)
        ctx.add_assistant(
            Turn(role="assistant",
                 parts=[Part(type="text", text=f"a{i}")]),
            usage=Usage(input_tokens=100 + i, output_tokens=1))
    ctx.build_request(mark_sent=True)
    ctx.mark_delivered()
    if compact:
        ctx.apply_compaction({
            "summary": "SUM", "source": "model", "index": 3,
            "tail_start_id": user_ids[f"u{compact_at}"],
            "pinned_ids": [user_ids[f"u{i}"] for i in pinned],
            "prefix_ids": [],
        })
    before_bytes = _canon(ctx.build_messages(mark_sent=False))
    ledger = ctx.export_usage()
    # Phase 5b：活动 Context 已收缩到热窗口；黄金快照的全量历史只从
    # EventJournal（事件真源）读取。
    ctx.flush_event_journal()
    full_events = list(journal.iter_events())
    checkpoint = (ContextWindowCheckpoint.from_dict(
        next(e.payload for e in reversed(ctx.events)
             if e.kind == KIND_COMPACTION)).to_dict()
        if compact else None)
    window = (ctx.context_window.to_dict()
              if ctx.context_window is not None else None)
    if close_journal:
        journal.close()
    store.save_index(
        sid, system_prompt="SYS", system_spec=prompt_spec_dict("SYS"),
        cost_data={}, checkpoint={"usage_ledger": ledger},
        message_count=visible_count(DisplayProjector.project(full_events)), count_is_estimate=False)
    return {
        "context": ctx,
        "bytes": before_bytes,
        "events": full_events,
        "checkpoint": checkpoint,
        "window": window,
        "user_ids": user_ids,
        "ledger": ledger,
        "journal": journal,
    }


def _texts(events: list[dict]) -> list[str]:
    out: list[str] = []
    for ev in events:
        if ev.get("kind") != "turn":
            continue
        turn = (ev.get("payload") or {}).get("turn") or {}
        for part in turn.get("parts") or []:
            if part.get("type") == "text":
                out.append(str(part.get("text") or ""))
    return out


def _media() -> Part:
    return Part(type="media", media_base64="aGVsbG8=", mime_type="image/png",
                media_path="/tmp/a.png")


def _cleanup_settings() -> CleanupSettings:
    return CleanupSettings(
        enabled=True,
        manual_categories=("media", "tool_results"),
        auto_mode="on_413",
        auto_categories=("media",),
        auto_older_than_turns=12,
    )


def _open_ctx(store: FileSessionStore, sid: str = "s1"):
    ctx = ContextManager("SYS", cleanup=_cleanup_settings())
    journal = EventJournal(store.sessions_dir, sid)
    ctx.attach_event_journal(journal)
    ctx.ensure_epoch("SYS", [])
    return ctx, journal


def _pair(ctx: ContextManager, i: int, *,
          media: Part | None = None) -> str:
    ctx.add_user(f"u{i}", [media] if media is not None else None)
    user_id = str(ctx.turns[-1].event_id)
    ctx.add_assistant(
        Turn(role="assistant",
             parts=[Part(type="text", text=f"a{i}")]),
        usage=Usage(input_tokens=100 + i, output_tokens=1))
    return user_id


def _compact(ctx: ContextManager, tail_id: str) -> None:
    ctx.apply_compaction({
        "summary": "SUM", "source": "model", "index": 1,
        "tail_start_id": tail_id, "pinned_ids": [], "prefix_ids": [],
    })


def _cleanup(ctx: ContextManager, op_id: str, *,
             categories: tuple[str, ...] = ("media",),
             scope: str = "before_current"):
    from deeparche.core.request_cleanup import CleanupRule
    plan = ctx.cleanup_plan(categories=categories, scope=scope)
    if plan.targets:
        plan.op_id = op_id
        plan.rule = CleanupRule(
            op_id=op_id, categories=plan.rule.categories,
            scope=plan.rule.scope,
            older_than_turns=plan.rule.older_than_turns,
            reason=plan.rule.reason, created_at=plan.rule.created_at)
        ctx.apply_cleanup_plan(plan)
    return plan


def _finish(store: FileSessionStore, ctx: ContextManager, journal,
            sid: str = "s1") -> dict:
    bytes_ = _canon(ctx.build_messages(mark_sent=False))
    ledger = ctx.export_usage()
    ctx.flush_event_journal()
    events = list(journal.iter_events())
    journal.close()
    store.save_index(
        sid, system_prompt="SYS", system_spec=prompt_spec_dict("SYS"),
        cost_data={}, checkpoint={"usage_ledger": ledger},
        message_count=visible_count(DisplayProjector.project(events)), count_is_estimate=False)
    return {"bytes": bytes_, "events": events, "ledger": ledger}


def test_load_window_reads_window_and_tail_only():
    """windowed load：只读窗口引用 + tail；不调用 load_events。"""
    store = FileSessionStore(_root())
    golden = _build_session(store)
    full = golden["events"]
    expected_window = golden["checkpoint"]
    assert expected_window is not None

    with _no_load_events():
        loaded = store.load_window("s1")
        recovered = store.recover_window("s1")
    assert loaded is not None and recovered is not None
    assert loaded["windowed"] is True
    assert recovered["windowed"] is True
    assert loaded["context_window"] == expected_window
    assert loaded["compaction_index"] == 3

    full_ids = {e["event_id"] for e in full}
    loaded_ids = {e["event_id"] for e in loaded["events"]}
    window_ids = set(expected_window["window_event_ids"])
    assert window_ids <= loaded_ids, window_ids - loaded_ids
    assert len(loaded_ids) < len(full_ids)
    folded = full_ids - loaded_ids
    folded_texts = _texts([e for e in full if e["event_id"] in folded])
    assert "u0" not in folded_texts, "pinned 引用必须在窗口事件中"
    assert "u1" in folded_texts and "u7" in folded_texts, folded_texts[:10]

    full_records = DisplayProjector.project(full)
    messages = turn_dicts(loaded["transcript"])
    assert len(loaded["transcript"]) < len(full_records)
    assert len(messages) < len(turn_dicts(full_records))
    contents = [str(m.get("content") or "") for m in messages]
    assert "u69" in contents, contents[-4:]
    assert "u0" not in contents, "展示尾页不应包含折叠历史"
    assert "SUM" in contents, "尾页应保留压缩卡片（若在页内）"
    print("✅ load_window/recover_window：窗口+tail，不调用 load_events")


def test_load_window_uses_single_scan_seq_map():
    """P1-4：页 base 目标解析用单次扫描坐标映射；不逐 overlay get_event。"""
    store = FileSessionStore(_root())
    ctx, journal = _open_ctx(store)
    last_user = ""
    for i in range(40):
        last_user = _pair(ctx, i)
        ctx.append_control("sys_turn_meta", {
            "target_event_id": last_user, "duration_ms": i}, critical=True)
        ctx.append_control("sys_turn_meta", {
            "target_event_id": ctx.turns[-1].event_id,
            "duration_ms": i}, critical=True)
    _compact(ctx, last_user)
    ctx.flush_event_journal()
    journal.close()

    calls: list[str] = []
    original = EventJournal.get_event

    def _counting(self, event_id):
        calls.append(str(event_id))
        return original(self, event_id)

    EventJournal.get_event = _counting
    try:
        with _no_load_events():
            loaded = store.load_window("s1")
    finally:
        EventJournal.get_event = original
    assert loaded is not None and loaded["windowed"] is True
    assert calls == [], f"load_window 逐目标 get_event: {calls[:8]}"
    contents = [str(t.get("content") or "")
                for t in turn_dicts(loaded["transcript"])]
    assert any("u39" in c for c in contents), contents[-4:]
    assert any("a39" in c for c in contents), contents[-4:]
    print("✅ load_window：单次扫描坐标映射；无逐 overlay get_event")


def test_from_window_bytes_and_archive_resolution():
    """from_window：窗口字节一致；缺失引用从 EventArchive 按 id 读取。"""
    store = FileSessionStore(_root())
    golden = _build_session(store)
    loaded = store.load_window("s1")
    checkpoint = ContextWindowCheckpoint.from_dict(loaded["context_window"])

    resumed = ContextManager.from_window(
        "SYS", loaded["events"], checkpoint,
        usage_ledger=golden["ledger"], archive=loaded["event_archive"])
    assert _canon(resumed.build_messages(mark_sent=False)) == golden["bytes"]
    assert resumed.context_window is not None
    assert resumed.context_window.to_dict() == golden["window"]
    window_ids = set(checkpoint.window_event_ids)
    assert set(resumed._usage) <= window_ids
    assert resumed._sent_ids <= window_ids
    assert resumed._delivered_ids <= window_ids
    assert len(resumed._turns_cache or []) == len(resumed.turns)
    assert len(resumed.events) < len(golden["events"])

    # 只给 tail+epoch，窗口引用全部走归档 event_id 查找。
    through = int(checkpoint.through_seq)
    partial = [e for e in loaded["events"]
               if int(e["seq"]) > through
               or e.get("kind") == "epoch"]
    partial = [e for e in partial if e["event_id"] not in window_ids]
    via_archive = ContextManager.from_window(
        "SYS", partial, checkpoint,
        usage_ledger=golden["ledger"], archive=loaded["event_archive"])
    assert _canon(via_archive.build_messages(mark_sent=False)) == golden["bytes"]

    try:
        ContextManager.from_window("SYS", partial, checkpoint)
    except ContextWindowError:
        pass
    else:
        raise AssertionError("无归档时缺失窗口引用必须 fail-visible")

    class _EmptyArchive:
        def get_event(self, event_id):
            raise ContextWindowError(f"missing {event_id}")

        def page_before(self, seq, limit=100):
            raise NotImplementedError

        def page_after(self, seq, limit=100):
            raise NotImplementedError

    try:
        ContextManager.from_window("SYS", partial, checkpoint,
                                   archive=_EmptyArchive())
    except ContextWindowError:
        pass
    else:
        raise AssertionError("归档缺失引用必须 fail-visible")
    print("✅ from_window：模型字节一致 + 归档按 event_id 补齐引用")


def test_compaction_without_window_fails_visible():
    """有 compaction 无 window：load_window/recover_window 都必须可见失败。"""
    store = FileSessionStore(_root())
    ctx = ContextManager("SYS")
    journal = EventJournal(store.sessions_dir, "old")
    ctx.attach_event_journal(journal)
    ctx.ensure_epoch("SYS", [])
    ctx.add_user("u0")
    ctx.add_assistant(Turn(role="assistant",
                           parts=[Part(type="text", text="a0")]))
    ctx.append_control(KIND_COMPACTION, {
        "summary": "old", "source": "model", "index": 1,
        "tail_start_id": None, "pinned_ids": [], "prefix_ids": [],
    }, critical=True)
    ctx.flush_event_journal()
    journal.close()
    store.save_index("old", system_prompt="SYS", message_count=2, count_is_estimate=False)

    try:
        store.load_window("old")
    except ContextWindowError as exc:
        assert "schema" in str(exc) or "sys_context_window" in str(exc), exc
    else:
        raise AssertionError("有 compaction 无 window 必须 fail-visible")

    try:
        store.recover_window("old")
    except RuntimeError as exc:
        assert "窗口" in str(exc), exc
    else:
        raise AssertionError("recover_window 对旧/缺 schema 必须 fail-visible")
    print("✅ compaction 无 window：load_window/recover_window fail-visible")


def test_uncompressed_session_is_explicit_unbounded():
    """无 compaction/window：load_window 返回显式 UNBOUNDED（iter_events，
    不调用 load_events）；messages_log 仍是全量。"""
    store = FileSessionStore(_root())
    golden = _build_session(store, pairs=4, compact=False)
    with _no_load_events():
        loaded = store.load_window("s1")
    assert loaded is not None
    assert loaded["windowed"] is False
    assert loaded["unbounded"] is True
    assert "context_window" not in loaded
    assert len(loaded["events"]) == len(golden["events"])
    assert (turn_dicts(loaded["transcript"])
            == turn_dicts(DisplayProjector.project(golden["events"])))
    rebuilt = ContextManager.from_unbounded("SYS", loaded["events"])
    assert _canon(rebuilt.build_messages(mark_sent=False)) == golden["bytes"]
    print("✅ 未压缩会话：显式 UNBOUNDED（iter_events，不调用 load_events）")


def test_session_runtime_open_windowed_tail_messages():
    """SessionRuntime.open：窗口模型 + messages_log 只装展示尾页。"""
    store = FileSessionStore(_root())
    golden = _build_session(store)
    loaded = store.load_window("s1")

    class _Session:
        session_id = ""
        system_message = "SYS"
        checkpoint: dict = {}

        def _bind_system_spec(self, spec):
            self.system_message = spec.render()

    components = SimpleNamespace(
        session=_Session(),
        context=ContextManager("SYS"),
        loop=AgentLoop(None, ContextManager("SYS"), ToolRegistry()),
        tools=ToolRegistry(),
        cost_tracker=CostTracker(pricing=None),
    )
    with _no_load_events():
        rt = SessionRuntime.open(
            components, store, "s1", include_cost=False)
    assert rt.messages_log == turn_dicts(loaded["transcript"])
    contents = [str(m.get("content") or "") for m in rt.messages_log]
    assert "u69" in contents and "u0" not in contents, contents[:5]
    assert len(rt.messages_log) < len(
        turn_dicts(DisplayProjector.project(golden["events"])))
    assert rt.components.context.context_window is not None
    assert (_canon(rt.components.context.build_messages(mark_sent=False))
            == golden["bytes"])
    assert rt.components.session.system_message == "SYS"
    # P1-6：resume 后上下文必须挂**可写** EventJournal（同一 session id）。
    _journal = rt.components.context.event_journal
    assert _journal is not None, "resume 后 Context 未 attach EventJournal"
    assert _journal.session_id == "s1"
    assert getattr(_journal, "_read_only", True) is False
    rt.components.context.add_user("resume-attach")
    rt.components.context.flush_event_journal()
    assert _journal.latest_seq() == rt.components.context.events[-1].seq
    _journal.close()
    print("✅ SessionRuntime.open：窗口模型 + tail messages_log（字节不变）")


def test_session_store_has_no_full_load_or_recover():
    """Phase A：SessionStore 公开全量 `load`/`recover` 入口不存在。"""
    store = FileSessionStore(_root())
    assert not hasattr(store, "load"), "公开 load 必须删除"
    assert not hasattr(store, "recover"), "recover alias 必须删除"
    assert callable(getattr(store, "load_window", None))
    assert callable(getattr(store, "recover_window", None))
    print("✅ SessionStore 无 load/recover；load_window/recover_window 在位")


def test_runtime_rejects_store_without_window_interfaces():
    """Phase A：SessionRuntime.open 对旧 store fail-visible，不 fallback。"""
    class _OldStore:
        def load(self, sid):
            raise AssertionError("不得回退到全量 load")

        def recover(self, sid):
            raise AssertionError("不得回退到 recover")

    comp = SimpleNamespace(session=SimpleNamespace(session_id="s"))
    try:
        SessionRuntime.open(comp, _OldStore(), "s")
    except TypeError as exc:
        assert "load_window" in str(exc), exc
    else:
        raise AssertionError("缺 load_window/recover_window 的旧 store 未被拒绝")
    print("✅ SessionRuntime.open：旧 store 缺接口 fail-visible")


def test_revert_after_window_recovers_via_phase4_branch():
    """窗口后 revert：Phase 4 durable branch 正常恢复，不静默全量回读。"""
    store = FileSessionStore(_root())
    golden = _build_session(store, pairs=10, compact_at=6, pinned=(),
                            close_journal=False)
    ctx = golden["context"]
    # 目标 u8 在窗口之后：revert 需要 durable sys_branch 才能安全恢复。
    ctx.add_user("u8")
    target = str(ctx.turns[-1].event_id)
    target_seq = next(int(e.seq) for e in ctx.events
                      if str(e.event_id) == target)
    ctx.add_assistant(Turn(role="assistant",
                           parts=[Part(type="text", text="a8")]))
    source_window = ctx.context_window
    ctx.apply_branch_revert(
        target, target_seq=target_seq,
        source_window_id=(source_window.window_id
                          if source_window is not None else None),
        branch_head_event_id=None, reason="revert")
    ctx.flush_event_journal()
    golden["journal"].close()
    loaded = store.load_window("s1")
    assert loaded is not None and loaded["windowed"] is True
    assert loaded.get("branch"), "durable sys_branch 应被 load_window 识别"
    assert loaded["branch"].get("target_event_id") == target
    # Phase 4：分支恢复走 from_branch，而不是 from_window 的 Phase 3b 拒绝。
    branch = ContextManager.from_branch(
        "SYS", loaded["events"], next_seq=int(loaded["next_seq"]),
        usage_ledger=golden["ledger"])
    ids = {str(e.event_id) for e in branch.events}
    assert target in ids
    assert "u8" in [str(t.text) for t in branch.turns
                    if getattr(t, "role", "") == "user"]
    assert "u8" in str(branch.build_messages(mark_sent=False))
    print("✅ 窗口后 revert：Phase 4 durable branch 正常恢复")


def test_branch_transcript_uses_visible_projection():
    """A3：branch transcript 用分支可见投影，不重放 (target, branch] 隐藏事件。"""
    from deeparche.product.orch.transcript_view import messages_from_transcript
    store = FileSessionStore(_root())
    golden = _build_session(store, pairs=10, compact_at=6, pinned=(),
                            close_journal=False)
    ctx = golden["context"]
    ctx.add_user("BRANCH_TARGET_VISIBLE")
    target = str(ctx.turns[-1].event_id)
    target_seq = next(int(e.seq) for e in ctx.events
                      if str(e.event_id) == target)
    ctx.add_assistant(Turn(
        role="assistant",
        parts=[Part(type="text", text="BRANCH_HIDDEN_AFTER_TARGET")]))
    source_window = ctx.context_window
    ctx.apply_branch_revert(
        target, target_seq=target_seq,
        source_window_id=(source_window.window_id
                          if source_window is not None else None),
        branch_head_event_id=None, reason="revert")
    ctx.flush_event_journal()
    golden["journal"].close()
    loaded = store.load_window("s1")
    assert loaded is not None and loaded.get("branch")
    messages = messages_from_transcript(loaded.get("transcript") or [])
    text = "\n".join(
        str(m.get("content") or "") for m in messages
        if isinstance(m, dict))
    assert "BRANCH_TARGET_VISIBLE" in text, text[:300]
    assert "BRANCH_HIDDEN_AFTER_TARGET" not in text, text[:600]
    print("✅ branch transcript：分支可见投影；不含 hidden old events")


def test_reset_after_window_rebuilds_post_reset_view():
    """窗口后 reset 只清空视图：窗口化重建应得到 post-reset 字节。"""
    store = FileSessionStore(_root())
    golden = _build_session(store, pairs=10, compact_at=6, pinned=(),
                            close_journal=False)
    ctx = golden["context"]
    ctx.clear()
    ctx.ensure_epoch("SYS", [])
    ctx.add_user("after-reset")
    ctx.add_assistant(Turn(role="assistant",
                           parts=[Part(type="text", text="post")]))
    before = _canon(ctx.build_messages(mark_sent=False))
    ctx.flush_event_journal()
    golden["journal"].close()
    loaded = store.load_window("s1")
    assert loaded is not None and loaded["windowed"] is True
    resumed = ContextManager.from_window(
        "SYS", loaded["events"], loaded["context_window"],
        usage_ledger=golden["ledger"], archive=loaded["event_archive"])
    assert _canon(resumed.build_messages(mark_sent=False)) == before
    assert resumed.context_window is None
    assert [t.text for t in resumed.turns] == ["after-reset", "post"]
    print("✅ 窗口后 reset：post-reset 视图字节一致（不读折叠历史）")


def test_windowed_resume_preserves_active_cleanup_bytes():
    """活动 cleanup 目标在窗口 tail：windowed bytes == 全量 bytes。"""
    store = FileSessionStore(_root())
    ctx, journal = _open_ctx(store)
    for i in range(61):
        _pair(ctx, i, media=_media() if i == 60 else None)
    ctx.build_request(mark_sent=True)
    ctx.mark_delivered()
    ctx.add_user("current")
    plan = _cleanup(ctx, "cln-active")
    assert len(plan.targets) == 1, plan.targets
    ctx.add_assistant(Turn(role="assistant",
                           parts=[Part(type="text", text="acurrent")]))
    _compact(ctx, plan.targets[0].event_id)
    golden = _finish(store, ctx, journal)
    assert "[media omitted:" in golden["bytes"]
    assert "aGVsbG8=" not in golden["bytes"]

    with _no_load_events():
        loaded = store.load_window("s1")
    assert loaded is not None and loaded["windowed"] is True
    cleanup_events = [e for e in loaded["events"]
                      if e["kind"] == KIND_CLEANUP]
    assert len(cleanup_events) == 1, cleanup_events
    assert plan.op_id in str(cleanup_events[0]["payload"])
    checkpoint = ContextWindowCheckpoint.from_dict(loaded["context_window"])
    assert int(cleanup_events[0]["seq"]) <= checkpoint.through_seq
    assert plan.targets[0].event_id in checkpoint.window_event_ids

    _kwargs = dict(usage_ledger=golden["ledger"],
                   cleanup=_cleanup_settings(),
                   archive=loaded["event_archive"])
    resumed = ContextManager.from_window(
        "SYS", loaded["events"], checkpoint, **_kwargs)
    windowed_bytes = _canon(resumed.build_messages(mark_sent=False))
    assert windowed_bytes == golden["bytes"]
    assert "[media omitted:" in windowed_bytes
    assert "aGVsbG8=" not in windowed_bytes

    without_cleanup = [e for e in loaded["events"]
                       if e["kind"] != KIND_CLEANUP]
    degraded = ContextManager.from_window(
        "SYS", without_cleanup, checkpoint, **_kwargs)
    assert _canon(degraded.build_messages(mark_sent=False)) != golden["bytes"]
    print("✅ 活动 cleanup（目标在窗口 tail）：windowed bytes == 全量 bytes")


def test_windowed_resume_cleanup_restore_tail_not_applied():
    """cleanup 在窗口前、restore 在窗口后：恢复后不得再应用占位。"""
    store = FileSessionStore(_root())
    ctx, journal = _open_ctx(store)
    for i in range(61):
        _pair(ctx, i, media=_media() if i == 60 else None)
    ctx.build_request(mark_sent=True)
    ctx.mark_delivered()
    ctx.add_user("current")
    plan = _cleanup(ctx, "cln-active")
    assert len(plan.targets) == 1, plan.targets
    ctx.add_assistant(Turn(role="assistant",
                           parts=[Part(type="text", text="acurrent")]))
    _compact(ctx, plan.targets[0].event_id)
    ctx.cleanup_restore(plan.op_id)
    golden = _finish(store, ctx, journal)
    assert "[media omitted:" not in golden["bytes"]
    assert "aGVsbG8=" in golden["bytes"]

    with _no_load_events():
        loaded = store.load_window("s1")
    assert loaded is not None and loaded["windowed"] is True
    kinds = [e["kind"] for e in loaded["events"]]
    assert KIND_CLEANUP in kinds, "边界处 active cleanup 事件必须保留"
    assert KIND_CLEANUP_RESTORE in kinds, "窗口后 restore 必须作为 tail 保留"

    resumed = ContextManager.from_window(
        "SYS", loaded["events"],
        ContextWindowCheckpoint.from_dict(loaded["context_window"]),
        usage_ledger=golden["ledger"], cleanup=_cleanup_settings(),
        archive=loaded["event_archive"])
    assert resumed.cleanup_status()["active"] == []
    assert _canon(resumed.build_messages(mark_sent=False)) == golden["bytes"]
    print("✅ cleanup + restore：窗口化重建后不生效（bytes 一致）")


def test_window_boundary_cleanup_after_reset():
    """reset 前的 cleanup 不得跨窗口复活；活动 plan 只保留 reset 后的。"""
    store = FileSessionStore(_root())
    ctx, journal = _open_ctx(store)
    for i in range(6):
        _pair(ctx, i, media=_media() if i == 0 else None)
    ctx.build_request(mark_sent=True)
    ctx.mark_delivered()
    ctx.add_user("pre-reset")
    old_plan = _cleanup(ctx, "cln-old")
    assert len(old_plan.targets) == 1, old_plan.targets
    ctx.clear()
    ctx.ensure_epoch("SYS", [])
    tail_id = _pair(ctx, 6, media=_media())
    ctx.build_request(mark_sent=True)
    ctx.mark_delivered()
    ctx.add_user("current")
    new_plan = _cleanup(ctx, "cln-new")
    assert len(new_plan.targets) == 1, new_plan.targets
    ctx.add_assistant(Turn(role="assistant",
                           parts=[Part(type="text", text="acurrent")]))
    _compact(ctx, tail_id)
    golden = _finish(store, ctx, journal)

    with _no_load_events():
        loaded = store.load_window("s1")
    assert loaded is not None and loaded["windowed"] is True
    cleanup_events = [e for e in loaded["events"]
                      if e["kind"] == KIND_CLEANUP]
    assert len(cleanup_events) == 1, cleanup_events
    assert new_plan.op_id in str(cleanup_events[0]["payload"])
    assert old_plan.op_id not in str(loaded["events"])

    resumed = ContextManager.from_window(
        "SYS", loaded["events"],
        ContextWindowCheckpoint.from_dict(loaded["context_window"]),
        usage_ledger=golden["ledger"], cleanup=_cleanup_settings(),
        archive=loaded["event_archive"])
    active = resumed.cleanup_status()["active"]
    assert [p["op_id"] for p in active] == [new_plan.op_id], active
    assert _canon(resumed.build_messages(mark_sent=False)) == golden["bytes"]
    assert "sys_reset" not in [e["kind"] for e in loaded["events"]]
    print("✅ reset 前 cleanup 不复活；reset 后 active plan 正确")


def test_window_boundary_cleanup_after_revert():
    """revert 前的 cleanup 不得跨窗口复活；revert 后的 active plan 正确。"""
    store = FileSessionStore(_root())
    ctx, journal = _open_ctx(store)
    ids: dict[int, str] = {}
    for i in range(6):
        ids[i] = _pair(ctx, i, media=_media() if i == 0 else None)
    ctx.build_request(mark_sent=True)
    ctx.mark_delivered()
    ctx.add_user("pre-revert")
    old_plan = _cleanup(ctx, "cln-old")
    assert len(old_plan.targets) == 1, old_plan.targets
    ctx.apply_revert(ids[3])
    tail_id = _pair(ctx, 6, media=_media())
    ctx.build_request(mark_sent=True)
    ctx.mark_delivered()
    ctx.add_user("current")
    new_plan = _cleanup(ctx, "cln-new")
    assert new_plan.targets, new_plan.targets
    ctx.add_assistant(Turn(role="assistant",
                           parts=[Part(type="text", text="acurrent")]))
    _compact(ctx, tail_id)
    golden = _finish(store, ctx, journal)

    with _no_load_events():
        loaded = store.load_window("s1")
    assert loaded is not None and loaded["windowed"] is True
    cleanup_events = [e for e in loaded["events"]
                      if e["kind"] == KIND_CLEANUP]
    assert len(cleanup_events) == 1, cleanup_events
    assert new_plan.op_id in str(cleanup_events[0]["payload"])
    assert old_plan.op_id not in str(loaded["events"])

    resumed = ContextManager.from_window(
        "SYS", loaded["events"],
        ContextWindowCheckpoint.from_dict(loaded["context_window"]),
        usage_ledger=golden["ledger"], cleanup=_cleanup_settings(),
        archive=loaded["event_archive"])
    active = resumed.cleanup_status()["active"]
    assert [p["op_id"] for p in active] == [new_plan.op_id], active
    assert _canon(resumed.build_messages(mark_sent=False)) == golden["bytes"]
    assert "sys_revert" not in [e["kind"] for e in loaded["events"]]
    print("✅ revert 前 cleanup 不复活；revert 后 active plan 正确")


def test_window_boundary_cleanup_survives_later_revert():
    """cleanup 事件早于 revert 目标：活动 plan 必须保留（revert 目标可解析）。"""
    store = FileSessionStore(_root())
    ctx, journal = _open_ctx(store)
    media_id = ""
    for i in range(11):
        media_id = _pair(ctx, i, media=_media() if i == 10 else None)
    ctx.build_request(mark_sent=True)
    ctx.mark_delivered()
    ctx.add_user("u11")
    plan = _cleanup(ctx, "cln-active")
    assert len(plan.targets) == 1, plan.targets
    ctx.add_assistant(Turn(role="assistant",
                           parts=[Part(type="text", text="a11")]))
    ctx.build_request(mark_sent=True)
    ctx.mark_delivered()
    revert_target = ctx.add_user("u12").event_id
    ctx.apply_revert(str(revert_target))
    ctx.add_assistant(Turn(role="assistant",
                           parts=[Part(type="text", text="a12")]))
    _compact(ctx, media_id)
    golden = _finish(store, ctx, journal)
    assert "[media omitted:" in golden["bytes"]

    with _no_load_events():
        loaded = store.load_window("s1")
    assert loaded is not None and loaded["windowed"] is True
    cleanup_events = [e for e in loaded["events"]
                      if e["kind"] == KIND_CLEANUP]
    assert len(cleanup_events) == 1, cleanup_events
    assert plan.op_id in str(cleanup_events[0]["payload"])

    resumed = ContextManager.from_window(
        "SYS", loaded["events"],
        ContextWindowCheckpoint.from_dict(loaded["context_window"]),
        usage_ledger=golden["ledger"], cleanup=_cleanup_settings(),
        archive=loaded["event_archive"])
    active = resumed.cleanup_status()["active"]
    assert [p["op_id"] for p in active] == [plan.op_id], active
    assert _canon(resumed.build_messages(mark_sent=False)) == golden["bytes"]
    assert "[media omitted:" in str(
        resumed.build_messages(mark_sent=False))
    print("✅ cleanup 早于 revert 目标：活动 plan 保留（跨窗口 bytes 一致）")


def test_load_window_at_branch_from_prior_window():
    """Phase 4a：load_window_at 取 prior window + through..target（不读全量）。

    同时锁定：目标在首个压缩前 ⇒ 显式全量分支（branch_full），且分支
    `from_branch + apply_revert` 的模型字节与全量投影一致。
    """
    store = FileSessionStore(_root())
    ctx = ContextManager("SYS")
    journal = EventJournal(store.sessions_dir, "s1")
    ctx.attach_event_journal(journal)
    ctx.ensure_epoch("SYS", [])
    user_ids: dict[int, str] = {}
    for i in range(14):
        ctx.add_user(f"u{i}")
        user_ids[i] = str(ctx.turns[-1].event_id)
        ctx.add_assistant(Turn(role="assistant", parts=[Part(
            type="text", text=f"a{i}")]), usage=Usage(
                input_tokens=100 + i, output_tokens=1))
        if i in (4, 9):
            ctx.apply_compaction({
                "summary": f"SUM{i}", "source": "model", "index": i,
                "tail_start_id": user_ids[i],
                "pinned_ids": [], "prefix_ids": [],
            })
    ledger = ctx.export_usage()
    ctx.flush_event_journal()
    full = list(journal.iter_events())
    journal.close()
    store.save_index("s1", system_prompt="SYS",
                     system_spec=prompt_spec_dict("SYS"), cost_data={},
                     checkpoint={"usage_ledger": ledger}, message_count=0, count_is_estimate=False)

    # a6（u7 之前）在 comp4 之后、comp9 之前 ⇒ prior window = comp4。
    target_seq = next(int(e["seq"]) for e in full
                      if e["event_id"] == user_ids[7]) - 1
    target = next(e["event_id"] for e in full
                  if int(e["seq"]) == target_seq)
    with _no_load_events():
        loaded = store.load_window_at("s1", target_seq)
    assert loaded is not None and loaded["windowed"] is True
    summaries = [e["payload"].get("summary") for e in loaded["events"]
                 if e["kind"] == "sys_compaction"]
    assert summaries == ["SUM4"], summaries
    assert loaded["window_through"] == next(
        int(e["seq"]) for e in full
        if e["kind"] == "sys_compaction"
        and e["payload"].get("summary") == "SUM4")
    branch = ContextManager.from_branch(
        "SYS", loaded["events"], next_seq=loaded["next_seq"],
        usage_ledger=ledger)
    branch.apply_revert(target)
    expected = ContextManager.from_events("SYS", full)
    expected.apply_revert(target)
    assert _canon(branch.build_messages(mark_sent=False)) == _canon(
        expected.build_messages(mark_sent=False))

    # a0（u1 之前）在 comp4 之前 ⇒ 无 prior window：显式全量分支。
    target0 = user_ids[0]
    seq0 = next(int(e["seq"]) for e in full
                if e["event_id"] == target0)
    with _no_load_events():
        loaded0 = store.load_window_at("s1", seq0)
    assert loaded0 is not None
    assert loaded0["windowed"] is False and loaded0["branch_full"] is True
    assert not [e for e in loaded0["events"]
                if e["kind"] == "sys_compaction"]
    print("✅ load_window_at：prior window 分支 + 无 prior window 全量分支")


def test_load_window_at_rejects_bad_target_seq():
    """非法 target_seq（bool/负数）⇒ ContextWindowError（fail-visible）。"""
    from deeparche.core.event_window import ContextWindowError

    store = FileSessionStore(_root())
    golden = _build_session(store, pairs=2, compact_at=1)
    for bad in (True, -1):
        try:
            store.load_window_at("s1", bad)
        except ContextWindowError as exc:
            assert "seq" in str(exc), exc
        else:
            raise AssertionError(f"非法 target_seq={bad!r} 必须失败")
    assert golden["events"]
    print("✅ load_window_at：非法 target_seq fail-visible")


if __name__ == "__main__":
    setup_stdout()
    for _fn in (
        test_load_window_reads_window_and_tail_only,
        test_load_window_uses_single_scan_seq_map,
        test_from_window_bytes_and_archive_resolution,
        test_compaction_without_window_fails_visible,
        test_uncompressed_session_is_explicit_unbounded,
        test_session_runtime_open_windowed_tail_messages,
        test_session_store_has_no_full_load_or_recover,
        test_runtime_rejects_store_without_window_interfaces,
        test_revert_after_window_recovers_via_phase4_branch,
        test_branch_transcript_uses_visible_projection,
        test_reset_after_window_rebuilds_post_reset_view,
        test_windowed_resume_preserves_active_cleanup_bytes,
        test_windowed_resume_cleanup_restore_tail_not_applied,
        test_window_boundary_cleanup_after_reset,
        test_window_boundary_cleanup_after_revert,
        test_window_boundary_cleanup_survives_later_revert,
        test_load_window_at_branch_from_prior_window,
        test_load_window_at_rejects_bad_target_seq,
    ):
        _fn()
        print(f"✅ {_fn.__name__}")
    print("Phase 3b 窗口化 resume 全部通过 ✅")
