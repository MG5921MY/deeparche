#!/usr/bin/env python3
"""Phase 0/1：EventPage 契约 + EventJournal 分页/稀疏索引。"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent))
sys.path.insert(0, str(Path(__file__).parent))

from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401
from deeparche.core.event_window import (  # noqa: E402
    DEFAULT_PAGE_LIMIT, EventCursor, EventIndexCorrupt, EventNotFoundError,
    EventPage, EventWindowError, validate_page_limit, WindowCheckpoint)
from deeparche.orch import event_journal as ej  # noqa: E402
from deeparche.orch.event_journal import (  # noqa: E402
    EventJournal, EventLogCorrupt, INDEX_NAME)


def _event(seq: int, kind: str = "turn") -> dict:
    return {"event_id": f"e{seq}", "seq": seq, "kind": kind,
            "payload": {"turn": {"role": "user", "parts": []}},
            "ts": "t"}


def _write(session: Path, name: str, events: list[dict]) -> None:
    session.mkdir(parents=True, exist_ok=True)
    (session / name).write_text(
        "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in events),
        encoding="utf-8")


def _journal(root: Path) -> EventJournal:
    return EventJournal(root, "s")


def test_contract_is_pure_and_validates():
    src = (Path(__file__).parent.parent / "core" / "event_window.py").read_text(
        encoding="utf-8")
    assert "from deeparche.orch" not in src
    assert "from deeparche.product" not in src
    assert "open(" not in src and "Path(" not in src
    assert EventCursor(3).seq == 3
    for bad in (-1, "x"):
        try:
            EventCursor(bad)  # type: ignore[arg-type]
            raise AssertionError("非法 seq 应失败")
        except EventWindowError:
            pass
    try:
        EventCursor(1, "sideways")  # type: ignore[arg-type]
        raise AssertionError("非法方向应失败")
    except EventWindowError:
        pass
    assert validate_page_limit(DEFAULT_PAGE_LIMIT) == DEFAULT_PAGE_LIMIT
    for bad in (0, -1, 99999):
        try:
            validate_page_limit(bad)
            raise AssertionError("非法 limit 应失败")
        except EventWindowError:
            pass
    cp = WindowCheckpoint("w", 1, 2, "e2", "e2", "test")
    assert cp.through_seq == 2
    print("✅ EventPage 契约纯数据/校验")


def test_cross_segment_pages_and_empty():
    with tempfile.TemporaryDirectory(prefix="evtpage_") as td:
        root = Path(td)
        s = root / "s"
        _write(s, "events.jsonl.1", [_event(i) for i in (1, 2, 3)])
        _write(s, "events.jsonl", [_event(i) for i in (4, 5, 6)])
        j = _journal(root)
        j.rebuild_index()
        before = j.page_before(5, 2)
        assert [e["seq"] for e in before.events] == [3, 4], before
        assert before.start_seq == 3 and before.end_seq == 4
        assert before.has_before is True and before.has_after is True
        after = j.page_after(3, 2)
        assert [e["seq"] for e in after.events] == [4, 5], after
        assert after.has_before is True and after.has_after is True
        assert [e["seq"] for e in j.page_after(5, 9).events] == [6]
        assert j.page_before(1, 9).events == ()
        assert j.page_after(6, 9).events == ()
        empty = EventJournal(root, "missing")
        assert empty.page_before(1, 2).events == ()
        assert empty.page_after(0, 2).events == ()
        for bad in (-1, "x"):
            try:
                j.page_before(bad, 2)  # type: ignore[arg-type]
                raise AssertionError("非法 cursor 应失败")
            except ValueError:
                pass
        print("✅ 分页跨段/顺序/空会话/非法 cursor")


def test_index_missing_rebuild_corrupt_and_sparse():
    with tempfile.TemporaryDirectory(prefix="evtindex_") as td:
        root = Path(td)
        s = root / "s"
        _write(s, "events.jsonl", [_event(i) for i in range(1, 140)])
        j = _journal(root)
        j.rebuild_index()
        assert j.get_event("e70")["seq"] == 70
        ip = s / INDEX_NAME
        data = json.loads(ip.read_text(encoding="utf-8"))
        assert data["version"] == 2 and data["stride"] == 64
        assert len(data["entries"]) == 3, len(data["entries"])
        assert all(set(e) == {"seq", "event_id", "segment", "offset"}
                   for e in data["entries"])
        assert "payload" not in ip.read_text(encoding="utf-8")
        ip.unlink()
        j.rebuild_index()
        assert j.get_event("e139")["seq"] == 139
        ip.write_text("{bad", encoding="utf-8")
        try:
            j.get_event("e1")
            raise AssertionError("损坏索引应 fail-visible")
        except EventIndexCorrupt:
            pass
        j.rebuild_index()
        assert j.get_event("e1")["seq"] == 1
        try:
            j.get_event("nope")
            raise AssertionError("缺失 event_id 应显式失败")
        except EventNotFoundError:
            pass
        print("✅ 索引缺失重建/损坏 fail-visible/稀疏/无 payload/缺失事件")


def test_anchor_reads_and_parse_bound():
    with tempfile.TemporaryDirectory(prefix="evtanchor_") as td:
        root = Path(td)
        s = root / "s"
        _write(s, "events.jsonl", [_event(i) for i in range(1, 1201)])
        j = _journal(root)
        j.rebuild_index()
        calls: list[tuple[int, int]] = []
        old = ej._iter_segment
        def counted(path, **kw):
            for offset, rec in old(path, **kw):
                calls.append((int(offset), int(rec["seq"])))
                yield offset, rec
        ej._iter_segment = counted
        try:
            calls.clear()
            page = j.page_before(950, 100)
            assert [e["seq"] for e in page.events] == list(range(850, 950))
            assert len(calls) <= 100 + 2 * ej.INDEX_STRIDE, len(calls)
            # 真实 offset 证据：锚点读取从头扫时必须从段内偏移 > 0 开始，
            # 而不是把“空列表”恒真断言当成边界验证。
            assert any(offset > 0 for offset, _seq in calls), calls[:3]
            calls.clear()
            page2 = j.page_after(100, 100)
            assert [e["seq"] for e in page2.events] == list(range(101, 201))
            assert len(calls) <= 100 + 2 * ej.INDEX_STRIDE, len(calls)
            assert any(offset > 0 for offset, _seq in calls), calls[:3]
            # 连续遍历：无重复/缺失
            out: list[int] = []
            cursor = 0
            while True:
                p = j.page_after(cursor, 37)
                if not p.events:
                    break
                out.extend(e["seq"] for e in p.events)
                cursor = int(p.events[-1]["seq"])
                if not p.has_after:
                    break
            assert out == list(range(1, 1201)), (len(out), out[:3], out[-3:])
        finally:
            ej._iter_segment = old
        print("✅ anchor 读取/解析上限/连续遍历")


def test_page_does_not_call_load_events():
    with tempfile.TemporaryDirectory(prefix="evtnoall_") as td:
        root = Path(td)
        _write(root / "s", "events.jsonl", [_event(1), _event(2)])
        j = _journal(root)
        j.rebuild_index()
        old = ej.load_events
        ej.load_events = lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("page reader 不应调用 load_events"))
        try:
            assert [e["seq"] for e in j.page_after(0, 2).events] == [1, 2]
        finally:
            ej.load_events = old
        print("✅ 页读取不调用 load_events 全量实现")


def test_journal_bounds_cross_segment_and_no_load_events():
    """earliest_seq/latest_seq：索引优先、跨段、空会话、不调用 load_events。"""
    with tempfile.TemporaryDirectory(prefix="evtbounds_") as td:
        root = Path(td)
        s = root / "s"
        _write(s, "events.jsonl.1", [_event(i) for i in (1, 2, 3)])
        _write(s, "events.jsonl", [_event(i) for i in (4, 5, 6)])
        j = _journal(root)
        j.rebuild_index()
        old = ej.load_events
        ej.load_events = lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("bounds 不应调用 load_events"))
        try:
            assert j.earliest_seq() == 1
            assert j.latest_seq() == 6
            with open(s / "events.jsonl", "a", encoding="utf-8") as fh:
                fh.write(json.dumps(_event(7)) + "\n")
            assert j.latest_seq() == 7
            assert j.earliest_seq() == 1
        finally:
            ej.load_events = old
        empty = EventJournal(root, "missing")
        assert empty.earliest_seq() is None
        assert empty.latest_seq() is None

        big = Path(td) / "big"
        _write(big / "s", "events.jsonl",
               [_event(i) for i in range(1, 1201)])
        jb = EventJournal(big, "s")
        jb.rebuild_index()
        calls: list[int] = []
        old_iter = ej._iter_segment

        def counted(path, **kw):
            for item in old_iter(path, **kw):
                calls.append(item[1]["seq"])
                yield item

        ej._iter_segment = counted
        try:
            calls.clear()
            assert jb.latest_seq() == 1200
            assert len(calls) <= ej.INDEX_STRIDE, len(calls)
            calls.clear()
            assert jb.earliest_seq() == 1
            assert calls == [], "earliest_seq 命中首个 anchor 不应扫描"
        finally:
            ej._iter_segment = old_iter
        print("✅ bounds：跨段/空会话/append 后最新/anchor 有界读取")


def test_torn_tail_and_corrupt_middle():
    with tempfile.TemporaryDirectory(prefix="evttorn_") as td:
        root = Path(td)
        s = root / "s"
        _write(s, "events.jsonl", [_event(1), _event(2)])
        with open(s / "events.jsonl", "a", encoding="utf-8") as fh:
            fh.write("{torn\n")
        j = _journal(root)
        j.rebuild_index()               # torn tail 被跳过
        assert [e["seq"] for e in j.page_after(0, 10).events] == [1, 2]
        evs, torn = ej.load_events(root, "s")
        assert [e["seq"] for e in evs] == [1, 2] and torn == 1
        # 中间坏行（非尾）→ fail-visible
        with open(s / "events.jsonl", "a", encoding="utf-8") as fh:
            fh.write("{bad}\n" + json.dumps(_event(3)) + "\n")
        try:
            j.rebuild_index()           # 存量坏行：重建/页读取的坏行判据
            raise AssertionError("中间坏行应 EventLogCorrupt")
        except EventLogCorrupt:
            pass
        # 归档段坏行 → fail-visible
        with tempfile.TemporaryDirectory(prefix="evtarch_") as td2:
            r2 = Path(td2); s2 = r2 / "s"
            _write(s2, "events.jsonl.1", [_event(1)])
            with open(s2 / "events.jsonl.1", "a", encoding="utf-8") as fh:
                fh.write("{bad}\n")
            _write(s2, "events.jsonl", [_event(2)])
            j2 = _journal(r2)
            try:
                j2.rebuild_index()
                raise AssertionError("归档坏行应 EventLogCorrupt")
            except EventLogCorrupt:
                pass
        print("✅ torn tail 仅当前段末行；中间/归档坏行 fail-visible")


if __name__ == "__main__":
    test_contract_is_pure_and_validates()
    test_cross_segment_pages_and_empty()
    test_index_missing_rebuild_corrupt_and_sparse()
    test_anchor_reads_and_parse_bound()
    test_page_does_not_call_load_events()
    test_journal_bounds_cross_segment_and_no_load_events()
    test_torn_tail_and_corrupt_middle()
    print("\n事件分页契约全部通过 ✅")
