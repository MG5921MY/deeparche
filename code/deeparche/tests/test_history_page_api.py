"""历史页读取 / API / CLI 契约（OUT-000342 / OUT-000347）。

锁定：
- 页读取只走 EventJournal.page_before/page_after/get_event，不调用 load_events；
- 尾页/旧页按序拼接与全量投影逐条一致；页缓存有界；
- snapshot.transcript 是尾页（before_cursor/has_more）；拼接旧页 == 全量；
- events_since 只读 (after_seq, after_seq+limit]，cursor/has_more/truncated；
- history_page DTO（cursor/before/after/records/view_epoch）；
- CLI `_render_history` 接受页流，输出与扁平 messages 一致。

运行：python tests/test_history_page_api.py
"""

from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

from deeparche.core.context import ContextManager  # noqa: E402
from deeparche.core.types import Part, Turn  # noqa: E402
from deeparche.orch.event_journal import EventJournal, load_events  # noqa: E402
from deeparche.orch.session import FileSessionStore  # noqa: E402
from deeparche.orch.transcript import DisplayProjector  # noqa: E402
from deeparche.product.api import (  # noqa: E402
    Attachment, HistoryPage, SessionRef)
from deeparche.product.api.runtime import (  # noqa: E402
    EVENTS_SINCE_DEFAULT_LIMIT, EVENTS_SINCE_MAX_LIMIT, WorkspaceAssembler)
from deeparche.product.orch.transcript_view import (  # noqa: E402
    TranscriptWindow, to_messages)


def _sig(records) -> list[str]:
    return [json.dumps(r.to_dict() if hasattr(r, "to_dict") else r,
                       ensure_ascii=False, sort_keys=True)
            for r in records]


def _pair(ctx: ContextManager, user: str, assistant: str) -> None:
    ctx.add_user(user)
    ctx.add_assistant(Turn(role="assistant", parts=[
        Part(type="text", text=assistant)]))


def _make_session(root: Path, sid: str = "s1", *,
                  complex_state: bool = False) -> None:
    ctx = ContextManager("SYS")
    journal = EventJournal(root, sid)
    ctx.attach_event_journal(journal)
    ctx.ensure_epoch("SYS", [])
    for i in range(1, 9):
        _pair(ctx, f"u{i}", f"a{i}")
    if complex_state:
        ctx.apply_revert(ctx.turns[0].event_id)
        _pair(ctx, "u9", "a9")
        ctx.apply_revert(ctx.turns[-1].event_id)
        _pair(ctx, "u10", "a10")
        ctx.reset_with_turns([])
        _pair(ctx, "u11", "a11")
        ctx.set_assistant_text("a11-revised")
        uid = ctx.events[-2].event_id
        for i in range(12, 18):
            _pair(ctx, f"u{i}", f"a{i}")
        # overlay 目标在旧页、事件在尾页：跨页仍生效。
        ctx.append_control("sys_reclaim", {
            "target_event_ids": [uid], "note": " [reclaimed]",
        }, critical=True)
        ctx.append_control("sys_turn_meta", {
            "target_event_id": uid, "duration_ms": 7,
        }, critical=True)
    ctx.flush_event_journal()
    journal.close()


def _root() -> Path:
    return Path(tempfile.mkdtemp(prefix="hist_page_")) / "sessions"


def _write_events(root: Path, sid: str, seqs,
                  name: str = "events.jsonl") -> None:
    """直接写事件段（合成起始 seq > 1 的会话，测 truncated/跨段边界）。"""
    session = root / sid
    session.mkdir(parents=True, exist_ok=True)
    lines = []
    for seq in seqs:
        lines.append(json.dumps({
            "event_id": f"e{seq}", "seq": int(seq), "kind": "turn",
            "payload": {"turn": {"role": "user", "parts": [
                {"type": "text", "text": f"u{seq}"}]}},
            "ts": "t",
        }, ensure_ascii=False) + "\n")
    (session / name).write_text("".join(lines), encoding="utf-8")
    if name == "events.jsonl":
        # 合成会话也必须具备 session open/recover 维护的稀疏索引；
        # 展示读路径不再隐式 rebuild/write。
        j = EventJournal(root, sid)
        j.ensure_index()
        j.close()


class _ServiceHost:
    """`WorkspaceAssembler` 展示读方法的最小宿主（真方法、假 transport）。"""

    def __init__(self, sessions_dir: Path, sid: str,
                 attachment: Attachment,
                 page_events: int | None = None,
                 page_max_bytes: int | None = None) -> None:
        self.session_mgr = FileSessionStore(sessions_dir)
        self.session_id = sid
        self._attachment = attachment
        self._page_events = page_events
        self._page_max_bytes = page_max_bytes

    def _require_attachment(self, attachment_id: str, *,
                            write: bool = False) -> Attachment:
        if attachment_id != self._attachment.attachment_id:
            raise AssertionError(f"未知 attachment: {attachment_id}")
        return self._attachment

    def _display_journal(self):
        return WorkspaceAssembler._display_journal(self)

    def _display_window(self):
        from deeparche.core.event_window import DEFAULT_PAGE_LIMIT
        if self._page_events is None and self._page_max_bytes is None:
            return WorkspaceAssembler._display_window(self)
        kwargs = {}
        if self._page_events is not None:
            kwargs["page_events"] = self._page_events
        else:
            kwargs["page_events"] = DEFAULT_PAGE_LIMIT
        if self._page_max_bytes is not None:
            kwargs["page_max_bytes"] = self._page_max_bytes
        return TranscriptWindow(self._display_journal(),
                                max_cached_pages=2, **kwargs)

    def history_page(self, attachment_id: str, **kwargs):
        return WorkspaceAssembler.history_page(self, attachment_id, **kwargs)

    def session_snapshot(self, attachment_id: str):
        return WorkspaceAssembler.session_snapshot(self, attachment_id)

    def events_since(self, attachment_id: str, after_seq: int,
                     limit: int = EVENTS_SINCE_DEFAULT_LIMIT):
        return WorkspaceAssembler.events_since(
            self, attachment_id, after_seq, limit)

    def event_detail(self, attachment_id: str, event_id: str):
        return WorkspaceAssembler.event_detail(
            self, attachment_id, event_id)


