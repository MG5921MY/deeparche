"""T2 展示页预算（PLAN-000458 / DEC-000143 / CONTRACT「展示问答对预算契约」）。

锁定：
- DISPLAY_PAGE_MAX_BYTES=8 MiB（默认）；预算单位 = unit 展示记录 JSON
  紧凑序列化 UTF-8 字节（`display_unit_size_bytes` 生产单源）；
- tail/before/after 只选完整 unit：至少 1 个、预算内最多、单 unit 超预算
  整对返回；
- 已选 >=1 后候选超预算：候选整对退出当前页，不裁切、不跳过；
  has_more/cursor 停在完整 unit 边界；
- before/after 分页连续（无重复/无 gap）；cursor 只落 unit 边界；
- 单 unit 可跨多个事件页；读取不重扫全量（不调用 iter_events/get_event）。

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
    DISPLAY_FIELD_MAX_BYTES, DISPLAY_PAGE_MAX_BYTES,
    TranscriptWindow, display_unit_size_bytes, split_display_units)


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


def _window(*, page_events: int, page_max_bytes: int, journal,
            max_cached_pages: int = 3) -> TranscriptWindow:
    return TranscriptWindow(
        journal, page_events=page_events,
        max_cached_pages=max_cached_pages,
        page_max_bytes=page_max_bytes)


def test_tail_budget_candidate_stop_and_before_continuity() -> None:
    """多 unit 预算：预算内最多；候选超预算整对退出；before 连续无重复。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        _build_session(root, "s1", [
            ("q1", "a1" + "x" * 1000),
            ("q2", "a2" + "x" * 1000),
            ("q3", "a3"),
            ("q4", "a4"),
        ])
        _events, units, seq = _units_state(root, "s1")
        assert len(units) == 4
        sizes = [display_unit_size_bytes(unit) for unit in units]
        budget = sizes[2] + sizes[3]
        assert sizes[1] > budget, "U2 应单 unit 超预算"

        journal = EventJournal(root, "s1", read_only=True)
        try:
            window = _window(
                page_events=3, page_max_bytes=budget, journal=journal)
            tail = window.tail()
            assert _ids(tail.records) == (
                _unit_ids(units[2]) + _unit_ids(units[3]))
            assert tail.start_seq == seq[units[2].start_event_id]
            assert tail.end_seq == seq[units[3].end_event_id]
            assert tail.before_cursor == seq[units[2].start_event_id]
            assert tail.has_more is True

            page2 = window.before(tail.before_cursor, 3)
            assert page2 is not None
            assert _ids(page2.records) == _unit_ids(units[1]), (
                "中间超大 unit 被跳过/裁切")
            assert page2.start_seq == seq[units[1].start_event_id]
            assert page2.end_seq == seq[units[1].end_event_id]
            assert page2.before_cursor == seq[units[1].start_event_id]
            assert page2.has_more is True

            page3 = window.before(page2.before_cursor, 3)
            assert page3 is not None
            assert _ids(page3.records) == _unit_ids(units[0])
            assert page3.start_seq == seq[units[0].start_event_id]
            assert page3.end_seq == seq[units[0].end_event_id]
            assert page3.before_cursor is None
            assert page3.has_more is False

            combined = (_ids(page3.records) + _ids(page2.records)
                        + _ids(tail.records))
            expected = [record.event_id
                        for unit in units for record in unit.records]
            assert combined == expected, "分页出现漏页/重复"
        finally:
            journal.close()
    print("✅ tail/before：预算内最多；候选停止；无重复/漏页")


def test_single_oversized_unit_returned_whole() -> None:
    """0 个已选时单 unit 超预算：整对返回，不裁切；候选留给下一页。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        _build_session(root, "s1", [
            ("q1", "a1"),
            ("q2", "a2" + "y" * 2000),
        ])
        _events, units, seq = _units_state(root, "s1")
        sizes = [display_unit_size_bytes(unit) for unit in units]
        budget = sizes[1] - 1
        assert budget > 0

        journal = EventJournal(root, "s1", read_only=True)
        try:
            window = _window(
                page_events=2, page_max_bytes=budget, journal=journal)
            tail = window.tail()
            assert _ids(tail.records) == _unit_ids(units[1])
            assert tail.start_seq == seq[units[1].start_event_id]
            assert tail.end_seq == seq[units[1].end_event_id]
            assert tail.before_cursor == seq[units[1].start_event_id]
            assert tail.has_more is True

            older = window.before(tail.before_cursor, 2)
            assert older is not None
            assert _ids(older.records) == _unit_ids(units[0])
            assert older.has_more is False
            assert older.before_cursor is None
        finally:
            journal.close()
    print("✅ 单 unit 超预算：整对返回；更旧 unit 下一页续读")


def test_after_budget_pagination_contiguous() -> None:
    """after：候选边界续读；无重复/无 gap；cursor 只落 unit 边界。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        _build_session(root, "s1", [
            ("q1", "a1"), ("q2", "a2"), ("q3", "a3"), ("q4", "a4")])
        _events, units, seq = _units_state(root, "s1")
        sizes = [display_unit_size_bytes(unit) for unit in units]
        assert len(set(sizes)) == 1, sizes
        budget = sizes[0] + sizes[1]

        journal = EventJournal(root, "s1", read_only=True)
        try:
            window = _window(
                page_events=2, page_max_bytes=budget, journal=journal)
            page1 = window.after(0)
            assert page1 is not None
            assert _ids(page1.records) == (
                _unit_ids(units[0]) + _unit_ids(units[1]))
            assert page1.start_seq == seq[units[0].start_event_id]
            assert page1.end_seq == seq[units[1].end_event_id]
            assert page1.after_cursor == seq[units[1].end_event_id]
            assert page1.before_cursor is None
            assert page1.has_more is False

            page2 = window.after(page1.after_cursor)
            assert page2 is not None
            assert _ids(page2.records) == (
                _unit_ids(units[2]) + _unit_ids(units[3]))
            assert page2.start_seq == seq[units[2].start_event_id]
            assert page2.end_seq == seq[units[3].end_event_id]
            assert page2.before_cursor == seq[units[2].start_event_id]
            assert page2.after_cursor is None
            # after.has_more 保持“仍有更旧历史”的既有语义（cursor>0）。
            assert page2.has_more is True

            combined = _ids(page1.records) + _ids(page2.records)
            expected = [record.event_id
                        for unit in units for record in unit.records]
            assert combined == expected, "after 分页出现重复/漏页"
        finally:
            journal.close()
    print("✅ after：候选边界续读；无重复/无 gap")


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

        _events, units, seq = _units_state(root, "s1")
        assert len(units) == 2
        journal = EventJournal(root, "s1", read_only=True)
        try:
            window = _window(
                page_events=1, page_max_bytes=1, journal=journal)
            tail = window.tail()
            tail_ids = set(_ids(tail.records))
            assert tail.records and tail.records[0].event_id == u2
            assert call.event_id in tail_ids, "tool_call 被切出 unit"
            assert mid_notice in tail_ids, "notice 被切出 unit"
            assert comp in tail_ids, "compaction 被切出 unit"
            tool_results = [record for record in tail.records
                            if record.role == "tool"]
            assert tool_results and tool_results[0].payload[
                "turn"]["parts"][0]["tool_result"] == "r-page"
            assert tail.start_seq == seq[u2]
            assert tail.has_more is True
            assert window.before(tail.before_cursor) is not None
        finally:
            journal.close()
    print("✅ 单 unit 跨多事件页：tool/notice/compaction 不拆页")


