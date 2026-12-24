#!/usr/bin/env python3
"""自动压缩展示/公共读取/恢复（PLAN-000454 T6 / OUT-000742）。

锁定语义（CONTRACT.md「自动压缩 actual attempt 生命周期」；DEC-000142 D1/D4）：

- `orch/transcript.py::project_compaction_operations` 是 sys_internal
  compaction start/end 的**只读重放投影**：按 operation_id 配对；重复
  start/end 只保留首个（其余进入 duplicate_event_ids）；孤立 start =>
  interrupted；缺字段/非法状态 => unknown（不推断成功、不补 0）；
- `product/api/display.py` 暴露 timing/operation 只读视图（Snapshot.state /
  event.history / turn_timing_view / record_turn_timing）；
- CLI resume/replay（`_replay_history` → `to_messages(operations=...)`）与
  非 CLI（Snapshot/event.history/`messages_from_page`）消费同一投影；
- 恢复读取不改 durable 事件（start 仍是 phase=start/status=running），
  只替换展示文案；timing/生命周期不进模型字节。

运行：python tests/test_compaction_recovery_display.py
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

from deeparche.core.context import ContextManager  # noqa: E402
from deeparche.core.types import Part, Turn  # noqa: E402
from deeparche.orch.event_journal import EventJournal  # noqa: E402
from deeparche.orch.transcript import (  # noqa: E402
    COMPACTION_OP_INTERRUPTED,
    COMPACTION_OP_UNKNOWN,
    DisplayProjector,
    project_compaction_operations,
)
from deeparche.product.api import SessionRef  # noqa: E402
from deeparche.product.api.display import (  # noqa: E402
    compaction_operation_view,
    compaction_operations_from_events,
    interaction_window_page_from_window,
    record_turn_timing,
    snapshot_from_window,
    turn_timing_view,
)
from deeparche.product.orch.transcript_view import (  # noqa: E402
    TranscriptWindow,
    compaction_operation_text,
    messages_from_page,
    to_messages,
)


def _event(event_id: str, seq: int, payload: dict) -> dict:
    return {"event_id": event_id, "seq": int(seq), "kind": "sys_internal",
            "payload": payload, "ts": "2026-12-16T00:00:00Z"}


def _start(operation_id: str = "cmp-1", *, index: int = 1,
           text: str = "自动压缩开始（#1）", **extra) -> dict:
    payload = {
        "kind": "compaction", "operation_id": operation_id,
        "phase": "start", "source": "auto", "status": "running",
        "started_at": "2026-12-16T00:00:00Z", "index": index,
        "max_tokens": 1000, "text": text,
    }
    payload.update(extra)
    return payload


def _end(operation_id: str = "cmp-1", *, status: str = "succeeded",
         text: str = "自动压缩完成（#1，保留 3 条尾部）", **extra) -> dict:
    payload = {
        "kind": "compaction", "operation_id": operation_id,
        "phase": "end", "source": "auto", "status": status,
        "started_at": "2026-12-16T00:00:00Z",
        "finished_at": "2026-12-16T00:00:01Z", "duration_ms": 40,
        "index": 1, "context_changed": True, "text": text,
    }
    payload.update(extra)
    return payload


def _compaction_messages(msgs: list[dict]) -> list[dict]:
    return [m for m in msgs
            if m.get("role") == "internal" and m.get("kind") == "compaction"]


def _root() -> Path:
    return Path(tempfile.mkdtemp(prefix="cmp_recovery_")) / "sessions"


def _journal_session(root: Path, sid: str, *, end: dict | None = None,
                     start: dict | None = None) -> ContextManager:
    ctx = ContextManager("SYS")
    journal = EventJournal(root, sid)
    ctx.attach_event_journal(journal)
    ctx.ensure_epoch("SYS", [])
    ctx.add_user("u1")
    ctx.add_assistant(Turn(role="assistant", parts=[
        Part(type="text", text="a1")]))
    ctx.append_control(
        "sys_internal", start or _start(), critical=True)
    if end is not None:
        ctx.append_control("sys_internal", end, critical=True)
    ctx.flush_event_journal()
    journal.close()
    return ctx


def _open_journal(root: Path, sid: str) -> EventJournal:
    return EventJournal(root, sid)


def test_success_pair_dedupe_and_order():
    """成功：按 operation_id 配对；重复 start/end 去重；顺序稳定。"""
    events = [
        _event("e1", 1, _start()),
        _event("e2", 2, _start()),
        _event("e3", 3, _end()),
        _event("e4", 4, _end()),
        _event("e5", 5, _start("cmp-2", index=2,
                               text="自动压缩开始（#2）")),
        _event("e6", 6, _end("cmp-2", status="failed",
                             context_changed=False,
                             stage="apply", error_code="apply_error",
                             text="自动压缩失败（#2；应用压缩结果失败；"
                                  "上下文未改动）")),
    ]
    ops = project_compaction_operations(events)
    assert [op.operation_id for op in ops] == ["cmp-1", "cmp-2"], ops
    first, second = ops
    assert first.status == "succeeded", first
    assert first.start_event_id == "e1" and first.end_event_id == "e3"
    assert first.duplicate_event_ids == ("e2", "e4"), first
    assert first.duration_ms == 40 and first.context_changed is True
    assert first.start_text.startswith("自动压缩开始")
    assert first.end_text.startswith("自动压缩完成")
    assert second.status == "failed" and second.context_changed is False
    assert second.stage == "apply" and second.error_code == "apply_error"
    assert second.duration_ms == 40
    # 只读：输入事件 payload 原样（start 仍是 running）。
    assert events[0]["payload"]["status"] == "running"
    assert events[0]["payload"]["phase"] == "start"
    print("✅ 成功/失败配对：operation_id、去重、顺序、duration/context 真实")


def test_orphan_start_interrupted_not_success():
    """孤立 start（resume/断线）：interrupted；展示不出现完成/成功。"""
    events = [_event("e1", 1, _start(index=3))]
    ops = project_compaction_operations(events)
    assert len(ops) == 1, ops
    op = ops[0]
    assert op.status == COMPACTION_OP_INTERRUPTED, op
    assert op.orphan and op.end_event_id == ""
    assert op.context_changed is None and op.duration_ms is None
    msgs = to_messages(DisplayProjector.project(events), operations=ops)
    items = _compaction_messages(msgs)
    assert len(items) == 1, items
    assert items[0]["status"] == COMPACTION_OP_INTERRUPTED, items[0]
    assert "已中断" in items[0]["content"], items[0]
    assert "自动压缩完成" not in items[0]["content"], items[0]
    assert "成功" not in items[0]["content"], items[0]
    assert "结果未知" in items[0]["content"], items[0]
    assert events[0]["payload"]["status"] == "running", "durable 未被改写"
    print("✅ 孤立 start => interrupted（不伪造成功；durable 不变）")


def test_end_only_and_invalid_status_unknown():
    """end-only 透传真实 status；非法 status/缺字段 => unknown。"""
    ops = project_compaction_operations([
        _event("e1", 1, _end(status="cancelled", context_changed=False,
                             text="自动压缩已取消（#1；上下文未改动）")),
        _event("e2", 2, {
            "kind": "compaction", "operation_id": "cmp-bad",
            "phase": "end", "status": "bogus", "text": "old text"}),
    ])
    end_only, invalid = ops
    assert end_only.status == "cancelled" and end_only.start_event_id == ""
    assert end_only.context_changed is False
    assert invalid.status == COMPACTION_OP_UNKNOWN, invalid
    assert invalid.context_changed is None and invalid.duration_ms is None
    msgs = to_messages(
        DisplayProjector.project([
            _event("e1", 1, _end(status="cancelled", context_changed=False,
                                 text="自动压缩已取消（#1；上下文未改动）")),
            _event("e2", 2, {
                "kind": "compaction", "operation_id": "cmp-bad",
                "phase": "end", "status": "bogus", "text": "old text"}),
        ]),
        operations=ops)
    items = _compaction_messages(msgs)
    assert items[0]["status"] == "cancelled", items[0]
    assert items[1]["status"] == COMPACTION_OP_UNKNOWN, items[1]
    assert items[1]["content"] == "old text", items[1]
    print("✅ end-only 状态透传；非法/缺字段 => unknown（不推断）")


def test_legacy_missing_identity_and_phase_unknown():
    """legacy 缺 operation_id/phase：独立 unknown，不推断成功。"""
    events = [
        _event("e1", 1, _start("")),                       # 缺 operation_id
        _event("e2", 2, {                                  # 缺 phase/status
            "kind": "compaction", "text": "旧记录"}),
    ]
    ops = project_compaction_operations(events)
    assert len(ops) == 2, ops
    assert ops[0].status == COMPACTION_OP_UNKNOWN, ops[0]
    assert ops[0].operation_id == "" and ops[0].start_event_id == "e1"
    assert ops[1].status == COMPACTION_OP_UNKNOWN, ops[1]
    assert ops[1].operation_id == "" and ops[1].start_event_id == ""
    assert ops[1].event_ids == ("e2",), ops[1]
    msgs = to_messages(DisplayProjector.project(events), operations=ops)
    items = _compaction_messages(msgs)
    assert len(items) == 2, items
    assert "状态未知" in items[0]["content"], items[0]
    assert items[1]["content"] == "旧记录", items[1]
    assert items[1]["status"] == COMPACTION_OP_UNKNOWN, items[1]
    print("✅ legacy 缺 operation_id/phase => unknown（不推断/不补 0）")


def test_duplicate_events_deduped_in_messages():
    """重复 start/end 只渲一次（展示层去重；durable 不动）。"""
    events = [
        _event("e1", 1, _start()),
        _event("e2", 2, _start()),
        _event("e3", 3, _end()),
        _event("e4", 4, _end()),
    ]
    ops = project_compaction_operations(events)
    msgs = to_messages(DisplayProjector.project(events), operations=ops)
    items = _compaction_messages(msgs)
    assert len(items) == 2, items
    assert [m["event_id"] for m in items] == ["e1", "e3"], items
    assert items[0]["status"] == "succeeded"
    assert items[1]["status"] == "succeeded"
    assert items[0]["content"].startswith("自动压缩开始")
    assert items[1]["content"].startswith("自动压缩完成")
    print("✅ 重复 start/end：展示去重（恰一对），durable 不重写")


def test_failed_end_context_changed_and_interrupted_text():
    """失败/中断 end：文案与 context_changed 真实；start 不冒充完成。"""
    failed = _end(status="failed", context_changed=False, stage="persist",
                  error_code="persist_error",
                  text="自动压缩失败（#1；写入压缩结果失败；上下文未改动）")
    interrupted = _end("cmp-i", status="interrupted", context_changed=False,
                       text="自动压缩已中断（#1；结果未知，按未完成处理）")
    events = [
        _event("s1", 1, _start()),
        _event("e1", 2, failed),
        _event("s2", 3, _start("cmp-i")),
        _event("e2", 4, interrupted),
    ]
    ops = project_compaction_operations(events)
    assert ops[0].status == "failed" and ops[0].context_changed is False
    assert ops[1].status == "interrupted"
    msgs = to_messages(DisplayProjector.project(events), operations=ops)
    items = _compaction_messages(msgs)
    assert len(items) == 4, items
    assert items[1]["status"] == "failed" and items[1]["context_changed"] is False
    assert "上下文未改动" in items[1]["content"], items[1]
    assert "完成" not in items[1]["content"], items[1]
    assert items[2]["content"].startswith("自动压缩开始"), items[2]
    assert items[3]["status"] == "interrupted", items[3]
    assert "已中断" in items[3]["content"], items[3]
    print("✅ 失败/中断：context_changed 真实；不把失败/中断显示为完成")


def test_timing_public_view_and_legacy_unknown():
    """timing 公共读取：合法 timing 可读；legacy/非法 = unknown（None）。"""
    meta = {
        "target_event_id": "a1", "duration_ms": 100, "generation_ms": 50,
        "timing": {
            "queue_wait_ms": 7, "tool_total_ms": 0,
            "approval_wait_ms": 3, "compaction_ms": 40,
            "steps": [{"step_index": 0, "generation_ms": 50, "tool_ms": 0}],
        },
    }
    view = turn_timing_view(meta)
    assert view == meta["timing"], view
    assert "total_ms" not in view and "generation_ms" not in view
    assert record_turn_timing({"payload": {"meta": meta}}) == meta["timing"]
    assert turn_timing_view({"target_event_id": "a1"}) is None
    assert record_turn_timing({"payload": {}}) is None
    assert turn_timing_view({"timing": {"total_ms": 5}}) is None, \
        "不推断/不读取第二总耗时"
    assert turn_timing_view({"timing": {"queue_wait_ms": "x"}}) is None
    print("✅ timing 只读投影：合法可读；legacy/非法 unknown（无 total_ms 副本）")


def test_real_journal_resume_orphan_start_snapshot_history():
    """真实 journal resume：孤立 start => interrupted（CLI/非 CLI 同投影）。"""
    root = _root()
    ctx = _journal_session(root, "s1")
    journal = _open_journal(root, "s1")
    try:
        before = len(list(journal.iter_events()))
        window = TranscriptWindow(journal, page_events=20)
        tail = window.tail()
        assert [op.status for op in tail.compaction_operations] == [
            "interrupted"], tail.compaction_operations
        msgs = messages_from_page(tail)
        items = _compaction_messages(msgs)
        assert len(items) == 1 and "已中断" in items[0]["content"], items
        assert items[0]["status"] == "interrupted", items[0]

        ref = SessionRef(str(root.parent), "s1", 1)
        snap = snapshot_from_window(window, ref)
        ops = snap.state["compaction_operations"]
        assert len(ops) == 1 and ops[0]["status"] == "interrupted", ops
        assert "已中断" in ops[0]["text"], ops[0]
        history = interaction_window_page_from_window(window)
        assert [op.status for op in history.compaction_operations] == [
            "interrupted"], history.compaction_operations
        # durable 原事件仍为 start/running；读路径不写盘。
        raw = [ev for ev in journal.iter_events()
               if ev.get("kind") == "sys_internal"]
        assert raw[0]["payload"]["phase"] == "start", raw[0]
        assert raw[0]["payload"]["status"] == "running", raw[0]
        assert len(list(journal.iter_events())) == before, "读路径不得写事件"
    finally:
        journal.close()
    # 模型不可见：恢复文案只存在于展示投影。
    messages = ctx.build_messages(mark_sent=False)
    assert "自动压缩" not in str(messages), messages
    print("✅ 真实 journal：孤立 start -> interrupted；snapshot/history/CLI "
          "同投影；durable/模型边界正确")


def test_real_journal_resume_success_pair():
    """真实 journal resume：start/end 成对成功；duration/context 真实。"""
    root = _root()
    _journal_session(root, "s2", end=_end())
    journal = _open_journal(root, "s2")
    try:
        window = TranscriptWindow(journal, page_events=20)
        tail = window.tail()
        assert len(tail.compaction_operations) == 1
        op = tail.compaction_operations[0]
        assert op.status == "succeeded", op
        assert op.duration_ms == 40 and op.context_changed is True
        items = _compaction_messages(messages_from_page(tail))
        assert len(items) == 2, items
        assert items[0]["content"].startswith("自动压缩开始")
        assert items[1]["content"].startswith("自动压缩完成")
        assert items[1]["status"] == "succeeded"
        ref = SessionRef(str(root.parent), "s2", 1)
        snap = snapshot_from_window(window, ref)
        assert snap.state["compaction_operations"][0]["status"] == "succeeded"
        assert snap.state["compaction_operations"][0][
            "context_changed"] is True
    finally:
        journal.close()
    print("✅ 真实 journal：start/end 成对成功（duration/context_changed 真实）")


def test_cli_replay_history_uses_same_projection():
    """CLI resume/replay（_replay_history）使用同一 operations 投影。"""
    from deeparche.product.orch.actions.helpers import _replay_history

    events = [
        {"event_id": "u1", "seq": 1, "kind": "turn", "ts": "t",
         "payload": {"turn": {"role": "user", "parts": [
             {"type": "text", "text": "hi"}]}}},
        _event("s1", 2, _start()),
    ]
    renders: list[list[dict]] = []
    ctx = SimpleNamespace(
        context=SimpleNamespace(events=tuple(events)),
        cost_tracker=None, components=SimpleNamespace(),
        loop=SimpleNamespace(capabilities={}), command_visibility=None,
        emit=lambda text, level="info": None,
        render_history=lambda messages, cost_rows=None: renders.append(
            messages),
    )
    _replay_history(ctx)
    assert renders, "replay 未渲染"
    items = _compaction_messages(renders[0])
    assert len(items) == 1 and "已中断" in items[0]["content"], items
    assert items[0]["status"] == "interrupted", items[0]
    print("✅ CLI replay：与 Snapshot/event.history 同投影（孤立 start 中断）")


def test_public_views_json_and_text_single_source():
    """公共视图可 JSON 序列化；恢复文案与 messages 单源。"""
    events = [_event("e1", 1, _start())]
    views = compaction_operations_from_events(events)
    assert views[0]["status"] == "interrupted"
    assert views[0]["text"] == compaction_operation_text(
        project_compaction_operations(events)[0])
    assert "已中断" in views[0]["text"]
    payload = json.dumps(views, ensure_ascii=False)
    assert "interrupted" in payload
    single = compaction_operation_view(
        project_compaction_operations(events)[0])
    assert single == views[0]
    # 非 lifecycle 事件不产出 operation（不误报）；check 脉冲（StreamEvent
    # 形态/非 sys_internal）也不得映射为 actual start。
    assert compaction_operations_from_events([
        _event("x1", 1, {"kind": "title", "text": "标题"})]) == []
    assert compaction_operations_from_events([
        {"event_id": "p1", "seq": 1, "kind": "compaction",
         "payload": {"delta": "start"}, "ts": "t"}]) == []
    print("✅ 公共 operation 视图：JSON 可序列化；文案单源；非 lifecycle/"
          "check 脉冲不误报")


if __name__ == "__main__":
    setup_stdout()
    tests = [
        test_success_pair_dedupe_and_order,
        test_orphan_start_interrupted_not_success,
        test_end_only_and_invalid_status_unknown,
        test_legacy_missing_identity_and_phase_unknown,
        test_duplicate_events_deduped_in_messages,
        test_failed_end_context_changed_and_interrupted_text,
        test_timing_public_view_and_legacy_unknown,
        test_real_journal_resume_orphan_start_snapshot_history,
        test_real_journal_resume_success_pair,
        test_cli_replay_history_uses_same_projection,
        test_public_views_json_and_text_single_source,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    print()
    if failed:
        print(f"压缩展示/恢复测试: {len(tests) - failed}/{len(tests)} 通过，"
              f"{failed} 失败 ❌")
        sys.exit(1)
    print(f"压缩展示/恢复测试全部通过 ✅（{len(tests)} 项）")