def _service(root: Path, sid: str, *,
             page_events: int | None = None,
             page_max_bytes: int | None = None) -> tuple[_ServiceHost, str]:
    ref = SessionRef(str(root.parent), sid, 1)
    att = Attachment(attachment_id="att-1", session_ref=ref,
                     role="controller")
    return _ServiceHost(root, sid, att, page_events,
                        page_max_bytes), att.attachment_id


def test_window_tail_and_older_pages_no_load_events():
    """尾页 + 旧页按序拼接 == 全量；page 路径不调用 load_events。"""
    import deeparche.orch.event_journal as journal_mod
    root = _root()
    _make_session(root, complex_state=True)
    events, _half = load_events(root, "s1")
    full = _sig(DisplayProjector.project(events))

    original = journal_mod.load_events
    def _boom(*args, **kwargs):
        raise AssertionError("page 路径调用了 load_events")
    journal_mod.load_events = _boom
    try:
        window = TranscriptWindow(EventJournal(root, "s1"),
                                  page_events=6, max_cached_pages=2)
        tail = window.tail()
        pages = [tail]
        cursor = tail.before_cursor
        while cursor is not None:
            page = window.before(cursor)
            assert page is not None
            pages.append(page)
            cursor = page.before_cursor
        pages.reverse()
        out = [s for page in pages for s in _sig(page.records)]
        assert out == full, "分页拼接与全量不一致"
        assert window.cached_pages <= 2, window.cached_pages
        assert tail.after_cursor is None
        assert tail.view_epoch >= 1

        streamed = [s for page in window.iter_pages(4)
                    for s in _sig(page.records)]
        assert streamed == full, "iter_pages 与全量不一致"
    finally:
        journal_mod.load_events = original
    print("✅ 尾页/旧页无重漏；page 路径不调用 load_events；缓存有界")


def test_history_page_dto_and_after():
    """history_page DTO：尾页/before/after/非法参数；不改变 snapshot 语义。"""
    import deeparche.orch.event_journal as journal_mod
    root = _root()
    _make_session(root, complex_state=True)
    svc, aid = _service(root, "s1", page_max_bytes=1)

    original = journal_mod.load_events
    def _boom(*args, **kwargs):
        raise AssertionError("history_page 调用了 load_events")
    journal_mod.load_events = _boom
    try:
        tail = svc.history_page(aid, limit=4)
        assert isinstance(tail, HistoryPage)
        assert tail.session_ref.session_id == "s1"
        assert tail.records
        assert int(tail.cursor) > 0
        assert tail.before_cursor is not None
        assert tail.after_cursor is None
        assert isinstance(tail.view_epoch, int)

        older = svc.history_page(aid, cursor=tail.before_cursor, limit=4)
        assert older is not None and older.after_cursor is not None
        newer = svc.history_page(aid, cursor=older.cursor,
                                 direction="after", limit=4)
        assert newer is not None
        assert newer.records, "after 页为空"

        for call in (
            lambda: svc.history_page(aid, direction="sideways"),
            lambda: svc.history_page(aid, limit=0),
            lambda: svc.history_page(aid, limit=5000),
        ):
            try:
                call()
                raise AssertionError("非法 history_page 参数未拒绝")
            except ValueError:
                pass
    finally:
        journal_mod.load_events = original
    print("✅ history_page DTO：尾页/before/after/参数校验；未用 load_events")


def test_snapshot_tail_then_history_equals_full():
    """Phase 5a：snapshot.state.transcript 是尾页；拼接旧页 == 全量。"""
    import deeparche.orch.event_journal as journal_mod
    root = _root()
    _make_session(root, complex_state=True)
    events, _half = load_events(root, "s1")
    projected = DisplayProjector.project(events)
    full = _sig(projected)
    visible = [record for record in projected if record.visible]
    last_visible_id = visible[-1].event_id
    last_visible_seq = next(
        int(e["seq"]) for e in events if e["event_id"] == last_visible_id)
    svc, aid = _service(root, "s1", page_events=6, page_max_bytes=1)

    original = journal_mod.load_events

    def _boom(*args, **kwargs):
        raise AssertionError("session_snapshot/history_page 调用了 load_events")

    journal_mod.load_events = _boom
    try:
        snap = svc.session_snapshot(aid)
        assert not hasattr(snap, "version")
        assert snap.cursor == last_visible_seq, snap.cursor
        assert snap.latest_seq == int(events[-1]["seq"]), snap.latest_seq
        assert snap.has_more is True
        assert snap.before_cursor is not None
        hist_tail = svc.history_page(aid, limit=6)
        assert snap.view_epoch == hist_tail.view_epoch
        assert (hist_tail.before_cursor, hist_tail.has_more) == (
            snap.before_cursor, snap.has_more)
        tail = list(snap.state["transcript"])
        assert tail, "尾页不应为空"
        collected = list(tail)
        cursor = snap.before_cursor
        while cursor is not None:
            page = svc.history_page(aid, cursor=cursor, limit=6)
            collected = page.records + collected
            cursor = page.before_cursor
        assert _sig(collected) == full, "snapshot 尾页+history 拼接 != 全量"
        assert _sig(tail) != full, "尾页不应退化为全量"
    finally:
        journal_mod.load_events = original
    print("✅ snapshot 尾页 + history_page 拼接 == 全量；未用 load_events")