def test_budget_page_does_not_full_scan() -> None:
    """预算页读取只走 page_before/page_after；不 iter_events/get_event。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        _build_session(root, "s1", [
            (f"q{i}", f"a{i}") for i in range(60)])
        _events, units, _seq = _units_state(root, "s1")
        sizes = [display_unit_size_bytes(unit) for unit in units]
        budget = sizes[-1] + sizes[-2]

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
                raise AssertionError("预算页读取不得调用 iter_events")

            def get_event(self, *args, **kwargs):
                raise AssertionError("预算页读取不得逐事件 get_event")

            def __getattr__(self, name):
                return getattr(self._journal, name)

        guarded = _Guarded(inner)
        try:
            window = TranscriptWindow(
                guarded, page_events=10, max_cached_pages=2,
                page_max_bytes=budget)
            tail = window.tail()
            assert tail.records
            page = window.before(tail.before_cursor)
            assert page is not None and page.records
            # 60 个 unit / 每页 10 事件 ≈ 12+ 事件页；预算只需要少数页。
            assert guarded.before_calls < 10, guarded.before_calls
            assert window.cached_pages <= 2
        finally:
            inner.close()
    print("✅ 预算页不重扫全量；页缓存有界")


def test_page_max_bytes_validation_and_frozen_limits() -> None:
    """page_max_bytes 非法值 fail-visible；默认/字段常量冻结。"""
    assert DISPLAY_PAGE_MAX_BYTES == 8 * 1024 * 1024
    assert DISPLAY_FIELD_MAX_BYTES == 4 * 1024 * 1024
    assert DISPLAY_FIELD_MAX_BYTES < DISPLAY_PAGE_MAX_BYTES
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        journal = EventJournal(root, "empty")
        try:
            window = TranscriptWindow(journal)
            assert window._page_max_bytes == DISPLAY_PAGE_MAX_BYTES
            for bad in (0, -1, True, "8", 2.5, None):
                try:
                    TranscriptWindow(journal, page_max_bytes=bad)
                except ValueError:
                    pass
                else:
                    raise AssertionError(
                        f"非法 page_max_bytes 未拒绝: {bad!r}")
        finally:
            journal.close()
    print("✅ page_max_bytes 校验；8 MiB/4 MiB 冻结值")


def test_snapshot_cursor_and_latest_seq_coordinate() -> None:
    """snapshot.cursor = unit end；latest_seq = journal 最新 seq（可不同）。"""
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
            window = _window(
                page_events=4,
                page_max_bytes=DISPLAY_PAGE_MAX_BYTES, journal=journal)
            tail = window.tail()
            assert tail.end_seq == seq[last_record.event_id]
            assert window.latest_seq == latest
            snap = snapshot_from_window(window, ref)
            assert snap.cursor == seq[last_record.event_id]
            assert snap.latest_seq == latest
            assert snap.cursor != snap.latest_seq
        finally:
            journal.close()
    print("✅ snapshot.cursor(unit end) 与 latest_seq(journal) 坐标分离")


def main() -> int:
    setup_stdout()
    tests = [
        test_tail_budget_candidate_stop_and_before_continuity,
        test_single_oversized_unit_returned_whole,
        test_after_budget_pagination_contiguous,
        test_unit_spans_multiple_event_pages,
        test_budget_page_does_not_full_scan,
        test_page_max_bytes_validation_and_frozen_limits,
        test_snapshot_cursor_and_latest_seq_coordinate,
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
        print(f"\n展示页预算: {len(tests) - failed}/{len(tests)} 通过，"
              f"{failed} 失败")
        return 1
    print(f"\n展示页预算全部通过 ✅（{len(tests)} 项）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
