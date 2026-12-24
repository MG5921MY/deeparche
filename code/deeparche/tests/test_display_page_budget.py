"""交互页 unit 数预算（PLAN-000476 P3 / DEC-000147 D2）。

锁定：
- `TranscriptWindow.tail/before/after` 的 `limit` = InteractionUnit 数
  （默认 20，范围 1..100）；`page_events` 只是内部事件扫描 chunk；
- 不按字节裁切/跳过 unit；单 unit 无论多大都完整返回；
- tail/before 的 has_more 表示仍有更旧 unit；after 表示仍有更新 unit；
- cursor 只落完整 unit 边界；before/after 分页连续（无重复/无 gap）；
- 缓存键包含 direction/cursor/unit_limit/base.last_seq/view_epoch：
  不同 limit 交替、写后读都不会命中旧页；
- 没有 max_bytes / PageBudget / 8 MiB 页选择。

运行：python tests/test_display_page_budget.py
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

from deeparche.core.context import ContextManager  # noqa: E402
from deeparche.core.types import Part, Turn  # noqa: E402
from deeparche.orch.event_journal import EventJournal  # noqa: E402
from deeparche.orch.transcript import DisplayProjector  # noqa: E402
from deeparche.product.api import SessionRef  # noqa: E402
from deeparche.product.api.display import snapshot_from_window  # noqa: E402
from deeparche.product.orch.transcript_view import (  # noqa: E402
    INTERACTION_PAGE_DEFAULT_LIMIT, INTERACTION_PAGE_MAX_LIMIT,
    INTERACTION_PAGE_MIN_LIMIT, TranscriptWindow, split_display_units,
    validate_interaction_unit_limit)


def _build_session(root: Path, sid: str, pairs) -> None:
    ctx = ContextManager("SYS")
    journal = EventJournal(root, sid)
    ctx.attach_event_journal(journal)
    ctx.ensure_epoch("SYS", [])
    for user_text, assistant_text in pairs:
        ctx.add_user(user_text)
        ctx.add_assistant(Turn(role="assistant", parts=[
            Part(type="text", text=assistant_text)]))
    ctx.flush_event_journal()
    journal.close()


def _units_state(root: Path, sid: str):
    journal = EventJournal(root, sid, read_only=True)
    try:
        events = list(journal.iter_events())
    finally:
        journal.close()
    records = DisplayProjector.project(events)
    units = split_display_units(records)
    seq_by_id = {str(e["event_id"]): int(e["seq"]) for e in events}
    return events, units, seq_by_id


def _unit_ids(unit) -> list[str]:
    return [record.event_id for record in unit.records]


def _ids(records) -> list[str]:
    return [record.event_id for record in records]


def test_tail_limit_and_before_continuity() -> None:
    """tail(2) = 最新 2 个完整 unit；before 连续、无重复/漏页。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        _build_session(root, "s1", [
            (f"q{i}", f"a{i}") for i in range(1, 7)])
        _events, units, seq = _units_state(root, "s1")
        assert len(units) == 6
        journal = EventJournal(root, "s1", read_only=True)
        try:
            window = TranscriptWindow(
                journal, page_events=3, max_cached_pages=3)
            tail = window.tail(2)
            assert _ids(tail.records) == (
                _unit_ids(units[4]) + _unit_ids(units[5]))
            assert tail.start_seq == seq[units[4].start_event_id]
            assert tail.end_seq == seq[units[5].end_event_id]
            assert tail.before_cursor == seq[units[4].start_event_id]
            assert tail.has_more is True

            page2 = window.before(tail.before_cursor, 2)
            assert page2 is not None
            assert _ids(page2.records) == (
                _unit_ids(units[2]) + _unit_ids(units[3]))
            assert page2.before_cursor == seq[units[2].start_event_id]
            assert page2.has_more is True

            page3 = window.before(page2.before_cursor, 2)
            assert page3 is not None
            assert _ids(page3.records) == (
                _unit_ids(units[0]) + _unit_ids(units[1]))
            assert page3.before_cursor is None
            assert page3.has_more is False

            combined = (_ids(page3.records) + _ids(page2.records)
                        + _ids(tail.records))
            expected = [record.event_id
                        for unit in units for record in unit.records]
            assert combined == expected, "分页出现漏页/重复"
        finally:
            journal.close()
    print("✅ tail/before：unit 数选择；无重复/漏页")