def _make_approval_overlay_session(root: Path, sid: str = "s8") -> dict:
    """approval 在 tool 批次中间 + 尾页 overlay（turn_meta/reclaim/revision）。"""
    ctx = ContextManager("SYS")
    journal = EventJournal(root, sid)
    ctx.attach_event_journal(journal)
    ctx.ensure_epoch("SYS", [])
    _pair(ctx, "u1", "a1")
    ctx.add_user("u2")
    u2 = ctx.turns[-1].event_id
    call = ctx.add_assistant(Turn(role="assistant", parts=[Part(
        type="tool_call", tool_call_id="tc1", tool_name="echo",
        tool_arguments={"x": 1})]))
    requested = ctx.append_control("sys_approval", {
        "request_id": "apr-page", "tool_name": "echo",
        "status": "requested", "args_hash": "c" * 64,
        "requester": "main", "reason": "x",
    }, critical=True)
    approved = ctx.append_control("sys_approval", {
        "request_id": "apr-page", "tool_name": "echo",
        "status": "approved", "decision": "approve", "decider": "user",
        "args_hash": "c" * 64, "requester": "main", "reason": "x",
    }, critical=True)
    ctx.add_tool_result("tc1", "echo", "r1")
    tail_assistant = ctx.add_assistant(Turn(role="assistant", parts=[
        Part(type="text", text="a2")]))
    ctx.append_control("sys_turn_meta", {
        "target_event_id": tail_assistant.event_id, "duration_ms": 9,
    }, critical=True)
    ctx.append_control("sys_reclaim", {
        "target_event_ids": [u2], "note": " [reclaimed]",
    }, critical=True)
    ctx.set_assistant_text("a2-revised")
    ctx.flush_event_journal()
    journal.close()
    events, _half = load_events(root, sid)
    tool_ids = [e["event_id"] for e in events
                if e["kind"] == "turn"
                and (e.get("payload") or {}).get("turn", {}).get(
                    "role") == "tool"]
    return {"events": events, "u2": u2, "call": call.event_id,
            "tool_ids": tool_ids, "requested": requested.event_id,
            "approved": approved.event_id,
            "tail_assistant": tail_assistant.event_id}


def test_page_size_one_two_complete_boundaries_and_equivalence():
    """page=1/2：尾页不空、approval 不拆 tool 批次、全量==分页、无重漏。"""
    root = _root()
    info = _make_approval_overlay_session(root)
    full = _sig(DisplayProjector.project(info["events"]))
    for size in (1, 2):
        window = TranscriptWindow(EventJournal(root, "s8"),
                                  page_events=size, max_cached_pages=2,
                                  page_max_bytes=1)
        tail = window.tail()
        assert tail.records, f"page={size} 尾页为空"
        tail_ids = {r.event_id for r in tail.records}
        assert info["u2"] in tail_ids, f"page={size} 尾页未吸收到完整回合"
        assert info["call"] in tail_ids, f"page={size} tool_call 不在尾页"
        assert set(info["tool_ids"]) <= tail_ids, (
            f"page={size} tool result 与 tool_call 拆页")
        assert info["requested"] in tail_ids and info["approved"] in tail_ids, (
            f"page={size} approval 拆页")
        assert info["tail_assistant"] in tail_ids
        assert tail.records[0].event_id == info["u2"], (
            f"page={size} 页起点不是完整回合")

        pages = [tail]
        cursor = tail.before_cursor
        while cursor is not None:
            page = window.before(cursor)
            assert page is not None, f"page={size} cursor={cursor} 无页"
            assert page.records, f"page={size} 出现空页 cursor={cursor}"
            pages.append(page)
            cursor = page.before_cursor
        pages.reverse()
        paged = [s for page in pages for s in _sig(page.records)]
        assert paged == full, f"page={size} 分页拼接与全量不一致（重/漏）"

        streamed = [s for page in window.iter_pages(size)
                    for s in _sig(page.records)]
        assert streamed == full, f"page={size} iter_pages 与全量不一致"
    print("✅ page=1/2：尾页完整、approval 不拆批次、全量==分页、无空页")


def test_display_window_uses_seq_map_not_get_event():
    """TranscriptWindow 目标解析用增量坐标映射；不逐 overlay 调 get_event。"""
    root = _root()
    _make_session(root, "s1", complex_state=True)

    class _CountingJournal:
        def __init__(self, inner):
            self._inner = inner
            self.get_event_calls = 0

        def get_event(self, event_id):
            self.get_event_calls += 1
            return self._inner.get_event(event_id)

        def __getattr__(self, name):
            return getattr(self._inner, name)

    journal = _CountingJournal(EventJournal(root, "s1"))
    window = TranscriptWindow(journal, page_events=2, max_cached_pages=2)
    tail = window.tail()
    assert tail.records
    cursor = tail.before_cursor
    while cursor is not None:
        page = window.before(cursor)
        assert page is not None
        cursor = page.before_cursor
    assert journal.get_event_calls == 0, (
        f"展示页逐目标 get_event: {journal.get_event_calls}")
    print("✅ TranscriptWindow 目标解析不调用 get_event（坐标映射）")


def test_events_since_cursor_truncated_window():
    """Phase 5a：events_since 只读 (after_seq, after_seq+limit]，无 load_events。"""
    import deeparche.orch.event_journal as journal_mod
    root = _root()
    _write_events(root, "s3", range(5, 13))
    svc, aid = _service(root, "s3")

    original = journal_mod.load_events

    def _boom(*args, **kwargs):
        raise AssertionError("events_since 调用了 load_events")

    journal_mod.load_events = _boom
    try:
        first = svc.events_since(aid, 0, limit=3)
        assert [e.seq for e in first.events] == [5, 6, 7], first.events
        assert first.next_cursor == 7
        assert first.has_more is True
        assert first.truncated is True and first.snapshot_required is True
        assert all(e.session_ref.session_id == "s3" for e in first.events)
        assert all(e.payload.get("turn") for e in first.events)

        no_trunc = svc.events_since(aid, 4, limit=3)
        assert no_trunc.truncated is False, "after_seq == earliest-1 不截断"
        assert [e.seq for e in no_trunc.events] == [5, 6, 7]

        middle = svc.events_since(aid, first.next_cursor, limit=3)
        assert [e.seq for e in middle.events] == [8, 9, 10]
        assert middle.has_more is True and middle.truncated is False

        last = svc.events_since(aid, 10, limit=5)
        assert [e.seq for e in last.events] == [11, 12]
        assert last.has_more is False
        assert last.next_cursor == 12 and last.truncated is False

        empty = svc.events_since(aid, 12, limit=5)
        assert empty.events == []
        assert empty.next_cursor == 12 and empty.has_more is False

        for call in (
            lambda: svc.events_since(aid, -1, limit=1),
            lambda: svc.events_since(aid, 0, limit=0),
            lambda: svc.events_since(aid, 0, limit=2001),
        ):
            try:
                call()
                raise AssertionError("非法 events_since 参数未拒绝")
            except ValueError:
                pass
    finally:
        journal_mod.load_events = original

    _write_events(root, "s4", range(1, 1206))
    svc4, aid4 = _service(root, "s4")
    big = svc4.events_since(aid4, 0, limit=2000)
    assert len(big.events) == 1205 and big.has_more is False
    assert big.truncated is False

    _write_events(root, "s6", range(1, 4), name="events.jsonl.1")
    _write_events(root, "s6", range(4, 7))
    svc6, aid6 = _service(root, "s6")
    seg = svc6.events_since(aid6, 0, limit=2)
    assert [e.seq for e in seg.events] == [1, 2] and seg.has_more is True
    rest = svc6.events_since(aid6, seg.next_cursor, limit=10)
    assert [e.seq for e in rest.events] == [3, 4, 5, 6]
    assert rest.has_more is False and rest.truncated is False
    print("✅ events_since 游标/has_more/truncated/limit=2000/跨段；"
          "未用 load_events")


