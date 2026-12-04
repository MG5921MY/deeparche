"""Phase 3a 模型 Context 窗口契约（OUT-000343 / PLAN-000278）。

锁定：
- `ContextWindowCheckpoint` 缺字段/非法边界 → fail-visible，不做兼容双读；
- 只有 durable compaction summary 后才建立窗口并裁剪模型缓存；
- 活动 turn / 未闭合 tool batch 永不 evict；
- 窗口 turn 的展示 overlay（sys_turn_meta/sys_turn_end）随窗口保留；
- compaction 的 prefix/pinned/tail 引用按 event_id 从事件日志重建，缺失可见失败；
- 未压缩状态 build_messages 字节不变；压缩/sessions resume 后模型窗口与保存前一致；
- `_turns_cache/_proj_cache/_usage/_sent_ids/_delivered_ids` 有界（结构断言）。

运行：python tests/test_context_window_contract.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

from deeparche.core.context import (  # noqa: E402
    KIND_CLEANUP, KIND_COMPACTION, KIND_CONTEXT_WINDOW, ContextManager,
    TimelineWriter, ToolBatchError)
from deeparche.core.event_window import (  # noqa: E402
    CONTEXT_WINDOW_CHECKPOINT_FIELDS, ContextWindowCheckpoint,
    ContextWindowError)
from deeparche.core.request_cleanup import CleanupSettings  # noqa: E402
from deeparche.core.types import Part, Turn, Usage  # noqa: E402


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


def _canon(messages: list[dict]) -> bytes:
    """模型消息规范化字节（比较 build_messages 的稳定输出）。"""
    return json.dumps(messages, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def _pair(ctx: ContextManager, index: int) -> tuple[str, str]:
    ctx.add_user(f"u{index}")
    user_id = ctx.turns[-1].event_id
    ctx.add_assistant(
        Turn(role="assistant",
             parts=[Part(type="text", text=f"a{index}")]),
        usage=Usage(input_tokens=100 + index, output_tokens=1))
    return user_id, ctx.turns[-1].event_id


def _checkpoint_from(ctx: ContextManager) -> ContextWindowCheckpoint:
    ev = next(e for e in reversed(ctx.events)
              if e.kind == KIND_COMPACTION)
    return ContextWindowCheckpoint.from_dict(ev.payload)


def _window_ids(ctx: ContextManager) -> set[str]:
    window = ctx.context_window
    assert window is not None
    return set(window.event_ids)


def _assert_bounded(ctx: ContextManager,
                    total_events: int | None = None) -> None:
    ids = _window_ids(ctx)
    assert set(ctx._usage) <= ids, (set(ctx._usage) - ids)
    assert ctx._sent_ids <= ids, (ctx._sent_ids - ids)
    assert ctx._delivered_ids <= ids, (ctx._delivered_ids - ids)
    assert len(ctx._turns_cache or []) == len(ctx.turns)
    assert len(ctx._proj_cache["out"]) == len(ctx.turns)
    # 当前窗口 turns + 窗口/压缩边界事件（不含被折叠历史）。
    assert len(ctx._proj_cache["index"]) <= len(ctx.turns) + 3, \
        ctx._proj_cache["index"]
    limit = len(ctx.events) if total_events is None else int(total_events)
    assert len(ctx._proj_cache["index"]) < limit


def test_checkpoint_schema_roundtrip_and_missing_fields():
    """纯数据契约：缺字段/非法边界/重复引用都必须可见失败。"""
    raw = {
        "window_id": "w1",
        "from_seq": 2,
        "through_seq": 9,
        "summary_event_id": "sum",
        "retained_tail_start_id": "tail",
        "pinned_event_ids": ["pin"],
        "prefix_event_ids": [],
        "window_event_ids": ["sum", "pin", "tail"],
        "reason": "compaction",
    }
    checkpoint = ContextWindowCheckpoint.from_dict(raw)
    assert checkpoint.window_id == "w1"
    assert checkpoint.to_dict() == raw
    for field in CONTEXT_WINDOW_CHECKPOINT_FIELDS:
        broken = dict(raw)
        broken.pop(field)
        try:
            ContextWindowCheckpoint.from_dict(broken)
        except ContextWindowError:
            pass
        else:
            raise AssertionError(f"缺字段 {field} 必须 fail-visible")
    try:
        ContextWindowCheckpoint.from_dict(
            {**raw, "from_seq": 10, "through_seq": 9})
    except ContextWindowError:
        pass
    else:
        raise AssertionError("from_seq > through_seq 必须 fail-visible")
    try:
        ContextWindowCheckpoint.from_dict(
            {**raw, "summary_event_id": "other"})
    except ContextWindowError:
        pass
    else:
        raise AssertionError("summary 不在 window_event_ids 必须 fail-visible")
    print("✅ 窗口 checkpoint schema（往返/缺字段/非法边界/缺失引用）")


def test_compaction_window_bounds_caches():
    """durable compaction → 当前窗口 + 有界缓存；不残留历史集合。"""
    ctx = ContextManager("SYS")
    for i in range(12):
        _pair(ctx, i)
    ctx.build_request(mark_sent=True)
    ctx.mark_delivered()
    pre = {
        "turns": len(ctx.turns),
        "usage": len(ctx._usage),
        "sent": len(ctx._sent_ids),
        "index": len(ctx._proj_cache["index"]),
    }
    assert pre["turns"] == 24 and pre["usage"] == 12 and pre["sent"] == 24

    tail_id = next(t.event_id for t in ctx.turns
                   if t.role == "user" and (t.text or "") == "u10")
    pinned_id = next(t.event_id for t in ctx.turns
                     if t.role == "user" and (t.text or "") == "u0")
    pre_turn_ids = {t.event_id for t in ctx.turns}
    ctx.apply_compaction({
        "summary": "SUM", "source": "model", "index": 1,
        "tail_start_id": tail_id, "pinned_ids": [pinned_id],
        "prefix_ids": [],
    })
    assert [e.kind for e in ctx.events[-1:]] == [KIND_COMPACTION]
    checkpoint = _checkpoint_from(ctx)
    assert checkpoint.summary_event_id == ctx.events[-1].event_id
    assert checkpoint.retained_tail_start_id == tail_id
    assert checkpoint.pinned_event_ids == (pinned_id,)
    assert ctx.events[-1].event_id in checkpoint.window_event_ids
    assert tail_id in checkpoint.window_event_ids

    texts = [t.text or "" for t in ctx.turns]
    assert texts == ["SUM", "u0", "u10", "a10", "u11", "a11"], texts
    assert ctx.context_window is not None
    assert ctx.context_window.summary_event_id == checkpoint.summary_event_id
    _assert_bounded(ctx)
    assert len(ctx._usage) == 2, ctx._usage  # a10/a11
    assert len(ctx._turns_cache or []) < pre["turns"]
    assert len(ctx._proj_cache["index"]) < pre["index"]
    assert len(ctx._usage) < pre["usage"]
    assert len(ctx._sent_ids) < pre["sent"]

    # 窗口后追加：只增长新回合，不回到历史规模。
    folded = pre_turn_ids - set(checkpoint.window_event_ids)
    for i in range(12, 14):
        _pair(ctx, i)
    ctx.build_request(mark_sent=True)
    _assert_bounded(ctx)
    assert len(ctx.turns) == 10
    assert len(ctx._usage) == 4
    assert not (folded & {t.event_id for t in ctx.turns})
    assert ctx.context_window.through_seq >= ctx.events[-1].seq
    print("✅ compaction 窗口 + 有界缓存（turns/index/usage/sent/delivered）")


def test_no_summary_no_eviction():
    """无 durable summary 不建立窗口、不 evict、模型字节不变。"""
    ctx = ContextManager("SYS")
    for i in range(6):
        _pair(ctx, i)
    before_events = len(ctx.events)
    before_turns = [t.text or "" for t in ctx.turns]
    before_bytes = _canon(ctx.build_messages(mark_sent=False))
    assert ctx.context_window is None
    assert len(ctx._usage) == 6
    try:
        ctx.apply_compaction({
            "summary": "", "source": "model", "index": 1,
            "tail_start_id": None, "pinned_ids": [], "prefix_ids": [],
        })
    except ContextWindowError:
        pass
    else:
        raise AssertionError("无 summary 的压缩必须 fail-visible")
    assert len(ctx.events) == before_events
    assert [t.text or "" for t in ctx.turns] == before_turns
    assert _canon(ctx.build_messages(mark_sent=False)) == before_bytes
    print("✅ 无 durable summary → 不 evict / 字节不变")


def test_active_turn_and_open_batch_never_evicted():
    """活动 turn 与未闭合 tool batch 不允许被窗口边界切开。"""
    ctx = ContextManager("SYS")
    _pair(ctx, 0)
    ctx.add_user("active")
    events_before = len(ctx.events)
    turns_before = [t.text or "" for t in ctx.turns]
    try:
        ctx.apply_compaction({
            "summary": "SUM", "source": "model", "index": 1,
            "tail_start_id": None, "pinned_ids": [], "prefix_ids": [],
        })
    except ContextWindowError:
        pass
    else:
        raise AssertionError("活动 turn 不可 evict")
    assert len(ctx.events) == events_before
    assert [t.text or "" for t in ctx.turns] == turns_before

    batch = ContextManager("SYS")
    batch.add_user("tool-turn")
    user_id = batch.turns[-1].event_id
    batch.add_assistant(Turn(role="assistant", parts=[Part(
        type="tool_call", tool_call_id="c1", tool_name="shell",
        tool_arguments={"cmd": "echo hi"})]))
    events_before = len(batch.events)
    try:
        batch.apply_compaction({
            "summary": "SUM", "source": "model", "index": 1,
            "tail_start_id": user_id, "pinned_ids": [], "prefix_ids": [],
        })
    except ContextWindowError:
        pass
    else:
        raise AssertionError("未闭合 tool batch 不可 evict")
    assert len(batch.events) == events_before

    batch.add_tool_result("c1", "shell", "ok")
    batch.apply_compaction({
        "summary": "SUM", "source": "model", "index": 1,
        "tail_start_id": user_id, "pinned_ids": [], "prefix_ids": [],
    })
    messages = batch.build_messages(mark_sent=False)
    assert [m["role"] for m in messages] == [
        "system", "user", "user", "assistant", "tool"], messages
    assert messages[1]["content"] == "SUM"
    assert messages[3]["tool_calls"][0]["id"] == "c1"
    assert messages[4]["tool_call_id"] == "c1"
    assert all(v.state == "closed" for v in batch._scan_batches())
    print("✅ 活动 turn / 未闭合 tool batch 不被 evict；闭合后窗口保留批次")


def test_missing_reference_and_old_schema_fail_visible():
    """compaction 引用缺失/旧 schema 无双读：全部 fail-visible。"""
    missing = ContextManager("SYS")
    _pair(missing, 0)
    try:
        missing.apply_compaction({
            "summary": "SUM", "source": "model", "index": 1,
            "tail_start_id": "evt-missing", "pinned_ids": [],
            "prefix_ids": [],
        })
    except ContextWindowError:
        pass
    else:
        raise AssertionError("缺失 tail 引用必须 fail-visible")

    old = ContextManager("SYS")
    _pair(old, 0)
    old.append_control(KIND_COMPACTION, {
        "summary": "old", "source": "model", "index": 1,
        "tail_start_id": None, "pinned_ids": [], "prefix_ids": [],
    }, critical=True)
    try:
        ContextManager.from_events(
            "SYS", [e.to_dict() for e in old.events])
    except ContextWindowError as exc:
        assert "schema" in str(exc), exc
    else:
        raise AssertionError("旧 schema 必须 fail-visible（不兼容双读）")

    valid = ContextManager("SYS")
    pinned_ids = [_pair(valid, i)[0] for i in range(3)]
    tail_id = valid.turns[-2].event_id
    valid.apply_compaction({
        "summary": "SUM", "source": "model", "index": 1,
        "tail_start_id": tail_id, "pinned_ids": [pinned_ids[0]],
        "prefix_ids": [],
    })
    events = [e.to_dict() for e in valid.events]
    broken = [e for e in events if e["event_id"] != pinned_ids[0]]
    try:
        ContextManager.from_events("SYS", broken)
    except ContextWindowError as exc:
        assert "窗口引用不存在" in str(exc), exc
    else:
        raise AssertionError("窗口引用缺失必须 fail-visible")

    stray = ContextManager("SYS")
    user_id, _ = _pair(stray, 0)
    stray.append_control(KIND_CONTEXT_WINDOW, {
        "window_id": "w-stray", "from_seq": 1, "through_seq": 2,
        "summary_event_id": user_id, "retained_tail_start_id": None,
        "pinned_event_ids": [], "prefix_event_ids": [],
        "window_event_ids": [user_id], "reason": "compaction",
    }, critical=True)
    try:
        ContextManager.from_events(
            "SYS", [e.to_dict() for e in stray.events])
    except ContextWindowError as exc:
        assert "上下文窗口" in str(exc) or "压缩事件" in str(exc), exc
    else:
        raise AssertionError("旧孤立窗口必须 fail-visible")
    print("✅ 引用缺失/旧 schema/孤立窗口全部 fail-visible（无双读）")


def test_journal_reference_reconstruction_and_resume_bytes():
    """窗口外 pinned 引用从事件日志重建；resume 后窗口/字节一致且有界。"""
    ctx = ContextManager("SYS")
    for i in range(8):
        _pair(ctx, i)
    ctx.build_request(mark_sent=True)
    ctx.mark_delivered()
    u7 = next(t.event_id for t in ctx.turns
              if t.role == "user" and (t.text or "") == "u7")
    u0 = next(t.event_id for t in ctx.turns
              if t.role == "user" and (t.text or "") == "u0")
    ctx.apply_compaction({
        "summary": "SUM1", "source": "model", "index": 1,
        "tail_start_id": u7, "pinned_ids": [], "prefix_ids": [],
    })
    # u0 已被第一窗口折叠，但仍是事件真源中的合法引用。
    ctx.apply_compaction({
        "summary": "SUM2", "source": "model", "index": 2,
        "tail_start_id": u7, "pinned_ids": [u0], "prefix_ids": [],
    })
    texts = [t.text or "" for t in ctx.turns]
    assert texts == ["SUM2", "u0", "u7", "a7"], texts
    assert u0 in _window_ids(ctx)

    before = _canon(ctx.build_messages(mark_sent=False))
    events = [e.to_dict() for e in ctx.events]
    ledger = ctx.export_usage()
    resumed = ContextManager.from_events(
        "SYS", events, usage_ledger=ledger)
    after = _canon(resumed.build_messages(mark_sent=False))
    assert before == after, "resume 后模型请求字节漂移"
    assert resumed.context_window == ctx.context_window
    _assert_bounded(resumed)
    assert set(resumed._usage) <= _window_ids(resumed)
    assert len(resumed._usage) == 1  # a7
    print("✅ 窗口外引用按 event_id 重建 + resume 字节/窗口一致 + 有界")


class _ListArchive:
    """EventArchive 的最小只读实现（窗口引用按 event_id 查找）。"""

    def __init__(self, events: list[dict]) -> None:
        self._by_id = {str(e["event_id"]): e for e in events}

    def get_event(self, event_id: str) -> dict:
        from deeparche.core.event_window import EventNotFoundError
        try:
            return dict(self._by_id[event_id])
        except KeyError as exc:
            raise EventNotFoundError(f"event_id 不存在: {event_id}") from exc

    def page_before(self, seq: int, limit: int = 100):
        raise NotImplementedError

    def page_after(self, seq: int, limit: int = 100):
        raise NotImplementedError


def test_from_window_rebuilds_from_checkpoint_and_archive():
    """Phase 3b：from_window 只吃窗口+tail；缺失引用走 EventArchive。"""
    ctx = ContextManager("SYS")
    for i in range(8):
        _pair(ctx, i)
    u6 = next(t.event_id for t in ctx.turns
              if t.role == "user" and (t.text or "") == "u6")
    u0 = next(t.event_id for t in ctx.turns
              if t.role == "user" and (t.text or "") == "u0")
    ctx.apply_compaction({
        "summary": "SUM", "source": "model", "index": 1,
        "tail_start_id": u6, "pinned_ids": [u0], "prefix_ids": [],
    })
    before = _canon(ctx.build_messages(mark_sent=False))
    checkpoint = _checkpoint_from(ctx)
    events = [e.to_dict() for e in ctx.events]
    window_ids = set(checkpoint.window_event_ids)
    through = int(checkpoint.through_seq)
    # 只给 epoch + through 之后的 tail；窗口引用全部由归档补齐。
    partial = [e for e in events
               if int(e["seq"]) > through or e["kind"] == "epoch"]
    partial = [e for e in partial if e["event_id"] not in window_ids]
    archive = _ListArchive(events)
    resumed = ContextManager.from_window(
        "SYS", partial, checkpoint, usage_ledger=ctx.export_usage(),
        archive=archive)
    assert _canon(resumed.build_messages(mark_sent=False)) == before
    assert resumed.context_window is not None
    assert resumed.context_window.to_dict() == ctx.context_window.to_dict()
    assert len(resumed.events) < len(events)
    assert set(resumed._usage) <= set(resumed.context_window.event_ids)
    _assert_bounded(resumed, total_events=len(events))

    try:
        ContextManager.from_window("SYS", partial, checkpoint)
    except ContextWindowError as exc:
        assert "缺失" in str(exc), exc
    else:
        raise AssertionError("窗口引用缺失且无归档必须 fail-visible")
    print("✅ from_window：窗口+tail 重建 + EventArchive 引用补齐")


def test_from_window_cleanup_state_derived_from_events():
    """from_window 的 cleanup 只由传入事件派生；active/restore 字节一致。"""
    ctx = ContextManager("SYS", cleanup=_cleanup_settings())
    ids: dict[int, str] = {}
    for i in range(6):
        ctx.add_user(f"u{i}", [_media()] if i == 5 else None)
        ids[i] = ctx.turns[-1].event_id
        ctx.add_assistant(
            Turn(role="assistant", parts=[Part(type="text", text=f"a{i}")]),
            usage=Usage(input_tokens=100 + i, output_tokens=1))
    ctx.build_request(mark_sent=True)
    ctx.mark_delivered()
    ctx.add_user("current")
    plan = ctx.cleanup_apply(categories=("media",), scope="before_current")
    assert len(plan.targets) == 1, plan.targets
    ctx.add_assistant(Turn(role="assistant",
                           parts=[Part(type="text", text="acurrent")]))
    ctx.apply_compaction({
        "summary": "SUM", "source": "model", "index": 1,
        "tail_start_id": ids[5], "pinned_ids": [], "prefix_ids": [],
    })
    before = _canon(ctx.build_messages(mark_sent=False))
    assert b"[media omitted:" in before
    checkpoint = _checkpoint_from(ctx)
    events = [e.to_dict() for e in ctx.events]
    through = int(checkpoint.through_seq)
    window_ids = set(checkpoint.window_event_ids)
    subset = [e for e in events
              if int(e["seq"]) > through or e["event_id"] in window_ids]
    archive = _ListArchive(events)
    active = [e for e in events if e["kind"] == KIND_CLEANUP]
    assert len(active) == 1, active

    without = ContextManager.from_window(
        "SYS", subset, checkpoint, usage_ledger=ctx.export_usage(),
        cleanup=_cleanup_settings(), archive=archive)
    without_bytes = _canon(without.build_messages(mark_sent=False))
    assert without_bytes != before
    assert b"[media omitted:" not in without_bytes

    with_cleanup = ContextManager.from_window(
        "SYS", subset + active, checkpoint,
        usage_ledger=ctx.export_usage(), cleanup=_cleanup_settings(),
        archive=archive)
    assert _canon(with_cleanup.build_messages(mark_sent=False)) == before
    assert len(with_cleanup.cleanup_status()["active"]) == 1

    ctx.cleanup_restore(plan.op_id)
    after_restore = _canon(ctx.build_messages(mark_sent=False))
    assert b"[media omitted:" not in after_restore
    events2 = [e.to_dict() for e in ctx.events]
    subset2 = [e for e in events2
               if int(e["seq"]) > through or e["event_id"] in window_ids]
    restored = ContextManager.from_window(
        "SYS", subset2, checkpoint, usage_ledger=ctx.export_usage(),
        cleanup=_cleanup_settings(), archive=_ListArchive(events2))
    assert restored.cleanup_status()["active"] == []
    assert _canon(restored.build_messages(mark_sent=False)) == after_restore
    print("✅ from_window：cleanup 事件派生（active 字节一致 / restore 失效）")


def test_uncompressed_model_bytes_stable():
    """未压缩/未 evict：控制事件/投影刷新不改变模型字节。"""
    ctx = ContextManager("SYS")
    for i in range(3):
        _pair(ctx, i)
    first = ctx.build_messages(mark_sent=False)
    baseline = _canon(first)
    ctx.append_control("sys_turn_meta", {"target_event_id": "x"}, critical=True)
    ctx.append_control("sys_request", {"call_id": "r1"}, critical=True)
    assert ctx.context_window is None
    assert _canon(ctx.build_messages(mark_sent=False)) == baseline
    rebuilt = ContextManager.from_events(
        "SYS", [e.to_dict() for e in ctx.events])
    assert _canon(rebuilt.build_messages(mark_sent=False)) == baseline
    assert rebuilt.context_window is None
    print("✅ 未压缩状态 build_messages 字节不变（控制事件/重建）")


def test_window_revert_boundaries():
    """revert 到窗口内保留摘要；revert 到窗口前回到全量分支。"""
    ctx = ContextManager("SYS")
    for i in range(6):
        _pair(ctx, i)
    u5 = next(t.event_id for t in ctx.turns
              if t.role == "user" and (t.text or "") == "u5")
    u1 = next(t.event_id for t in ctx.turns
              if t.role == "user" and (t.text or "") == "u1")
    ctx.apply_compaction({
        "summary": "SUM", "source": "model", "index": 1,
        "tail_start_id": u5, "pinned_ids": [], "prefix_ids": [],
    })
    # 窗口后的新回合：revert 目标在压缩事件之后 ⇒ 摘要仍在当前窗口。
    u6, _ = _pair(ctx, 6)
    ctx.apply_revert(u6)
    texts = [t.text or "" for t in ctx.turns]
    assert "SUM" in texts and "u6" in texts, texts
    assert ctx.context_window is not None

    ctx.apply_revert(u1)
    texts = [t.text or "" for t in ctx.turns]
    assert "u0" in texts and "u1" in texts, texts
    assert "SUM" not in texts, texts
    assert ctx.context_window is None

    ctx.apply_revert(None)
    assert ctx.turns == []
    assert ctx.context_window is None
    print("✅ revert 跨窗口边界（窗口内保留摘要；窗口前回到全量分支）")


def test_no_journal_keeps_full_history():
    """无 journal（非 durable）⇒ compaction 不 evict：内存日志是唯一真源。"""
    ctx = ContextManager("SYS")
    for i in range(6):
        _pair(ctx, i)
    u5 = next(t.event_id for t in ctx.turns
              if t.role == "user" and (t.text or "") == "u5")
    ctx.apply_compaction({
        "summary": "SUM", "source": "model", "index": 1,
        "tail_start_id": u5, "pinned_ids": [], "prefix_ids": [],
    })
    kinds = [e.kind for e in ctx.events]
    assert kinds.count("turn") == 12, kinds
    assert kinds[-1:] == [KIND_COMPACTION]
    assert any((e.payload.get("turn") or {}).get("role") == "user"
               and (e.payload.get("turn") or {}).get("parts")
               for e in ctx.events)
    print("✅ 无 journal → 不 evict（非 durable 窗口不丢历史）")


def test_journal_window_evicts_hot_events_not_journal():
    """durable window 后：热事件=窗口；journal 全量；恢复引用可读。"""
    import tempfile
    from pathlib import Path

    from deeparche.orch.event_journal import EventJournal
    from deeparche.product.orch.transcript_view import refresh_messages_log

    sessions = Path(tempfile.mkdtemp(prefix="ctxwin_evict_")) / "sessions"
    journal = EventJournal(sessions, "s1")
    ctx = ContextManager("SYS")
    ctx.attach_event_journal(journal)
    ctx.ensure_epoch("SYS", [])
    user_ids: dict[int, str] = {}
    for i in range(8):
        user_ids[i], _ = _pair(ctx, i)
    ctx.build_request(mark_sent=True)
    ctx.mark_delivered()
    ctx.flush_event_journal()
    before_ids = {e["event_id"] for e in journal.iter_events()}

    ctx.apply_compaction({
        "summary": "SUM", "source": "model", "index": 1,
        "tail_start_id": user_ids[6], "pinned_ids": [user_ids[0]],
        "prefix_ids": [],
    })
    checkpoint = _checkpoint_from(ctx)
    assert ctx.context_window is not None
    journal_events = list(journal.iter_events())
    journal_ids = {e["event_id"] for e in journal_events}
    assert before_ids < journal_ids
    assert len(journal_ids) == len(before_ids) + 1, (
        "journal 必须保留全量历史（只追加单条 compaction/window）")
    boundary_id = next(e["event_id"] for e in journal_events
                       if e["kind"] == KIND_COMPACTION
                       and e["payload"].get("window_id")
                       == checkpoint.window_id)
    epoch_id = next(e["event_id"] for e in reversed(journal_events)
                    if e["kind"] == "epoch")
    live_ids = {e.event_id for e in ctx.events}
    assert live_ids == (set(checkpoint.window_event_ids)
                        | {boundary_id, epoch_id}), live_ids
    assert len(live_ids) < len(journal_ids)
    assert user_ids[1] not in live_ids, "折叠事件必须离开热集合"
    assert journal.get_event(user_ids[1])["event_id"] == user_ids[1], \
        "折叠事件仍必须可按 event_id 从 journal 读取"

    # 模型字节不因 evict 漂移（与全量事件重建逐字节一致）。
    live_bytes = _canon(ctx.build_messages(mark_sent=False))
    rebuilt = ContextManager.from_events("SYS", journal_events)
    assert _canon(rebuilt.build_messages(mark_sent=False)) == live_bytes
    # messages_log = 当前展示尾页（不含折叠历史；保留摘要/尾页）。
    from deeparche.orch.transcript import DisplayProjector
    from deeparche.product.orch.transcript_view import to_messages

    log: list[dict] = []
    refresh_messages_log(ctx, log)
    contents = [str(m.get("content") or "") for m in log]
    assert "SUM" in contents and "u6" in contents, contents
    assert "u1" not in contents, contents
    full_log = to_messages([r for r in DisplayProjector.project(journal_events)
                            if r.visible])
    full_contents = [str(m.get("content") or "") for m in full_log]
    assert "u1" in full_contents, full_contents[:8]
    assert len(log) < len(full_log), (len(log), len(full_log))

    # 第二次压缩引用已被 evict 的 pinned（u1）：必须从 journal 解析回窗口。
    user_ids[8], _ = _pair(ctx, 8)
    ctx.build_request(mark_sent=True)
    ctx.mark_delivered()
    ctx.apply_compaction({
        "summary": "SUM2", "source": "model", "index": 2,
        "tail_start_id": user_ids[8], "pinned_ids": [user_ids[1]],
        "prefix_ids": [],
    })
    checkpoint2 = _checkpoint_from(ctx)
    assert user_ids[1] in checkpoint2.window_event_ids
    live2 = {e.event_id for e in ctx.events}
    assert user_ids[1] in live2 and user_ids[2] not in live2, live2
    full2 = list(journal.iter_events())
    assert _canon(ctx.build_messages(mark_sent=False)) == _canon(
        ContextManager.from_events("SYS", full2).build_messages(
            mark_sent=False))
    assert len(full2) > len(journal_events)
    ctx.detach_event_journal()
    journal.close()
    print("✅ durable 窗口 evict：events=窗口 / journal 全量 / 引用可恢复")


def test_window_preserves_turn_display_overlays():
    """durable 窗口 evict：保留窗口 turn 的 meta/end；旧 overlay 不复活。

    窗口展示（DisplayProjector）与全量 journal 对仍保留的记录必须逐条
    一致；被折叠 turn 的 `sys_turn_meta` / `sys_turn_end` 不得留在热集合。
    """
    import tempfile

    from deeparche.orch.event_journal import EventJournal
    from deeparche.orch.transcript import DisplayProjector

    sessions = Path(tempfile.mkdtemp(prefix="ctxwin_overlay_")) / "sessions"
    journal = EventJournal(sessions, "s1")
    ctx = ContextManager("SYS")
    ctx.attach_event_journal(journal)
    ctx.ensure_epoch("SYS", [])
    turn_ids: dict[int, tuple[str, str]] = {}
    for i in range(8):
        ctx.add_user(f"u{i}")
        user_id = ctx.turns[-1].event_id
        ctx.begin_turn(f"turn-{i}")
        ctx.add_assistant(
            Turn(role="assistant",
                 parts=[Part(type="text", text=f"a{i}")]),
            usage=Usage(input_tokens=100 + i, output_tokens=1))
        assistant_id = ctx.turns[-1].event_id
        # U4/C6：真实展示 overlay 走 sys_turn_meta（user ts + assistant
        # duration），随后由回合终止写 sys_turn_end。
        ctx.append_control("sys_turn_meta", {
            "target_event_id": user_id, "ui_ts": f"ts-{i}",
        }, critical=True)
        ctx.append_control("sys_turn_meta", {
            "target_event_id": assistant_id,
            "stopped": False, "duration_ms": 100 + i,
        }, critical=True)
        ctx.close_turn("completed", status="completed",
                       turn_id=f"turn-{i}")
        turn_ids[i] = (user_id, assistant_id)
    ctx.build_request(mark_sent=True)
    ctx.mark_delivered()
    ctx.flush_event_journal()
    ctx.apply_compaction({
        "summary": "SUM", "source": "model", "index": 1,
        "tail_start_id": turn_ids[6][0],
        "pinned_ids": [turn_ids[0][0]], "prefix_ids": [],
    })
    live_events = [e.to_dict() for e in ctx.events]
    full_events = list(journal.iter_events())
    live_ids = {e["event_id"] for e in live_events}
    retained_turn_ids = {
        turn_ids[i][0] for i in (0, 6, 7)
    } | {turn_ids[i][1] for i in (6, 7)}
    assert retained_turn_ids <= live_ids, sorted(retained_turn_ids - live_ids)

    live_metas = [e for e in live_events if e["kind"] == "sys_turn_meta"]
    live_ends = [e for e in live_events if e["kind"] == "sys_turn_end"]
    assert {e["payload"]["target_event_id"] for e in live_metas} == {
        turn_ids[0][0], turn_ids[6][0], turn_ids[6][1],
        turn_ids[7][0], turn_ids[7][1],
    }, live_metas

    # sys_turn_end 既有 payload 只带逻辑 turn_id：按时间线派生闭合的
    # user turn（与 _evict_to_window / _scan_window_events 同规则）。
    end_owner: dict[str, str] = {}
    current_user_id = ""
    for ev in full_events:
        kind = str(ev.get("kind") or "")
        if kind in ("turn", "sys_recovery"):
            turn = (ev.get("payload") or {}).get("turn") or {}
            if str(turn.get("role") or "") == "user":
                current_user_id = ev["event_id"]
        elif kind in ("sys_reset", "sys_branch"):
            current_user_id = ""
        elif kind == "sys_turn_end" and current_user_id:
            end_owner[ev["event_id"]] = current_user_id
    expected_end_ids = {eid for eid, uid in end_owner.items()
                        if uid in retained_turn_ids}
    assert {e["event_id"] for e in live_ends} == expected_end_ids, (
        live_ends, expected_end_ids)

    # 折叠 turn 的 overlay 不复活（不是“保留全量 overlay”）。
    stale_targets = {
        turn_ids[i][j] for i in (1, 2, 3, 4, 5) for j in (0, 1)
    }
    stale_overlays = {
        e["event_id"] for e in full_events
        if e["kind"] == "sys_turn_meta"
        and str((e.get("payload") or {}).get("target_event_id") or "")
        in stale_targets
    } | {eid for eid, uid in end_owner.items()
         if uid not in retained_turn_ids}
    assert stale_overlays, "测试需要覆盖被折叠 turn 的 overlay"
    assert not (live_ids & stale_overlays), sorted(live_ids & stale_overlays)

    # 窗口展示与全量 journal 对窗口内记录逐条一致（meta 字段不丢）。
    live_records = DisplayProjector.project(live_events)
    full_records = {r.event_id: r
                    for r in DisplayProjector.project(full_events)}
    assert any(r.payload.get("meta", {}).get("duration_ms") == 106
               for r in live_records), live_records
    for rec in live_records:
        assert rec.to_dict() == full_records[rec.event_id].to_dict(), (
            rec.event_id, rec.to_dict(), full_records[rec.event_id].to_dict())
    live_view_ids = {r.event_id for r in live_records}
    assert not (live_view_ids & stale_overlays), live_view_ids & stale_overlays

    # durable 重载：窗口化加载也必须带回窗口 overlay（不能只在热内存可见）。
    from deeparche.orch.session import FileSessionStore

    ctx.detach_event_journal()
    journal.close()
    loaded = FileSessionStore(sessions).load_window("s1")
    assert loaded is not None and loaded.get("windowed"), loaded
    loaded_events = loaded["events"]
    assert live_ids == {e["event_id"] for e in loaded_events}, (
        live_ids ^ {e["event_id"] for e in loaded_events})
    loaded_records = {r.event_id: r
                      for r in DisplayProjector.project(loaded_events)}
    for eid in live_view_ids:
        assert loaded_records[eid].to_dict() == full_records[eid].to_dict(), (
            eid, loaded_records[eid].to_dict(), full_records[eid].to_dict())
    print("✅ 窗口 overlay：turn_meta/turn_end 保留；旧 turn overlay 不复活；"
          "live/full 展示逐条一致；durable load_window 一致")


def test_second_compaction_refills_pinned_turn_overlays():
    """重复压缩：已折叠 pinned turn 的 meta/end 从 journal 有界回填。

    - 第一次压缩折叠 u1..u5（其 overlay 离开热集合）；
    - 第二次压缩把 u1 pin 回窗口：必须带回它的 `sys_turn_meta` /
      `sys_turn_end`；
    - 回填只读 pinned turn 的时序区间（`page_after`），不遍历全量事件；
    - 无关旧 overlay（u0/u2..u5）不复活；
    - live / full DisplayProjector 对窗口记录逐条一致。
    """
    import tempfile

    from deeparche.core.event_window import DEFAULT_PAGE_LIMIT
    from deeparche.orch.event_journal import EventJournal
    from deeparche.orch.transcript import DisplayProjector

    sessions = Path(tempfile.mkdtemp(prefix="ctxwin_pin_refill_")) / "sessions"
    journal = EventJournal(sessions, "s1")
    ctx = ContextManager("SYS")
    ctx.attach_event_journal(journal)
    ctx.ensure_epoch("SYS", [])
    turn_ids: dict[int, tuple[str, str]] = {}
    user_metas: dict[int, str] = {}
    assistant_metas: dict[int, str] = {}
    end_ids: dict[int, str] = {}
    for i in range(10):
        ctx.add_user(f"u{i}")
        user_id = ctx.turns[-1].event_id
        ctx.begin_turn(f"turn-{i}")
        ctx.add_assistant(
            Turn(role="assistant",
                 parts=[Part(type="text", text=f"a{i}")]),
            usage=Usage(input_tokens=100 + i, output_tokens=1))
        assistant_id = ctx.turns[-1].event_id
        user_metas[i] = ctx.append_control("sys_turn_meta", {
            "target_event_id": user_id, "ui_ts": f"ts-{i}",
        }, critical=True).event_id
        assistant_metas[i] = ctx.append_control("sys_turn_meta", {
            "target_event_id": assistant_id,
            "stopped": False, "duration_ms": 100 + i,
        }, critical=True).event_id
        ctx.close_turn("completed", status="completed",
                       turn_id=f"turn-{i}")
        assert ctx.events[-1].kind == "sys_turn_end"
        end_ids[i] = ctx.events[-1].event_id
        turn_ids[i] = (user_id, assistant_id)
    ctx.build_request(mark_sent=True)
    ctx.mark_delivered()
    ctx.flush_event_journal()

    # 第一次压缩：pin u0，tail u6 ⇒ u1..u5（含 overlay）被折叠。
    ctx.apply_compaction({
        "summary": "SUM1", "source": "model", "index": 1,
        "tail_start_id": turn_ids[6][0],
        "pinned_ids": [turn_ids[0][0]], "prefix_ids": [],
    })
    live1 = {e.event_id for e in ctx.events}
    assert user_metas[0] in live1 and end_ids[0] in live1
    assert user_metas[1] not in live1 and end_ids[1] not in live1

    # 第二次压缩：把已折叠的 u1 pin 回窗口；overlay 必须从 journal 回填。
    calls: list[tuple[int, int]] = []
    original_page_after = journal.page_after

    def _counting_page_after(seq: int, limit: int = DEFAULT_PAGE_LIMIT):
        page = original_page_after(seq, limit=limit)
        calls.append((int(seq), len(page.events)))
        return page

    original_iter_events = journal.iter_events

    def _forbidden_iter_events():
        raise AssertionError("overlay 回填不得遍历全量事件")

    journal.page_after = _counting_page_after
    journal.iter_events = _forbidden_iter_events
    try:
        ctx.apply_compaction({
            "summary": "SUM2", "source": "model", "index": 2,
            "tail_start_id": turn_ids[8][0],
            "pinned_ids": [turn_ids[1][0]], "prefix_ids": [],
        })
    finally:
        journal.page_after = original_page_after
        journal.iter_events = original_iter_events

    # 有界读取证据：只从 pinned turn 起点向后读页，且总量不超过页上限。
    pinned_seq = int(journal.get_event(turn_ids[1][0])["seq"])
    assert calls, "pinned 旧 turn 必须通过 page_after 有界回填"
    assert all(seq >= pinned_seq for seq, _ in calls), calls
    assert len(calls) <= 2, calls
    assert sum(n for _, n in calls) <= DEFAULT_PAGE_LIMIT * len(calls)

    live_events = [e.to_dict() for e in ctx.events]
    live_ids = {e["event_id"] for e in live_events}
    # pinned 旧 turn 的 user meta / turn_end 已回填。
    assert user_metas[1] in live_ids, "pinned 旧 turn 的 sys_turn_meta 必须回填"
    assert end_ids[1] in live_ids, "pinned 旧 turn 的 sys_turn_end 必须回填"
    # assistant 不在窗口内：其 meta 不随 pinned user turn 复活。
    assert assistant_metas[1] not in live_ids
    # 无关旧 overlay 不复活：u0（上一窗口 pinned）与 u2..u5（已折叠）。
    stale_overlays = {
        user_metas[i] for i in (0, 2, 3, 4, 5)
    } | {assistant_metas[i] for i in (0, 2, 3, 4, 5)} | {
        end_ids[i] for i in (0, 2, 3, 4, 5)
    }
    assert not (live_ids & stale_overlays), sorted(live_ids & stale_overlays)

    # live / full DisplayProjector 对窗口记录逐条一致（meta 字段不丢）。
    full_events = list(journal.iter_events())
    live_records = DisplayProjector.project(live_events)
    full_records = {r.event_id: r
                    for r in DisplayProjector.project(full_events)}
    pinned_record = next(r for r in live_records
                         if r.event_id == turn_ids[1][0])
    assert pinned_record.payload.get("meta", {}).get("ui_ts") == "ts-1"
    for rec in live_records:
        assert rec.to_dict() == full_records[rec.event_id].to_dict(), (
            rec.event_id, rec.to_dict(), full_records[rec.event_id].to_dict())

    # durable load_window 同样带回 pinned overlay（热内存与重载一致）。
    from deeparche.orch.session import FileSessionStore

    ctx.detach_event_journal()
    journal.close()
    loaded = FileSessionStore(sessions).load_window("s1")
    assert loaded is not None and loaded.get("windowed"), loaded
    loaded_ids = {e["event_id"] for e in loaded["events"]}
    assert user_metas[1] in loaded_ids and end_ids[1] in loaded_ids
    print("✅ 重复压缩：pinned 旧 turn overlay 有界回填；旧 overlay 不复活；"
          "live/full 一致")


def test_compaction_append_is_atomic():
    """B5：一次 critical append 失败 ⇒ 无 compaction/window，fails closed。"""
    ctx = ContextManager("SYS")
    _pair(ctx, 0)
    _pair(ctx, 1)
    before = _canon(ctx.build_messages(mark_sent=False))
    before_events = len(ctx.events)
    u1 = next(t.event_id for t in ctx.turns
              if t.role == "user" and (t.text or "") == "u1")

    class _FailJournal:
        def sync_existing(self, events):
            return None

        def append(self, event, *, critical=None):
            raise OSError("disk full")

    ctx.attach_event_journal(_FailJournal())
    try:
        ctx.apply_compaction({
            "summary": "SUM", "source": "model", "index": 1,
            "tail_start_id": u1, "pinned_ids": [], "prefix_ids": [],
        })
    except OSError as exc:
        assert "disk full" in str(exc)
    else:
        raise AssertionError("append 失败必须向上抛")
    assert len(ctx.events) == before_events
    assert ctx.context_window is None
    assert ctx._window_checkpoint is None
    try:
        ctx.build_messages(mark_sent=False)
    except ToolBatchError:
        pass
    else:
        raise AssertionError("append 失败后的 degraded 必须 fail-visible")
    print("✅ B5：compaction 单事件 append 失败无半窗口（degraded fail-visible）")


def test_old_compaction_window_pair_fails_visible():
    """B5：旧 sys_compaction + sys_context_window 对必须 fail-visible。"""
    ctx = ContextManager("SYS")
    _pair(ctx, 0)
    ctx.append_control(KIND_COMPACTION, {
        "summary": "old", "source": "model", "index": 1,
        "tail_start_id": None, "pinned_ids": [], "prefix_ids": [],
    }, critical=True)
    ctx.append_control(KIND_CONTEXT_WINDOW, {
        "window_id": "old", "from_seq": 1, "through_seq": 2,
        "summary_event_id": ctx.events[-1].event_id,
        "retained_tail_start_id": None, "pinned_event_ids": [],
        "prefix_event_ids": [], "window_event_ids": [], "reason": "compaction",
    }, critical=True)
    try:
        ContextManager.from_events("SYS", [e.to_dict() for e in ctx.events])
    except ContextWindowError as exc:
        assert "旧双事件" in str(exc), exc
    else:
        raise AssertionError("旧双事件必须 fail-visible")
    print("✅ B5：旧双事件 compaction/window fail-visible")


def test_timeline_writer_coordinates_are_atomic():
    """B5-R：builder 内 seq/event_id 与 append 同锁，无 seq 错位。"""
    import threading
    import time

    writer = TimelineWriter()
    started = threading.Event()
    release = threading.Event()
    observed = {}
    done = []

    def _build(seq, event_id):
        observed["seq"], observed["event_id"] = seq, event_id
        started.set()
        release.wait(timeout=5)
        return {"self_seq": seq, "self_event_id": event_id}

    t1 = threading.Thread(
        target=lambda: writer.append_with_coordinates(
            "sys_branch", _build, critical=True))
    t1.start()
    assert started.wait(timeout=2), "builder 未进入"
    t2 = threading.Thread(
        target=lambda: (writer.append("text", {}), done.append(True)))
    t2.start()
    time.sleep(0.05)
    assert done == [], "writer 锁未阻止第二个 append 插入"
    release.set()
    t1.join(timeout=5)
    t2.join(timeout=5)
    assert not t1.is_alive() and not t2.is_alive()
    events = list(writer.events)
    assert [int(e.seq) for e in events] == [1, 2], events
    first = events[0]
    assert first.event_id == observed["event_id"]
    assert first.payload["self_seq"] == int(first.seq)
    assert first.payload["self_event_id"] == first.event_id
    print("✅ B5-R：TimelineWriter coordinates 同锁保留（并发 append 不穿插）")


if __name__ == "__main__":
    setup_stdout()
    for _fn in (
        test_checkpoint_schema_roundtrip_and_missing_fields,
        test_compaction_window_bounds_caches,
        test_compaction_append_is_atomic,
        test_timeline_writer_coordinates_are_atomic,
        test_old_compaction_window_pair_fails_visible,
        test_no_summary_no_eviction,
        test_active_turn_and_open_batch_never_evicted,
        test_missing_reference_and_old_schema_fail_visible,
        test_journal_reference_reconstruction_and_resume_bytes,
        test_from_window_rebuilds_from_checkpoint_and_archive,
        test_from_window_cleanup_state_derived_from_events,
        test_uncompressed_model_bytes_stable,
        test_window_revert_boundaries,
        test_no_journal_keeps_full_history,
        test_journal_window_evicts_hot_events_not_journal,
        test_window_preserves_turn_display_overlays,
        test_second_compaction_refills_pinned_turn_overlays,
    ):
        _fn()
        print(f"✅ {_fn.__name__}")
    print("Phase 3a 模型窗口契约全部通过 ✅")