def test_user_only_partial_and_control_only_units() -> None:
    """user-only / partial assistant / control-only 都是合法 InteractionUnit。"""
    from deeparche.orch.transcript import (
        ROLE_ASSISTANT, ROLE_CONTROL, ROLE_USER, TranscriptRecord)
    from deeparche.product.harness.page import InteractionUnit

    def rec(eid: str, kind: str, role: str, payload: dict) -> TranscriptRecord:
        return TranscriptRecord(
            event_id=eid, ts="t", kind=kind, role=role,
            payload=payload, visible=True)

    user_only = split_display_units([rec(
        "u1", "turn", ROLE_USER,
        {"turn": {"role": "user", "parts": [{"type": "text",
                                             "text": "q"}]}})])
    partial = split_display_units([
        rec("u2", "turn", ROLE_USER,
            {"turn": {"role": "user", "parts": []}}),
        rec("a2", "turn", ROLE_ASSISTANT,
            {"turn": {"role": "assistant", "parts": []}}),
    ])
    control_only = split_display_units([rec(
        "c1", "notice", ROLE_CONTROL, {"text": "n"})])
    assert [len(unit.records) for unit in user_only] == [1]
    assert [len(unit.records) for unit in partial] == [2]
    assert [len(unit.records) for unit in control_only] == [1]
    for index, groups in enumerate((user_only, partial, control_only)):
        unit = InteractionUnit(
            start_event_id=groups[0].records[0].event_id,
            end_event_id=groups[0].records[-1].event_id,
            start_seq=index + 1, end_seq=index + 1,
            records=tuple({"event_id": r.event_id}
                          for r in groups[0].records))
        assert unit.records
    print("✅ user-only/partial/control-only 均为合法 unit")


def test_limit_one_twenty_hundred() -> None:
    """limit=1/20/100 都按 unit 数返回；默认 20；超量才 has_more。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        _build_session(root, "s1", [
            (f"q{i}", f"a{i}") for i in range(120)])
        journal = EventJournal(root, "s1", read_only=True)
        try:
            window = TranscriptWindow(
                journal, page_events=9, max_cached_pages=2)
            assert len(window.tail(1).units) == 1
            assert window.tail(1).has_more is True
            assert len(window.tail(20).units) == 20
            assert window.tail(20).has_more is True
            full = window.tail(100)
            assert len(full.units) == 100
            assert full.has_more is True
            assert len(window.tail().units) == INTERACTION_PAGE_DEFAULT_LIMIT
            everything = window.tail(100)
            older = window.before(everything.before_cursor, 100)
            assert older is not None and len(older.units) == 20
            assert older.has_more is False
        finally:
            journal.close()
    print("✅ limit=1/20/100 按 unit 数返回；默认 20")


def test_single_oversized_unit_returned_whole() -> None:
    """单 unit 超大仍完整返回：不按字节裁切、不跳过。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        huge = "X" * (2 * 1024 * 1024)
        _build_session(root, "s1", [("q1", huge), ("q2", "a2")])
        _events, units, _seq = _units_state(root, "s1")
        journal = EventJournal(root, "s1", read_only=True)
        try:
            window = TranscriptWindow(
                journal, page_events=2, max_cached_pages=2)
            tail = window.tail(1)
            assert _ids(tail.records) == _unit_ids(units[1])
            full = window.tail(10)
            big_unit = next(unit for unit in full.units
                            if unit.start_event_id == units[0].start_event_id)
            encoded = "".join(str(record.payload) for record in big_unit.records)
            assert huge in encoded, "超大 unit 被裁切"
        finally:
            journal.close()
    print("✅ 单 unit 超大：完整返回，不按字节裁切")