def test_snapshot_empty_session():
    """Phase 5a：空会话 snapshot/events_since 明确空页（cursor=0）。"""
    root = _root()
    (root / "s5").mkdir(parents=True, exist_ok=True)
    svc, aid = _service(root, "s5")
    snap = svc.session_snapshot(aid)
    assert snap.cursor == 0 and snap.before_cursor is None
    assert snap.has_more is False and snap.state["transcript"] == []
    batch = svc.events_since(aid, 0)
    assert batch.events == [] and batch.next_cursor == 0
    assert batch.has_more is False and batch.truncated is False
    print("✅ 空会话 snapshot/events_since 空页且 cursor=0")


def test_cli_page_render_matches_flat():
    """CLI `_render_history` 页流渲染 == 扁平 messages 渲染。"""
    from deeparche.product.cli.banner import _render_history
    from deeparche.product.cli.renderer import DisplayRenderer

    root = _root()
    _make_session(root, complex_state=True)
    events, _half = load_events(root, "s1")
    flat = to_messages(DisplayProjector.project(events))
    window = TranscriptWindow(EventJournal(root, "s1"),
                              page_events=5, max_cached_pages=2)

    flat_buf = io.StringIO()
    with contextlib.redirect_stdout(flat_buf):
        _render_history(flat, DisplayRenderer())
    page_buf = io.StringIO()
    with contextlib.redirect_stdout(page_buf):
        _render_history(window.iter_pages(5), DisplayRenderer())
    assert page_buf.getvalue() == flat_buf.getvalue(), (
        page_buf.getvalue()[:500], flat_buf.getvalue()[:500])
    assert "u1" in page_buf.getvalue() or "a1" in page_buf.getvalue()
    print("✅ CLI 页流渲染与扁平 messages 输出一致")


def test_display_paths_do_not_use_full_projection():
    """产品展示路径（snapshot/history_page）不得调用全量 DisplayProjector.project。"""
    root = _root()
    _make_session(root, complex_state=True)
    svc, aid = _service(root, "s1", page_events=6, page_max_bytes=1)
    original = DisplayProjector.project

    def _no_full(*_args, **_kwargs):
        raise AssertionError("产品展示路径调用了全量 DisplayProjector.project")

    DisplayProjector.project = _no_full
    try:
        snap = svc.session_snapshot(aid)
        assert snap.state["transcript"], "snapshot 尾页不应为空"
        assert snap.before_cursor is not None
        tail = svc.history_page(aid, limit=4)
        assert tail.records, "history_page 尾页不应为空"
        older = svc.history_page(aid, cursor=tail.before_cursor, limit=4)
        assert older is not None and older.records, "旧页读取失败"
    finally:
        DisplayProjector.project = original
    print("✅ snapshot/history_page 不调用全量 project（当前页协议）")


def test_history_page_streams_without_full_messages():
    """A3：history_page/iter_pages 读路径不构造全量 messages。"""
    root = _root()
    _make_session(root, complex_state=True)
    original = EventJournal.ensure_index

    def _no_write(self, *args, **kwargs):
        raise AssertionError("history_page 展示读不得写 index")

    EventJournal.ensure_index = _no_write
    try:
        journal = EventJournal(root, "s1", read_only=True)
        pages = list(TranscriptWindow(journal).iter_pages())
    finally:
        EventJournal.ensure_index = original
    assert pages, "history_page 页流不应为空"
    assert sum(len(page.records) for page in pages) > 0
    assert all(hasattr(page, "records") for page in pages)
    print("✅ history_page：页流读取，不构造全量 messages")


def test_display_reads_are_read_only_and_index_fail_visible():
    """A2：展示读不调用 ensure_index/写盘；索引缺失 fail-visible。"""
    from deeparche.core.event_window import EventIndexCorrupt
    from deeparche.orch import event_journal as ej

    root = _root()
    _make_session(root)
    svc, aid = _service(root, "s1")

    original = ej.EventJournal.ensure_index

    def _no_index_write(self, *args, **kwargs):
        raise AssertionError("展示读路径不得调用 ensure_index/写 index")

    ej.EventJournal.ensure_index = _no_index_write
    try:
        snap = svc.session_snapshot(aid)
        assert not hasattr(snap, "version")
        assert snap.state["transcript"]
        page = svc.history_page(aid, limit=4)
        assert page.records
        svc.events_since(aid, 0, limit=4)
    finally:
        ej.EventJournal.ensure_index = original

    # index 缺失：不自动 rebuild，读失败可见；失败后仍不得创建 index。
    idx = root / "s1" / "events.jsonl.index"
    assert idx.is_file()
    idx.unlink()
    svc2, aid2 = _service(root, "s1")
    try:
        svc2.session_snapshot(aid2)
    except EventIndexCorrupt:
        pass
    else:
        raise AssertionError("缺失 index 的展示读必须 fail-visible")
    assert not idx.exists(), "展示读失败不得写回 index"

    # 缺失会话目录：展示读也不得 mkdir/写盘；空快照不是错误，但目录不能出现。
    svc3, aid3 = _service(root, "missing")
    empty = svc3.session_snapshot(aid3)
    assert empty.state["transcript"] == []
    assert not (root / "missing").exists(), "展示读不得创建空会话目录"
    print("✅ 展示读只读；缺失 index fail-visible；缺失会话不写盘")


def test_history_page_missing_attachment():
    """history_page 必须经过 attachment 门禁（未知 id 拒绝）。"""
    root = _root()
    _make_session(root)
    svc, _aid = _service(root, "s1")
    try:
        svc.history_page("missing")
    except AssertionError:
        pass
    except Exception as exc:  # noqa: BLE001 —— 真实 API 抛 AttachmentError
        assert "attachment" in str(exc).lower(), exc
    else:
        raise AssertionError("未知 attachment 未被拒绝")
    print("✅ history_page attachment 门禁")


