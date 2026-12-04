#!/usr/bin/env python3
"""Phase 1 收尾：index v2 增量扩展/rotation/读路径不写。"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent))
sys.path.insert(0, str(Path(__file__).parent))

from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401
from deeparche.core.event_window import EventIndexCorrupt  # noqa: E402
from deeparche.orch import event_journal as ej  # noqa: E402
from deeparche.orch.event_journal import (  # noqa: E402
    EventJournal, INDEX_FLUSH_EVENTS, INDEX_NAME, INDEX_STRIDE, events_path)


class _E:
    def __init__(self, seq: int, kind: str = "turn") -> None:
        self.seq = seq
        self.event_id = f"e{seq}"
        self.kind = kind

    def to_dict(self) -> dict:
        return {"event_id": self.event_id, "seq": self.seq,
                "kind": self.kind, "ts": "t",
                "payload": {"turn": {"role": "user", "parts": []}}}


def _write(seqs: list[int], root: Path, sid: str = "s") -> EventJournal:
    j = EventJournal(root, sid, max_bytes=0)
    for i in seqs:
        j.append(_E(i))
    j.flush()
    return j


def test_append_extends_index_without_rebuild():
    with tempfile.TemporaryDirectory(prefix="idxinc_") as td:
        root = Path(td)
        j = _write([1, 2, 3], root)          # 新会话：自动建 index，无手工 rebuild
        data = json.loads((root / "s" / INDEX_NAME).read_text(encoding="utf-8"))
        assert data["version"] == 2 and data["count"] == 3, data
        j.append(_E(4))
        j.flush()
        after = json.loads((root / "s" / INDEX_NAME).read_text(encoding="utf-8"))
        assert after["count"] == 4
        assert [x["seq"] for x in after["entries"]] == [1]
        # 读路径不写 index
        stale = (root / "s" / INDEX_NAME).read_bytes()
        assert [e["seq"] for e in j.page_after(2, 2).events] == [3, 4]
        assert j.get_event("e4")["seq"] == 4
        assert (root / "s" / INDEX_NAME).read_bytes() == stale
        j.close()
        print("✅ append 增量扩展 / 读路径不写 index")


def test_fresh_session_auto_index_and_pages():
    """新会话：初始化写空 index；append 后 page/get 无需手工 rebuild。"""
    with tempfile.TemporaryDirectory(prefix="idxfresh_") as td:
        root = Path(td)
        j = EventJournal(root, "s", max_bytes=0)
        ip = root / "s" / INDEX_NAME
        assert ip.is_file(), "初始化必须写 index"
        empty = json.loads(ip.read_text(encoding="utf-8"))
        assert empty["count"] == 0 and empty["entries"] == [], empty
        assert j.page_after(0, 10).events == ()
        for i in (1, 2, 3):
            j.append(_E(i))
        # 未 flush 时磁盘 index 仍为空：page 用只读全量扫描补齐
        assert [e["seq"] for e in j.page_after(0, 10).events] == [1, 2, 3]
        assert [e["seq"] for e in j.page_before(3, 2).events] == [1, 2]
        assert [e["seq"] for e in j.page_before(4, 10).events] == [1, 2, 3]
        assert [e["seq"] for e in j.page_after(1, 10).events] == [2, 3]
        assert j.get_event("e3")["seq"] == 3
        j.flush()
        assert [e["seq"] for e in j.page_after(0, 10).events] == [1, 2, 3]
        assert json.loads(ip.read_text(encoding="utf-8"))["count"] == 3
        j.close()
        print("✅ fresh：自动空 index / append 后 page/get / flush 后 index")


def test_lagging_index_tail_scan_and_batch_flush():
    """index 只在批量边界落盘；落后时 page 靠最后 anchor + tail scan。"""
    with tempfile.TemporaryDirectory(prefix="idxlag_") as td:
        root = Path(td)
        j = EventJournal(root, "s", max_bytes=0)
        writes: list[int] = []
        real_write = ej._write_index_atomic

        def counted(*args, **kwargs):
            writes.append(1)
            return real_write(*args, **kwargs)

        ej._write_index_atomic = counted
        try:
            t0 = time.perf_counter()
            for i in range(1, 601):
                j.append(_E(i))
            elapsed_ms = (time.perf_counter() - t0) * 1000
            ip = root / "s" / INDEX_NAME
            lagging = ip.read_bytes()
            lag = json.loads(lagging)
            assert lag["count"] % INDEX_FLUSH_EVENTS == 0, lag["count"]
            assert lag["count"] < 600, lag["count"]
            # 读路径：最后 anchor + tail scan 覆盖未落盘尾部
            assert [e["seq"] for e in j.page_after(0, 10).events] == list(range(1, 11))
            assert [e["seq"] for e in j.page_after(450, 50).events] == list(range(451, 501))
            assert [e["seq"] for e in j.page_before(600, 50).events] == list(range(550, 600))
            assert j.get_event("e600")["seq"] == 600
            assert ip.read_bytes() == lagging, "page/get 不得写 index"
            # 每 event 不再整份原子替换：600 事件仅批量 flush
            assert 1 <= len(writes) <= 600 // INDEX_FLUSH_EVENTS + 2, writes
            j.flush()
            assert json.loads(ip.read_text(encoding="utf-8"))["count"] == 600
        finally:
            ej._write_index_atomic = real_write
            j.close()
        print(f"✅ index 批量落盘（600 事件 {len(writes)} 次写，{elapsed_ms:.0f}ms）"
              "/ 落后 tail scan / 读路径不写")


def test_existing_events_without_index_auto_build():
    """已有 events 但 index 缺失：初始化直接重建（legacy/崩溃窗口）。"""
    with tempfile.TemporaryDirectory(prefix="idxauto_") as td:
        root = Path(td)
        s = root / "s"
        s.mkdir(parents=True)
        (s / "events.jsonl").write_text(
            "".join(json.dumps(_E(i).to_dict()) + "\n"
                    for i in range(1, 131)), encoding="utf-8")
        assert not (s / INDEX_NAME).exists()
        j = EventJournal(root, "s")
        data = json.loads((s / INDEX_NAME).read_text(encoding="utf-8"))
        assert data["count"] == 130
        assert len(data["entries"]) == (130 + INDEX_STRIDE - 1) // INDEX_STRIDE
        assert [e["seq"] for e in j.page_after(0, 5).events] == [1, 2, 3, 4, 5]
        assert j.get_event("e130")["seq"] == 130
        j.close()
        print("✅ 已有 events/缺 index：初始化自动重建 + page/get")


def test_old_version_rebuilt_on_init_corrupt_fail_visible():
    """旧 v1：初始化自动重建；v2 损坏：初始化 fail-visible。"""
    with tempfile.TemporaryDirectory(prefix="idxinit_") as td:
        root = Path(td)
        j = _write([1, 2], root)
        j.close()
        ip = root / "s" / INDEX_NAME
        ip.write_text(json.dumps({"version": 1, "stride": INDEX_STRIDE,
                                  "segments": [], "entries": []}),
                      encoding="utf-8")
        j2 = EventJournal(root, "s")
        data = json.loads(ip.read_text(encoding="utf-8"))
        assert data["version"] == 2 and data["count"] == 2, data
        assert [e["seq"] for e in j2.page_after(0, 2).events] == [1, 2]
        j2.close()
        ip.write_text("{bad", encoding="utf-8")
        try:
            EventJournal(root, "s")
            raise AssertionError("损坏 index 初始化应 fail-visible")
        except EventIndexCorrupt:
            pass
        ej.rebuild_index(root, "s")
        j3 = EventJournal(root, "s")
        assert [e["seq"] for e in j3.page_after(0, 2).events] == [1, 2]
        j3.close()
        print("✅ 旧 v1 初始化重建 / v2 损坏 fail-visible + 显式 rebuild")


def test_sync_existing_syncs_index():
    """sync_existing（attach/fork）写缺失事件后 index 立即可用。"""
    with tempfile.TemporaryDirectory(prefix="idxsync_") as td:
        root = Path(td)
        sid = "s"
        path = events_path(root, sid)
        path.parent.mkdir(parents=True)
        path.write_text("".join(json.dumps(_E(i).to_dict()) + "\n"
                                for i in (1, 2, 3)), encoding="utf-8")
        j = EventJournal(root, sid)          # 先按既有 3 事件建 index
        j.sync_existing([_E(i).to_dict() for i in range(1, 6)])
        assert [e["seq"] for e in j.page_after(0, 10).events] == [1, 2, 3, 4, 5]
        assert j.get_event("e5")["seq"] == 5
        assert json.loads((root / sid / INDEX_NAME).read_text(
            encoding="utf-8"))["count"] == 5
        j.close()
        # 全空目标：sync_existing 从零写入
        j2 = EventJournal(root, "s2")
        j2.sync_existing([_E(i).to_dict() for i in (1, 2)])
        assert [e["seq"] for e in j2.page_after(0, 10).events] == [1, 2]
        j2.close()
        print("✅ sync_existing：缺失追加/空目标后 index + page/get 可用")


def test_index_v1_and_corrupt_fail_visible():
    with tempfile.TemporaryDirectory(prefix="idxv1_") as td:
        root = Path(td)
        j = _write([1, 2], root)
        ip = root / "s" / INDEX_NAME
        ip.write_text(json.dumps({"version": 1, "stride": 64,
                                  "segments": [], "entries": []}),
                      encoding="utf-8")
        try:
            j.page_after(0, 2)
            raise AssertionError("v1 应 fail-visible")
        except EventIndexCorrupt:
            pass
        j.rebuild_index()
        assert [e["seq"] for e in j.page_after(0, 2).events] == [1, 2]
        ip.write_text("{bad", encoding="utf-8")
        try:
            j.page_after(0, 2)
            raise AssertionError("损坏应 fail-visible")
        except EventIndexCorrupt:
            pass
        j.close()
        print("✅ index v1/损坏 fail-visible + rebuild")


def test_rotation_rebuilds_index():
    with tempfile.TemporaryDirectory(prefix="idxrot_") as td:
        root = Path(td)
        j = EventJournal(root, "s", max_bytes=180)
        for i in range(12):
            j.append(_E(i + 1))
        j.flush()
        # rotation 在写线程内立即重建 index，不依赖手工 rebuild
        page = j.page_after(0, 100)
        assert [e["seq"] for e in page.events] == list(range(1, 13))
        j.close()
        print("✅ rotation 后索引/页正确")


def test_concurrent_page_reads():
    with tempfile.TemporaryDirectory(prefix="idxconc_") as td:
        root = Path(td)
        j = _write(range(1, 200), root)      # 自动 index；无手工 rebuild
        errors: list[BaseException] = []
        def read() -> None:
            try:
                for _ in range(20):
                    p = j.page_before(150, 20)
                    assert len(p.events) == 20
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)
        ts = [threading.Thread(target=read) for _ in range(4)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        assert not errors, errors
        j.close()
        print("✅ 并发 page 读取无 tmp 竞态")


if __name__ == "__main__":
    test_append_extends_index_without_rebuild()
    test_fresh_session_auto_index_and_pages()
    test_lagging_index_tail_scan_and_batch_flush()
    test_existing_events_without_index_auto_build()
    test_old_version_rebuilt_on_init_corrupt_fail_visible()
    test_sync_existing_syncs_index()
    test_index_v1_and_corrupt_fail_visible()
    test_rotation_rebuilds_index()
    test_concurrent_page_reads()
    print("\n索引增量契约全部通过 ✅")