def test_after_forward_pagination_contiguous() -> None:
    """after(forward)：unit 边界续读；has_more 表示仍有更新 unit。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        _build_session(root, "s1", [
            (f"q{i}", f"a{i}") for i in range(1, 7)])
        _events, units, seq = _units_state(root, "s1")
        journal = EventJournal(root, "s1", read_only=True)
        try:
            window = TranscriptWindow(
                journal, page_events=2, max_cached_pages=2)
            page1 = window.after(0, 2)
            assert page1 is not None
            assert _ids(page1.records) == (
                _unit_ids(units[0]) + _unit_ids(units[1]))
            assert page1.after_cursor == seq[units[1].end_event_id]
            assert page1.has_more is True

            page2 = window.after(page1.after_cursor, 2)
            assert page2 is not None
            assert _ids(page2.records) == (
                _unit_ids(units[2]) + _unit_ids(units[3]))
            assert page2.has_more is True

            page3 = window.after(page2.after_cursor, 2)
            assert page3 is not None
            assert _ids(page3.records) == (
                _unit_ids(units[4]) + _unit_ids(units[5]))
            assert page3.after_cursor is None
            assert page3.has_more is False, "forward 尾页仍有更新 unit"

            combined = (_ids(page1.records) + _ids(page2.records)
                        + _ids(page3.records))
            expected = [record.event_id
                        for unit in units for record in unit.records]
            assert combined == expected, "after 分页出现重复/漏页"
        finally:
            journal.close()
    print("✅ after/forward：unit 边界续读；has_more 方向正确")


def test_unit_spans_multiple_event_pages() -> None:
    """单 unit 跨多个事件页：tool 批次/notice/compaction 同页完整返回。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        ctx = ContextManager("SYS")
        journal = EventJournal(root, "s1")
        ctx.attach_event_journal(journal)
        ctx.ensure_epoch("SYS", [])
        ctx.add_user("u1")
        ctx.add_assistant(Turn(role="assistant", parts=[
            Part(type="text", text="a1")]))
        u2 = ctx.add_user("u2").event_id
        call = ctx.add_assistant(Turn(role="assistant", parts=[Part(
            type="tool_call", tool_call_id="tc-page",
            tool_name="echo", tool_arguments={"x": 1})]))
        ctx.inject("mid-notice")       # 工具批次未闭合：排队
        ctx.add_tool_result("tc-page", "echo", "r-page")
        mid_notice = ctx.events[-1].event_id
        ctx.add_assistant(Turn(role="assistant", parts=[
            Part(type="text", text="a2")]))
        comp = ctx.apply_compaction({
            "summary": "SUM", "source": "model", "index": 1,
            "tail_start_id": u2, "pinned_ids": [], "prefix_ids": []})
        ctx.flush_event_journal()
        journal.close()

        _events, units, _seq = _units_state(root, "s1")
        assert len(units) == 2
        journal = EventJournal(root, "s1", read_only=True)
        try:
            window = TranscriptWindow(
                journal, page_events=1, max_cached_pages=2)
            tail = window.tail(1)
            tail_ids = set(_ids(tail.records))
            assert tail.records and tail.records[0].event_id == u2
            assert call.event_id in tail_ids, "tool_call 被切出 unit"
            assert mid_notice in tail_ids, "notice 被切出 unit"
            assert comp in tail_ids, "compaction 被切出 unit"
            tool_results = [record for record in tail.records
                            if record.role == "tool"]
            assert tool_results and tool_results[0].payload[
                "turn"]["parts"][0]["tool_result"] == "r-page"
            assert tail.has_more is True
            assert window.before(tail.before_cursor) is not None
        finally:
            journal.close()
    print("✅ 单 unit 跨多事件页：tool/notice/compaction 不拆页")


def test_page_reads_do_not_full_scan() -> None:
    """页读取只走 page_before/page_after；不 iter_events/get_event。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        _build_session(root, "s1", [
            (f"q{i}", f"a{i}") for i in range(60)])
        _events, _units, _seq = _units_state(root, "s1")

        inner = EventJournal(root, "s1", read_only=True)

        class _Guarded:
            def __init__(self, journal) -> None:
                self._journal = journal
                self.before_calls = 0
                self.after_calls = 0

            def page_before(self, seq, limit):
                self.before_calls += 1
                return self._journal.page_before(seq, limit)

            def page_after(self, seq, limit):
                self.after_calls += 1
                return self._journal.page_after(seq, limit)

            def iter_events(self, *args, **kwargs):
                raise AssertionError("页读取不得调用 iter_events")

            def get_event(self, *args, **kwargs):
                raise AssertionError("页读取不得逐事件 get_event")

            def __getattr__(self, name):
                return getattr(self._journal, name)

        guarded = _Guarded(inner)
        try:
            window = TranscriptWindow(
                guarded, page_events=10, max_cached_pages=2)
            tail = window.tail(2)
            assert len(tail.units) == 2
            page = window.before(tail.before_cursor, 2)
            assert page is not None and len(page.units) == 2
            assert guarded.before_calls < 10, guarded.before_calls
            assert window.cached_pages <= 2
        finally:
            inner.close()
    print("✅ 页读取不重扫全量；缓存有界")


def test_limit_validation_and_defaults() -> None:
    """unit limit 冻结值；0/-1/101/bool/None 等 fail-visible。"""
    assert INTERACTION_PAGE_MIN_LIMIT == 1
    assert INTERACTION_PAGE_DEFAULT_LIMIT == 20
    assert INTERACTION_PAGE_MAX_LIMIT == 100
    for good in (1, 20, 100):
        assert validate_interaction_unit_limit(good) == good
    for bad in (0, -1, 101, True, False, None, 1.5, "20"):
        try:
            validate_interaction_unit_limit(bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"非法 unit limit 未拒绝: {bad!r}")

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        journal = EventJournal(root, "empty")
        try:
            window = TranscriptWindow(journal)
            assert len(window.tail().units) == 0
            for bad in (0, -1, 101, True, False, 1.5, "20"):
                try:
                    window.tail(bad)
                except ValueError:
                    pass
                else:
                    raise AssertionError(
                        f"window.tail 非法 limit 未拒绝: {bad!r}")
        finally:
            journal.close()
    print("✅ unit limit 1..100（默认 20）；非法值 fail-visible")


def test_cache_keys_include_limit_and_write_after_read() -> None:
    """不同 limit 交替无污染；写后读不命中旧页（base.last_seq/view_epoch）。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        _build_session(root, "s1", [
            (f"q{i}", f"a{i}") for i in range(5)])
        _events, units, _seq = _units_state(root, "s1")
        journal = EventJournal(root, "s1", read_only=True)
        try:
            window = TranscriptWindow(
                journal, page_events=2, max_cached_pages=4)
            one = window.tail(1)
            twenty = window.tail(20)
            one_again = window.tail(1)
            assert len(one.units) == 1
            assert len(twenty.units) == 5
            assert len(one_again.units) == 1
            assert one_again.units == one.units
            assert window.cached_pages <= 4

            from deeparche.core.context import ConversationEvent

            latest = int(journal.latest_seq() or 0)
            incremental = [
                {"event_id": "evt-wr-1", "seq": latest + 1, "kind": "turn",
                 "payload": {"turn": {
                     "role": "user", "event_id": "evt-wr-1",
                     "parts": [{"type": "text", "text": "q-new"}]}},
                 "ts": "t"},
                {"event_id": "evt-wr-2", "seq": latest + 2, "kind": "turn",
                 "payload": {"turn": {
                     "role": "assistant", "event_id": "evt-wr-2",
                     "parts": [{"type": "text", "text": "a-new"}]}},
                 "ts": "t"},
            ]
            writer = EventJournal(root, "s1")
            writer.append_many(
                [ConversationEvent.from_dict(ev) for ev in incremental],
                critical=True)
            writer.close()

            fresh = window.tail(1)
            assert len(fresh.units) == 1
            assert "q-new" in str(fresh.units[0].records[0].payload), (
                "写后读命中了旧页（缓存键缺少 base.last_seq）")
            assert fresh.end_seq > one.end_seq
        finally:
            journal.close()
    print("✅ 缓存键含 limit/last_seq/view_epoch；交替与写后读正确")