def test_transcript_window_rejects_invalid_page_or_cache():
    """TranscriptWindow：非法页大小/缓存页数 fail-visible；无静默夹取。"""
    from deeparche.product.orch.transcript_view import (
        DEFAULT_EVENT_PAGE_CACHE_PAGES, MAX_EVENT_PAGE_CACHE_PAGES)

    root = _root()
    _make_session(root, "s1")
    journal = EventJournal(root, "s1")

    window = TranscriptWindow(journal)
    assert window._page_events == 100, window._page_events
    assert window._max_cached_pages == DEFAULT_EVENT_PAGE_CACHE_PAGES
    assert MAX_EVENT_PAGE_CACHE_PAGES == 16

    for bad in (0, -1, 1001):
        try:
            TranscriptWindow(journal, page_events=bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"非法 page_events 未拒绝: {bad!r}")
    for bad in (0, -1, 17, "3", 2.5, True):
        try:
            TranscriptWindow(journal, max_cached_pages=bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"非法 max_cached_pages 未拒绝: {bad!r}")
    print("✅ TranscriptWindow 非法页大小/缓存页数 fail-visible（无夹取）")


def test_events_since_defaults_are_api_constants_not_display():
    """events_since 默认 500 / 上限 2000 是 API 常量，不读 [display]。"""
    assert EVENTS_SINCE_DEFAULT_LIMIT == 500
    assert EVENTS_SINCE_MAX_LIMIT == 2000

    root = _root()
    _write_events(root, "s7", range(1, 506))
    svc, aid = _service(root, "s7", page_events=7)
    batch = svc.events_since(aid, 0)
    assert len(batch.events) == EVENTS_SINCE_DEFAULT_LIMIT, len(batch.events)
    assert batch.has_more is True
    assert batch.next_cursor == EVENTS_SINCE_DEFAULT_LIMIT
    try:
        svc.events_since(aid, 0, limit=EVENTS_SINCE_MAX_LIMIT + 1)
    except ValueError:
        pass
    else:
        raise AssertionError("events_since 超上限未拒绝")
    print("✅ events_since 默认 500 / 上限 2000（API 常量，不读 display）")


def test_snapshot_read_identity_and_history_consistency():
    """Snapshot view_epoch/latest_seq 与 HistoryPage/空会话语义一致。"""
    root = _root()
    _make_session(root, "s1", complex_state=True)
    events, _half = load_events(root, "s1")
    latest = int(events[-1]["seq"])
    projected = DisplayProjector.project(events)
    last_visible = [record for record in projected if record.visible][-1]
    last_visible_seq = next(
        int(e["seq"]) for e in events
        if e["event_id"] == last_visible.event_id)
    svc, aid = _service(root, "s1", page_events=5, page_max_bytes=1)
    snap = svc.session_snapshot(aid)
    tail = svc.history_page(aid, limit=5)
    assert isinstance(snap.view_epoch, int) and snap.view_epoch >= 1
    assert snap.view_epoch == tail.view_epoch
    assert snap.latest_seq == latest
    assert snap.cursor == last_visible_seq, snap.cursor
    assert (snap.before_cursor, snap.has_more) == (
        tail.before_cursor, tail.has_more)
    older = svc.history_page(aid, cursor=snap.before_cursor, limit=5)
    assert older is not None and older.view_epoch == snap.view_epoch
    assert older.after_cursor is not None
    newer = svc.history_page(aid, cursor=older.cursor, direction="after",
                             limit=5)
    assert newer is not None and newer.records
    assert newer.view_epoch == snap.view_epoch

    (root / "empty").mkdir(parents=True, exist_ok=True)
    svc0, aid0 = _service(root, "empty")
    snap0 = svc0.session_snapshot(aid0)
    hist0 = svc0.history_page(aid0, limit=5)
    assert snap0.cursor == hist0.cursor == 0
    assert snap0.latest_seq == 0
    assert snap0.view_epoch == hist0.view_epoch == 0
    assert snap0.before_cursor is None and snap0.has_more is False
    print("✅ Snapshot view_epoch/latest_seq 与 HistoryPage/空会话语义一致")


class _GuardedDisplayJournal:
    """放行控制事件+批量 seq 读取；全量 iter_events/逐目标 get_event 失败。"""

    def __init__(self, inner) -> None:
        self._inner = inner
        self.kinds_calls = 0
        self.base_kinds_calls = 0
        self.operation_kinds_calls = 0
        self.seq_calls = 0
        self.latest_override: int | None = None

    def iter_events(self, *args, **kwargs):
        raise AssertionError("展示基线不得调用全量 iter_events")

    def get_event(self, *args, **kwargs):
        raise AssertionError("展示目标解析不得逐目标 get_event")

    def iter_events_by_kinds(self, kinds, **kwargs):
        self.kinds_calls += 1
        wanted = {str(k) for k in (kinds or ())}
        # T6：sys_internal 压缩生命周期投影是独立只读扫描（不是页基线）。
        if "sys_internal" in wanted:
            self.operation_kinds_calls += 1
        else:
            self.base_kinds_calls += 1
        return self._inner.iter_events_by_kinds(kinds, **kwargs)

    def seqs_by_ids(self, event_ids):
        self.seq_calls += 1
        return self._inner.seqs_by_ids(event_ids)

    def latest_seq(self):
        if self.latest_override is not None:
            return self.latest_override
        return self._inner.latest_seq()

    def __getattr__(self, name):
        return getattr(self._inner, name)


def _base_sig(base) -> tuple:
    return (base.view_epoch, base.cut_seq, base.cut_at_seq,
            base.last_reset_seq, base.order_by_id, base.overlays,
            base.last_seq)


def test_refresh_base_indexed_controls_and_incremental():
    """首次/增量 base 只读控制事件+批量 seq；不调用 iter_events；last_seq 覆盖尾部。"""
    from deeparche.core.context import ConversationEvent

    root = _root()
    ctx = ContextManager("SYS")
    journal = EventJournal(root, "s1")
    ctx.attach_event_journal(journal)
    ctx.ensure_epoch("SYS", [])
    u1 = ctx.add_user("u1").event_id
    ctx.add_assistant(Turn(role="assistant", parts=[
        Part(type="text", text="a1")]))
    ctx.apply_revert(u1)
    u2 = ctx.add_user("u2").event_id
    ctx.add_assistant(Turn(role="assistant", parts=[
        Part(type="text", text="a2")]))
    ctx.append_control("sys_revert", {"target_event_id": u2}, critical=True)
    ctx.add_user("u3")
    ctx.add_assistant(Turn(role="assistant", parts=[
        Part(type="text", text="a3")]))
    ctx.reset_with_turns([])
    u4 = ctx.add_user("u4").event_id
    ctx.add_assistant(Turn(role="assistant", parts=[
        Part(type="text", text="a4")]))
    ctx.append_control("sys_reclaim", {
        "target_event_ids": [u4], "note": " [reclaimed]",
    }, critical=True)
    ctx.append_control("sys_turn_meta", {
        "target_event_id": u4, "duration_ms": 5,
    }, critical=True)
    ctx.set_assistant_text("a4-revised")
    ctx.apply_compaction({
        "summary": "SUM", "source": "model", "index": 1,
        "tail_start_id": u4, "pinned_ids": [], "prefix_ids": [],
    })
    ctx.add_user("u5")
    last_assistant = ctx.add_assistant(Turn(role="assistant", parts=[
        Part(type="text", text="a5")]))
    ctx.flush_event_journal()
    journal.close()

    events, _half = load_events(root, "s1")
    assert events[-1]["kind"] == "turn", events[-1]["kind"]
    latest = int(events[-1]["seq"])
    full_base = DisplayProjector.extend_page_base(
        DisplayProjector.empty_page_base(), events)

    inner = EventJournal(root, "s1", read_only=True)
    guarded = _GuardedDisplayJournal(inner)
    original_iter = EventJournal.iter_events

    def _forbidden_iter(self, *args, **kwargs):
        raise AssertionError("snapshot/history 首次 base 不得调用全量 iter_events")

    EventJournal.iter_events = _forbidden_iter
    try:
        window = TranscriptWindow(guarded, page_events=4, max_cached_pages=2)
        base = window.base
        assert _base_sig(base) == _base_sig(full_base), (
            _base_sig(base), _base_sig(full_base))
        assert base.last_seq == latest, (base.last_seq, latest)
        assert guarded.base_kinds_calls == 1, guarded.kinds_calls
        assert guarded.seq_calls >= 1, guarded.seq_calls
        tail = window.tail()
        assert tail.records, "尾页不应为空"
        assert tail.records[-1].event_id == last_assistant.event_id

        guarded.latest_override = 1
        try:
            window.base
        except ValueError as exc:
            assert "回退" in str(exc), exc
        else:
            raise AssertionError("seq 回退未 fail-visible")
        guarded.latest_override = None

        incremental = [
            {"event_id": "evt-inc-1", "seq": latest + 1, "kind": "turn",
             "payload": {"turn": {
                 "role": "user", "event_id": "evt-inc-1",
                 "parts": [{"type": "text", "text": "u6"}]}},
             "ts": "t"},
            {"event_id": "evt-inc-2", "seq": latest + 2,
             "kind": "sys_turn_meta",
             "payload": {"target_event_id": "evt-inc-1",
                         "duration_ms": 9}, "ts": "t"},
            {"event_id": "evt-inc-3", "seq": latest + 3, "kind": "turn",
             "payload": {"turn": {
                 "role": "assistant", "event_id": "evt-inc-3",
                 "parts": [{"type": "text", "text": "a6"}]}},
             "ts": "t"},
        ]
        inc_journal = EventJournal(root, "s1")
        inc_journal.append_many(
            [ConversationEvent.from_dict(ev) for ev in incremental],
            critical=True)
        inc_journal.close()

        after = window.base
        full_after = DisplayProjector.extend_page_base(
            DisplayProjector.empty_page_base(), events + incremental)
        assert _base_sig(after) == _base_sig(full_after), (
            _base_sig(after), _base_sig(full_after))
        assert after.last_seq == latest + 3, after.last_seq
        assert guarded.base_kinds_calls == 2, guarded.kinds_calls
        assert guarded.operation_kinds_calls >= 1, guarded.kinds_calls
        assert guarded.seq_calls >= 2, guarded.seq_calls
        tail2 = window.tail()
        assert tail2.records and tail2.records[-1].event_id == "evt-inc-3"
    finally:
        EventJournal.iter_events = original_iter
        inner.close()
    print("✅ base 仅索引控制事件+批量 seq；尾部非控制推 last_seq；增量/回退语义不变")


def test_snapshot_history_expose_tool_timings():
    """PLAN-000401：snapshot.state / history_page 暴露同源 tool_timings。"""
    root = _root()
    ctx = ContextManager("SYS")
    journal = EventJournal(root, "s1")
    ctx.attach_event_journal(journal)
    ctx.ensure_epoch("SYS", [])
    ctx.add_user("u")
    ctx.add_assistant(Turn(role="assistant", parts=[Part(
        type="tool_call", tool_call_id="c1", tool_name="echo",
        tool_arguments={})]))
    ctx.append_control("sys_tool_timing", {
        "call_id": "c1", "tool_name": "echo",
        "duration_ms": 21, "read_only": True,
    }, critical=False)
    ctx.add_tool_result("c1", "echo", "r")
    ctx.flush_event_journal()
    journal.close()

    expected = [{"call_id": "c1", "tool_name": "echo",
                 "duration_ms": 21, "read_only": True}]

    svc, aid = _service(root, "s1", page_events=20)
    snap = svc.session_snapshot(aid)
    assert snap.state["tool_timings"] == expected, snap.state
    page = svc.history_page(aid, limit=20)
    assert page.tool_timings == expected, page.tool_timings

    # 重启回放：同一 EventLog 重新打开（只读）仍暴露同一投影。
    svc2, aid2 = _service(root, "s1", page_events=20)
    assert svc2.session_snapshot(aid2).state["tool_timings"] == expected
    assert svc2.history_page(aid2, limit=20).tool_timings == expected
    print("✅ snapshot.state.tool_timings / history_page.tool_timings 同源")