def test_snapshot_tail_page_metadata() -> None:
    """Snapshot 复合 envelope：cursor/latest_seq/before/has_more/transcript 页。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        ctx = ContextManager("SYS")
        journal = EventJournal(root, "s1")
        ctx.attach_event_journal(journal)
        ctx.ensure_epoch("SYS", [])
        ctx.add_user("q1")
        assistant = ctx.add_assistant(Turn(role="assistant", parts=[
            Part(type="text", text="a1")]))
        ctx.append_control("sys_turn_meta", {
            "target_event_id": assistant.event_id, "duration_ms": 9,
        }, critical=True)
        ctx.flush_event_journal()
        journal.close()

        events, units, seq = _units_state(root, "s1")
        assert len(units) == 1
        last_record = units[0].records[-1]
        latest = int(events[-1]["seq"])
        assert seq[last_record.event_id] < latest, "尾部应有非展示事件"

        ref = SessionRef(str(root.parent), "s1", 1)
        journal = EventJournal(root, "s1", read_only=True)
        try:
            window = TranscriptWindow(
                journal, page_events=4, max_cached_pages=2)
            snap = snapshot_from_window(window, ref, unit_limit=20)
            assert snap.cursor == seq[last_record.event_id]
            assert snap.latest_seq == latest
            assert snap.cursor != snap.latest_seq
            assert snap.has_more is False
            transcript = snap.state["transcript"]
            assert len(transcript.units) == 1
            assert transcript.units[0].start_seq == seq[units[0].start_event_id]
            assert snap.view_epoch == transcript.view_epoch
        finally:
            journal.close()
    print("✅ Snapshot cursor(unit end) 与 latest_seq(journal) 分离；transcript 页")


def main() -> int:
    setup_stdout()
    tests = [
        test_tail_limit_and_before_continuity,
        test_user_only_partial_and_control_only_units,
        test_limit_one_twenty_hundred,
        test_single_oversized_unit_returned_whole,
        test_after_forward_pagination_contiguous,
        test_unit_spans_multiple_event_pages,
        test_page_reads_do_not_full_scan,
        test_limit_validation_and_defaults,
        test_cache_keys_include_limit_and_write_after_read,
        test_snapshot_tail_page_metadata,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            failed += 1
            import traceback
            print(f"❌ {fn.__name__}: {exc}")
            traceback.print_exc()
    if failed:
        print(f"\n交互页 unit 预算: {len(tests) - failed}/{len(tests)} 通过，"
              f"{failed} 失败")
        return 1
    print(f"\n交互页 unit 预算全部通过 ✅（{len(tests)} 项）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