def test_display_projection_complete_fields_and_media_refs():
    """完整展示投影：语义字段不裁切；media 以引用代替内联 base64。"""
    from deeparche.orch.transcript import TranscriptRecord
    from deeparche.product.orch.transcript_view import (
        DISPLAY_FIELD_MAX_BYTES, MEDIA_REF_RETRIEVAL, display_record)
    assert DISPLAY_FIELD_MAX_BYTES == 4 * 1024 * 1024
    over = "O" * (32 * 1024)
    multi = "中" * (32 * 1024)
    small = "keep-me"
    media_b64 = "M" * (32 * 1024)
    payload = {
        "text": small,
        "turn": {
            "role": "assistant", "event_id": "e1",
            "parts": [
                {"type": "text", "text": over},
                {"type": "text", "text": multi},
                {"type": "reasoning", "text": small},
                {"type": "tool_call", "tool_call_id": "c1",
                 "tool_name": "fake_write",
                 "tool_arguments": {
                     "path": small, "content": over, "command": over,
                     "diff": over, "before": over, "after": over,
                     "patch": over,
                     "nested": [{"value": over}, {"value": small}],
                     "count": 7, "flag": True,
                 }},
                {"type": "tool_result", "tool_call_id": "c1",
                 "tool_name": "fake_write",
                 "tool_result": over, "error_code": "E_X"},
                {"type": "media", "media_base64": media_b64,
                 "media_url": "data:image/png;base64,AAAA",
                 "media_path": "/tmp/x.png", "mime_type": "image/png"},
                {"type": "media", "media_url": "https://example/x.png",
                 "mime_type": "image/png"},
            ],
            "metadata": {"note": over},
        },
        "compaction": {"index": 1, "source": "model", "summary": over},
        "meta": {"duration_ms": 5},
    }
    rec = TranscriptRecord(
        event_id="e1", ts="t1", kind="turn", role="assistant",
        payload=payload)
    out = display_record(rec)
    assert "truncated" not in out
    assert "truncated_fields" not in out
    parts = out["payload"]["turn"]["parts"]
    assert parts[0]["text"] == over
    assert parts[1]["text"] == multi
    assert parts[2]["text"] == small
    args = parts[3]["tool_arguments"]
    assert args["content"] == over and args["patch"] == over
    assert args["path"] == small and args["count"] == 7 and args["flag"] is True
    assert args["nested"][0]["value"] == over
    assert args["nested"][1]["value"] == small
    assert parts[4]["tool_result"] == over
    assert parts[4]["error_code"] == "E_X"
    assert out["payload"]["compaction"]["summary"] == over
    assert out["payload"]["turn"]["metadata"]["note"] == over
    # media_base64 + data URL → media_ref；http(s) URL 原样保留。
    media = parts[5]
    assert "media_base64" not in media and "media_url" not in media
    assert media["media_path"] == "/tmp/x.png"
    assert media["media_ref"] == {
        "event_id": "e1", "part_index": 5, "kind": "media",
        "media_type": "image", "mime_type": "image/png",
        "retrieval": MEDIA_REF_RETRIEVAL,
    }
    remote = parts[6]
    assert remote["media_url"] == "https://example/x.png"
    assert "media_ref" not in remote
    encoded = json.dumps(out, ensure_ascii=False)
    assert media_b64 not in encoded
    assert "data:image/png;base64,AAAA" not in encoded
    assert over in encoded and multi in encoded
    # 普通小记录逐项一致（不附加任何裁切标记）。
    small_rec = display_record(TranscriptRecord(
        event_id="e3", ts="t3", kind="turn", role="user",
        payload={"turn": {"role": "user", "parts": [
            {"type": "text", "text": small}]}}))
    assert small_rec == TranscriptRecord(
        event_id="e3", ts="t3", kind="turn", role="user",
        payload={"turn": {"role": "user", "parts": [
            {"type": "text", "text": small}]}}).to_dict()
    notice = display_record(TranscriptRecord(
        event_id="e2", ts="t2", kind="notice", role="user",
        payload={"text": over, "notice_kind": "system"}))
    assert notice["payload"]["text"] == over
    assert "truncated" not in notice
    print("✅ 完整投影：字段不裁切；media_ref 不内联 base64/data URL")


def test_snapshot_history_show_complete_and_event_detail():
    """snapshot/history/show 同用完整投影；event.detail 完整原始事件。"""
    from deeparche.core.event_window import EventNotFoundError
    from deeparche.product.orch.session_service import SessionService
    from deeparche.tests._test_bootstrap import scoped_user_config
    from deeparche.tests.support.context_fixture import (
        write_large_payload_session)

    root = _root()
    store = FileSessionStore(root)
    info = write_large_payload_session(store, "sbig")
    raw_events, _ = load_events(root, "sbig")
    raw_by_id = {ev["event_id"]: ev for ev in raw_events}
    event_ids = info["event_ids"]
    raw = info["raw"]
    sess_dir = root / "sbig"

    def _files_digest() -> dict[str, str]:
        import hashlib
        out = {}
        for path in sorted(sess_dir.rglob("*")):
            if path.is_file():
                rel = str(path.relative_to(sess_dir)).replace("\\", "/")
                out[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
        return out

    before_digest = _files_digest()
    host, aid = _service(root, "sbig", page_events=50)
    with scoped_user_config(prefix="hist_bounded_"):
        snap = host.session_snapshot(aid)
        hist = host.history_page(aid, limit=50)
        shown = SessionService(store, work_dir=str(root.parent)).show(
            "sbig", limit=50)
    assert not shown.error, shown
    records = snap.state["transcript"]
    assert records == hist.records == [dict(r) for r in shown.records]
    assert len(records) == 7
    by_id = {r["event_id"]: r for r in records}
    for rec in records:
        assert "truncated" not in rec and "truncated_fields" not in rec
    # 普通小内容逐项不变。
    small = by_id[event_ids["small_user"]]
    assert small["payload"]["turn"]["parts"][0]["text"] == "small-user-text"
    # 工具调用记录：多键/嵌套 list 完整返回，短键保持。
    call_parts = by_id[event_ids["tool_call"]]["payload"]["turn"]["parts"]
    call_args = call_parts[1]["tool_arguments"]
    assert call_parts[0]["text"] == raw["big_reason"]
    assert call_parts[2]["text"] == raw["big_text"]
    assert call_args["content"] == raw["big_arg"]
    assert call_args["diff"] == raw["big_arg"]
    assert call_args["nested"]["files"][0]["patch"] == raw["big_arg"]
    assert call_args["path"] == "src/small.py"
    assert call_args["command"] == "echo small"
    assert call_args["nested"]["files"][0]["before"] == "small-before"
    assert call_args["nested"]["files"][0]["after"] == "small-after"
    # 工具结果/控制/压缩摘要完整。
    assert by_id[event_ids["tool_result"]]["payload"]["turn"]["parts"][0][
        "tool_result"] == raw["big_result"]
    assert by_id[event_ids["command"]]["payload"]["text"] == raw["big_cmd"]
    assert by_id[event_ids["notice"]]["payload"]["text"] == raw["big_notice"]
    compact = by_id[event_ids["compaction"]]
    assert compact["payload"]["compaction"]["summary"] == raw["big_summary"]
    assert compact["payload"]["turn"]["parts"][0]["text"] == raw["big_summary"]
    # media：不内联大 base64，返回 event.detail 引用。
    media = by_id[event_ids["media"]]["payload"]["turn"]["parts"][0]
    assert "media_base64" not in media
    assert media["media_ref"]["event_id"] == event_ids["media"]
    assert media["media_ref"]["part_index"] == 0
    assert media["media_ref"]["retrieval"] == "event.detail"
    encoded = json.dumps(records, ensure_ascii=False)
    assert raw["big_text"] in encoded
    assert raw["big_result"] in encoded
    assert raw["big_arg"] in encoded
    assert raw["big_summary"] in encoded
    assert raw["big_media"] not in encoded
    # event.since 保持完整原始 payload。
    batch = host.events_since(aid, 0, limit=100)
    assert len(batch.events) == len(raw_events)
    since_by_id = {e.event_id: e for e in batch.events}
    since_tool = since_by_id[event_ids["tool_result"]]
    assert since_tool.payload["turn"]["parts"][0]["tool_result"] == (
        raw["big_result"])
    # event.detail：与真源逐值一致（全字段、不裁剪）。逐事件验证。
    for eid, raw_ev in raw_by_id.items():
        detail = host.event_detail(aid, eid)
        assert detail.event_id == eid
        assert detail.seq == int(raw_ev["seq"])
        assert detail.kind == raw_ev["kind"]
        assert detail.ts == raw_ev["ts"]
        assert detail.payload == raw_ev["payload"], eid
        assert detail.payload == since_by_id[eid].payload, eid
    detailed = host.event_detail(aid, event_ids["tool_result"])
    assert detailed.payload["turn"]["parts"][0]["tool_result"] == (
        raw["big_result"])
    assert detailed.payload == since_tool.payload
    media_detail = host.event_detail(aid, event_ids["media"])
    assert media_detail.payload["turn"]["parts"][0]["media_base64"] == (
        raw["big_media"])
    # 不存在/非法 event_id → EventNotFoundError（fail-visible）。
    for bad in ("evt-missing", "", "   ", None, 123):
        try:
            host.event_detail(aid, bad)
        except EventNotFoundError:
            pass
        else:
            raise AssertionError(f"非法 event_id 未 fail-visible: {bad!r}")
    # 不重放全历史：event_detail 只调用 get_event（其它读全失败）。
    real_journal = EventJournal(root, "sbig", read_only=True)

    class _SingleEventGuard:
        def __init__(self, inner):
            self._inner = inner
            self.get_calls = 0
            self.forbidden = []

        def get_event(self, event_id):
            self.get_calls += 1
            return self._inner.get_event(event_id)

        def iter_events(self, *a, **k):
            self.forbidden.append("iter_events")
            raise AssertionError("event.detail 不得重放全历史")

        def iter_events_by_kinds(self, *a, **k):
            self.forbidden.append("iter_events_by_kinds")
            raise AssertionError("event.detail 不得全量扫描")

        def page_before(self, *a, **k):
            self.forbidden.append("page_before")
            raise AssertionError("event.detail 不得分页重放")

        def page_after(self, *a, **k):
            self.forbidden.append("page_after")
            raise AssertionError("event.detail 不得分页重放")

        def seqs_by_ids(self, *a, **k):
            self.forbidden.append("seqs_by_ids")
            raise AssertionError("event.detail 只读单事件")

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def close(self):
            self._inner.close()

    guard = _SingleEventGuard(real_journal)
    orig_display_journal = host._display_journal
    host._display_journal = lambda: guard
    try:
        one = host.event_detail(aid, event_ids["tool_result"])
        assert guard.get_calls == 1 and not guard.forbidden
        assert one.payload == detailed.payload
    finally:
        guard.close()
        host._display_journal = orig_display_journal
        cached = getattr(host, "_display_journal_obj", None)
        if cached is not None:
            cached.close()
    # 存储只读：事件文件/索引字节哈希不变，无新增/删除文件。
    assert _files_digest() == before_digest
    raw_after, _ = load_events(root, "sbig")
    assert len(raw_after) == len(raw_events)
    print("✅ snapshot/history/show 同用完整投影；event.detail 完整原始事件"
          "/错误语义/端口单源/不写盘")


if __name__ == "__main__":
    setup_stdout()
    tests = [
        test_window_tail_and_older_pages_no_load_events,
        test_history_page_dto_and_after,
        test_snapshot_tail_then_history_equals_full,
        test_page_size_one_two_complete_boundaries_and_equivalence,
        test_display_window_uses_seq_map_not_get_event,
        test_events_since_cursor_truncated_window,
        test_snapshot_empty_session,
        test_cli_page_render_matches_flat,
        test_history_page_streams_without_full_messages,
        test_display_reads_are_read_only_and_index_fail_visible,
        test_display_paths_do_not_use_full_projection,
        test_history_page_missing_attachment,
        test_transcript_window_rejects_invalid_page_or_cache,
        test_events_since_defaults_are_api_constants_not_display,
        test_snapshot_history_expose_tool_timings,
        test_snapshot_read_identity_and_history_consistency,
        test_refresh_base_indexed_controls_and_incremental,
        test_display_projection_complete_fields_and_media_refs,
        test_snapshot_history_show_complete_and_event_detail,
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
        print(f"\n历史页 API: {len(tests) - failed}/{len(tests)} 通过，"
              f"{failed} 失败")
        sys.exit(1)
    print(f"\n历史页 API 全部通过 ✅（{len(tests)} 项）")
