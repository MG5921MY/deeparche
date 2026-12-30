#!/usr/bin/env python3
"""会话存储端口共享合同（PLAN-000446 Phase 0.5 / OUT-000706）。

锁定：
- `SessionStore` 端口表面：metadata/discovery/lifecycle + `open_journal`；
- `EventJournalPort` 端口表面：append/iter/page/get/index/repair/lease；
- FileSessionStore 与未来 `SqliteSessionStore` **共享**本合同测试
  （`BACKENDS` 注册表；Phase 1 后端必须在此登记并跑同一组用例）；
- product 不得直接 import/构造 concrete `EventJournal`（import 边界守卫）。

运行：python tests/test_session_store_contract.py
"""

from __future__ import annotations

import ast
import copy
import inspect
import json
import sqlite3
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Callable

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

from deeparche.core.context import ConversationEvent, ContextManager  # noqa: E402
from deeparche.core.types import Part, Turn  # noqa: E402
from deeparche.orch.event_journal import (  # noqa: E402
    EventJournalPort, EventLogCorrupt, EventNotFoundError)
from deeparche.orch.session import (  # noqa: E402
    FILE_SCHEMA_VERSION,
    CloneStorageResult,
    EventTransform,
    EventWrite,
    FileSessionStore,
    ImportStats,
    SessionCloneError,
    SessionDerivedWrite,
    SessionFork,
    SessionIdentity,
    SessionIndexUnsupported,
    SessionLayout,
    SessionMetaWrite,
    SessionScanResult,
    SessionScanSkip,
    SessionSnapshot,
    SessionSnapshotWrite,
    SessionStateWrite,
    SessionStorageInspection,
    SessionStore,
    UNSET,
    derive_session_fork,
    derive_session_identity,
    new_session_id,
    rebuild_cost_data,
    validate_session_id,
)
from deeparche.orch.session_lock import (  # noqa: E402
    SessionBusy, SessionLease, SessionLeaseError, SessionLeaseLost,
    SessionOwnerBusy, WriterOwnerMismatch, lease_is_held, owner_path)
from deeparche.orch.sqlite_session import (  # noqa: E402
    DB_FILENAME, DB_SCHEMA_VERSION, META_FILENAME, SqliteSessionStore)

PRODUCT_ROOT = code_dir / "deeparche" / "product"

StoreFactory = Callable[[Path], SessionStore]


def _file_backend(root: Path) -> SessionStore:
    return FileSessionStore(root / "sessions")


def _sqlite_backend(root: Path) -> SessionStore:
    return SqliteSessionStore(root / "sessions")


#: 后端注册表（共享合同测试的**单一来源**）。
#: Phase 1 的 SqliteSessionStore 必须在此登记；两后端跑同一组用例。
BACKENDS: list[tuple[str, StoreFactory]] = [
    ("file", _file_backend),
    ("sqlite", _sqlite_backend),
]


def _make_store(factory: StoreFactory, label: str) -> tuple[SessionStore, Path]:
    root = Path(tempfile.mkdtemp(prefix=f"store_contract_{label}_"))
    return factory(root), root


def _seed_session(store: SessionStore, sid: str = "s1") -> str:
    """经端口写入最小会话（epoch + user + assistant），不调用私有实现。"""
    ctx = ContextManager("SYS")
    journal = store.open_journal(sid)
    ctx.attach_event_journal(journal)
    ctx.ensure_epoch("SYS", [])
    ctx.add_user("hi")
    ctx.add_assistant(Turn(role="assistant", parts=[
        Part(type="text", text="yo")]))
    ctx.flush_event_journal()
    journal.close()
    store.save_index(
        sid, system_prompt="SYS", checkpoint={"baseline": "b"},
        cost_data={"schema": 2}, message_count=2, count_is_estimate=False)
    return sid


def test_protocol_surfaces(backend: str, factory: StoreFactory) -> None:
    """SessionStore / EventJournalPort 表面 + 只读位。"""
    store, _root = _make_store(factory, f"surface_{backend}")
    try:
        assert isinstance(store, SessionStore), f"{backend}: 未实现 SessionStore"
        assert callable(getattr(store, "clone_session_storage", None)), (
            f"{backend}: SessionStore 缺 clone_session_storage")
        assert callable(getattr(store, "finalize_cloned_session", None)), (
            f"{backend}: SessionStore 缺 finalize_cloned_session")
        rw = store.open_journal("surface")
        try:
            assert isinstance(rw, EventJournalPort), (
                f"{backend}: open_journal 未返回 EventJournalPort")
            assert rw.session_id == "surface", rw.session_id
            assert rw.read_only is False, "可写 journal read_only 必须为 False"
            for name in ("append", "append_many", "iter_events",
                         "iter_events_by_kinds",
                         "page_user_turn_targets_before", "seqs_by_ids",
                         "page_before", "page_after", "get_event",
                         "earliest_seq", "latest_seq",
                         "latest_seq_of_kind", "latest_event_ts",
                         "ensure_index",
                         "rebuild_index", "normalize_torn_tail",
                         "repair_dangling", "sync_existing", "flush", "close"):
                assert callable(getattr(rw, name, None)), (
                    f"{backend}: EventJournalPort 缺 {name}")
        finally:
            rw.close()
        ro = store.open_journal("surface", read_only=True)
        try:
            assert ro.read_only is True, "只读 journal read_only 必须为 True"
        finally:
            ro.close()
    finally:
        store.close()
    print(f"✅ [{backend}] SessionStore/EventJournalPort 端口表面")


def test_journal_read_write_roundtrip(backend: str,
                                      factory: StoreFactory) -> None:
    """open_journal 写入 → 只读重开 → iter/page/get 语义一致。"""
    store, _root = _make_store(factory, f"journal_{backend}")
    try:
        sid = _seed_session(store)
        ro = store.open_journal(sid, read_only=True)
        try:
            events = list(ro.iter_events())
            assert len(events) == 3, f"{backend}: events={len(events)}"
            assert [e["kind"] for e in events][0] == "epoch", events
            assert ro.earliest_seq() == int(events[0]["seq"])
            assert ro.latest_seq() == int(events[-1]["seq"])
            first = events[1]
            got = ro.get_event(str(first["event_id"]))
            assert got["seq"] == first["seq"], got
            page = ro.page_after(int(events[0]["seq"]), 10)
            assert list(page.events)[0]["seq"] == int(events[1]["seq"]), page
            page0 = ro.page_before(int(events[-1]["seq"]), 10)
            assert list(page0.events)[-1]["seq"] == int(events[-2]["seq"]), page0
        finally:
            ro.close()
        loaded = store.load_window(sid)
        assert loaded is not None, f"{backend}: load_window 返回 None"
        assert loaded["system_prompt"] == "SYS", loaded["system_prompt"]
    finally:
        store.close()
    print(f"✅ [{backend}] open_journal 读写/pages/get_event/load_window")


def test_lifecycle_and_copy(backend: str, factory: StoreFactory) -> None:
    """reserve/list/entries/copy_to/delete 端口生命周期。"""
    store, root = _make_store(factory, f"lifecycle_{backend}")
    other = factory(root / "other")
    try:
        assert store.reserve_sid("s1") is True, f"{backend}: reserve_sid 失败"
        assert store.reserve_sid("s1") is False, "重复占用必须为 False"
        sid = _seed_session(store, "s1")
        metas = {m.session_id: m for m in store.list_sessions()}
        assert sid in metas, f"{backend}: list_sessions 缺 {sid}"
        assert metas[sid].message_count == 2, metas[sid]
        entries = store.session_entries(sid)
        assert entries, f"{backend}: session_entries 为空"
        files = store.session_files(sid)
        assert len(files) == len(entries), (files, entries)
        copied = store.copy_to(sid, other)
        assert copied.get("ok") is True, (backend, copied)
        loaded = other.load_window(sid)
        assert loaded is not None, f"{backend}: copy_to 后目标不可加载"
        assert store.delete(sid) is True, f"{backend}: delete 失败"
        assert store.load_window(sid) is None, "delete 后仍可加载"
    finally:
        other.close()
        store.close()
    print(f"✅ [{backend}] reserve/list/entries/copy_to/delete 生命周期")


def _raw_turn(seq: int, role: str, text: str, event_id: str) -> dict:
    return {
        "event_id": event_id,
        "seq": int(seq),
        "kind": "turn",
        "payload": {"turn": {
            "role": role, "event_id": event_id,
            "parts": [{"type": "text", "text": text}],
        }},
        "ts": f"t{seq}",
    }


def _display_history() -> list[dict]:
    """覆盖 reset/revert/branch/reclaim/turn_meta/text_revision/compaction。"""
    return [
        {"event_id": "e1", "seq": 1, "kind": "epoch",
         "payload": {"system": "SYS"}, "ts": "t1"},
        _raw_turn(2, "user", "u1", "e2"),
        _raw_turn(3, "assistant", "a1", "e3"),
        {"event_id": "e4", "seq": 4, "kind": "sys_branch",
         "payload": {"branch_id": "b1", "target_event_id": "e2",
                     "target_seq": 2, "source_window_id": None,
                     "branch_head_event_id": None, "reason": "revert"},
         "ts": "t4"},
        _raw_turn(5, "user", "u2", "e5"),
        _raw_turn(6, "assistant", "a2", "e6"),
        {"event_id": "e7", "seq": 7, "kind": "sys_revert",
         "payload": {"target_event_id": "e5"}, "ts": "t7"},
        _raw_turn(8, "user", "u3", "e8"),
        {"event_id": "e9", "seq": 9, "kind": "sys_reset",
         "payload": {}, "ts": "t9"},
        _raw_turn(10, "user", "u4", "e10"),
        _raw_turn(11, "assistant", "a4", "e11"),
        {"event_id": "e12", "seq": 12, "kind": "sys_reclaim",
         "payload": {"target_event_ids": ["e10"], "note": " [reclaimed]"},
         "ts": "t12"},
        {"event_id": "e13", "seq": 13, "kind": "sys_turn_meta",
         "payload": {"target_event_id": "e10", "duration_ms": 42},
         "ts": "t13"},
        {"event_id": "e14", "seq": 14, "kind": "text_revision",
         "payload": {"target_event_id": "e11", "text": "a4-revised"},
         "ts": "t14"},
        {"event_id": "e15", "seq": 15, "kind": "sys_compaction",
         "payload": {"summary": "SUM", "source": "model", "index": 1,
                     "tail_start_id": "e10", "pinned_ids": [],
                     "prefix_ids": []}, "ts": "t15"},
        {"event_id": "e16", "seq": 16, "kind": "sys_notice",
         "payload": {"text": "notice", "kind": "system"}, "ts": "t16"},
        {"event_id": "e17", "seq": 17, "kind": "sys_branch",
         "payload": {"branch_id": "b2", "target_event_id": None,
                     "target_seq": 0, "source_window_id": None,
                     "branch_head_event_id": None, "reason": "revert"},
         "ts": "t17"},
        _raw_turn(18, "user", "u5", "e18"),
        {"event_id": "e19", "seq": 19, "kind": "sys_command",
         "payload": {"direction": "input", "text": "/x", "call_id": "c1"},
         "ts": "t19"},
        _raw_turn(20, "assistant", "a5", "e20"),
    ]


def _append_raw(store: SessionStore, sid: str, events: list[dict]) -> None:
    if not events:
        return
    journal = store.open_journal(sid)
    try:
        journal.append_many(
            [ConversationEvent.from_dict(ev) for ev in events])
    finally:
        journal.close()


def _base_sig(base) -> tuple:
    return (base.view_epoch, base.cut_seq, base.cut_at_seq,
            base.last_reset_seq, base.order_by_id, base.overlays,
            base.last_seq)


class _IndexedReadGuard:
    """只放行索引化读取的 journal 代理（全量 iter_events/get_event 直接失败）。"""

    def __init__(self, inner) -> None:
        self._inner = inner
        self.kinds_calls = 0
        self.seq_calls = 0
        self.latest_override: int | None = None

    def iter_events(self, *args, **kwargs):
        raise AssertionError("展示页基线不得调用全量 iter_events")

    def get_event(self, *args, **kwargs):
        raise AssertionError("展示页目标解析不得逐目标 get_event")

    def iter_events_by_kinds(self, kinds, **kwargs):
        self.kinds_calls += 1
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


def test_display_projection_indexed_reads(backend: str,
                                          factory: StoreFactory) -> None:
    """控制事件/目标 seq 索引查询 + page_base 逐项等价（File/SQLite 共享）。"""
    from deeparche.orch.transcript import DisplayPageBase, DisplayProjector
    from deeparche.product.orch.transcript_view import TranscriptWindow

    store, _root = _make_store(factory, f"display_{backend}")
    try:
        # 1) 端口方法语义：kind 集合/边界/批量 seq。
        all_events = _display_history()
        _append_raw(store, "display-port", all_events)
        ro = store.open_journal("display-port", read_only=True)
        try:
            kinds = ("sys_reset", "sys_revert", "sys_branch", "sys_reclaim",
                     "sys_turn_meta", "text_revision")
            expected = [ev for ev in all_events if ev["kind"] in kinds]
            got = list(ro.iter_events_by_kinds(kinds))
            assert got == expected, (backend, [e["seq"] for e in got])
            bounded = list(ro.iter_events_by_kinds(
                kinds, after_seq=4, upto_seq=13))
            assert bounded == [
                ev for ev in expected if 4 < ev["seq"] <= 13], bounded
            assert list(ro.iter_events_by_kinds(())) == []
            assert list(ro.iter_events_by_kinds(
                kinds, after_seq=13, upto_seq=13)) == []
            assert list(ro.iter_events_by_kinds(
                kinds, after_seq=20)) == []
            seqs = ro.seqs_by_ids(["e2", "e10", "e11", "e99"])
            assert seqs == {"e2": 2, "e10": 10, "e11": 11}, seqs
            assert ro.seqs_by_ids([]) == {}
            def _is_user_target(ev: dict) -> bool:
                turn = (ev.get("payload") or {}).get("turn") or {}
                return (ev["kind"] in ("turn", "sys_recovery")
                        and isinstance(turn, dict)
                        and turn.get("role") == "user")

            count_kinds = ("turn", "sys_notice", "sys_compaction")
            assert ro.count_events_by_kinds(count_kinds) == sum(
                1 for ev in all_events if ev["kind"] in count_kinds)
            assert ro.count_events_by_kinds(
                count_kinds, after_seq=4, upto_seq=13) == sum(
                    1 for ev in all_events
                    if ev["kind"] in count_kinds
                    and 4 < int(ev["seq"]) <= 13)
            assert ro.count_events_by_kinds(()) == 0
            assert ro.count_events_by_kinds(
                count_kinds, after_seq=13, upto_seq=13) == 0
            assert ro.count_events_by_kinds(
                count_kinds, after_seq=20) == 0
            assert ro.count_events_by_kinds(
                ("turn",), payload_field="turn.role",
                payload_values=("user",)) == sum(
                    1 for ev in all_events if _is_user_target(ev)
                    and ev["kind"] == "turn")
            assert ro.count_events_by_kinds(
                ("turn",), payload_field="turn.role",
                payload_values=()) == 0
            assert ro.count_events_by_kinds(
                ("sys_notice",), payload_field="text",
                payload_values=("notice",)) == 1
            for bad in ({"after_seq": -1}, {"upto_seq": -1},
                        {"after_seq": True}, {"payload_field": "x"},
                        {"payload_field": "bad-path",
                         "payload_values": ("x",)},
                        {"payload_values": ("x",)},
                        {"payload_field": "turn.role",
                         "payload_values": "user"}):
                try:
                    ro.count_events_by_kinds(("turn",), **bad)
                except ValueError:
                    pass
                else:
                    raise AssertionError(
                        f"{backend}: count 非法参数未拒绝 {bad!r}")

            got_desc = ro.page_user_turn_targets_before(
                before_seq=21, limit=2)
            expected_desc = sorted(
                (ev for ev in all_events
                 if _is_user_target(ev) and int(ev["seq"]) < 21),
                key=lambda ev: int(ev["seq"]), reverse=True)[:2]
            assert got_desc == expected_desc, (
                backend, [e["seq"] for e in got_desc])
            got_desc = ro.page_user_turn_targets_before(
                before_seq=12, limit=2, after_seq=4)
            expected_desc = sorted(
                (ev for ev in all_events
                 if _is_user_target(ev) and 4 < int(ev["seq"]) < 12),
                key=lambda ev: int(ev["seq"]), reverse=True)[:2]
            assert got_desc == expected_desc, (
                backend, [e["seq"] for e in got_desc])
            assert ro.page_user_turn_targets_before(
                before_seq=2, limit=3) == []
            for kwargs in ({"before_seq": -1}, {"before_seq": True},
                           {"before_seq": "x"}, {"limit": 0},
                           {"limit": 1001}, {"after_seq": -1}):
                call = {"before_seq": 21, "limit": 3, **kwargs}
                try:
                    ro.page_user_turn_targets_before(**call)
                except ValueError:
                    pass
                else:
                    raise AssertionError(
                        f"{backend}: target page 非法参数未拒绝 {call!r}")
            for kwargs in ({"after_seq": -1}, {"upto_seq": -1},
                           {"after_seq": True}):
                try:
                    list(ro.iter_events_by_kinds(kinds, **kwargs))
                except ValueError:
                    pass
                else:
                    raise AssertionError(
                        f"{backend}: 非法边界未拒绝 {kwargs!r}")
        finally:
            ro.close()

        # 2) 等价性矩阵：空/单事件/无控制/复合+尾部非控制。
        variants = {
            "display-empty": [],
            "display-single": [_raw_turn(1, "user", "only", "e1")],
            "display-plain": [
                {"event_id": "e1", "seq": 1, "kind": "epoch",
                 "payload": {"system": "SYS"}, "ts": "t1"},
                _raw_turn(2, "user", "u", "e2"),
                _raw_turn(3, "assistant", "a", "e3"),
            ],
            "display-full": all_events,
        }
        for sid, events in variants.items():
            _append_raw(store, sid, events)
            full_base = DisplayProjector.extend_page_base(
                DisplayPageBase(), events)
            inner = store.open_journal(sid, read_only=True)
            guarded = _IndexedReadGuard(inner)
            try:
                window = TranscriptWindow(guarded, page_events=5,
                                          max_cached_pages=2)
                base = window.base
                assert _base_sig(base) == _base_sig(full_base), (
                    backend, sid, _base_sig(base), _base_sig(full_base))
                if events:
                    assert base.last_seq == int(events[-1]["seq"]), (
                        backend, sid, base.last_seq, events[-1]["seq"])
                    assert guarded.kinds_calls == 1, (
                        backend, sid, guarded.kinds_calls)
                    if sid == "display-full":
                        assert guarded.seq_calls >= 1, (
                            backend, sid, guarded.seq_calls)
                        tail = window.tail()
                        assert tail.records, (backend, sid)
                        # 尾部非控制事件仍是最新页内容。
                        assert tail.records[-1].event_id == "e20", (
                            backend, tail.records[-1])
                else:
                    assert base.last_seq == 0
                    assert guarded.kinds_calls == 0
            finally:
                inner.close()

        # 3) 增量：同一窗口追加控制+尾部非控制后逐项仍与全量一致。
        inner = store.open_journal("display-full", read_only=True)
        guarded = _IndexedReadGuard(inner)
        try:
            window = TranscriptWindow(guarded, page_events=5,
                                      max_cached_pages=2)
            first = window.base
            assert first.last_seq == 20
            assert guarded.kinds_calls == 1
            # seq 回退错误语义不变。
            guarded.latest_override = 1
            try:
                window.base
            except ValueError as exc:
                assert "回退" in str(exc), exc
            else:
                raise AssertionError(
                    f"{backend}: seq 回退未 fail-visible")
            guarded.latest_override = None

            incremental = [
                _raw_turn(21, "user", "u6", "e21"),
                {"event_id": "e22", "seq": 22, "kind": "sys_turn_meta",
                 "payload": {"target_event_id": "e21", "duration_ms": 7},
                 "ts": "t22"},
                _raw_turn(23, "assistant", "a6", "e23"),
            ]
            _append_raw(store, "display-full", incremental)
            after = window.base
            full_after = DisplayProjector.extend_page_base(
                DisplayPageBase(), all_events + incremental)
            assert _base_sig(after) == _base_sig(full_after), (
                backend, _base_sig(after), _base_sig(full_after))
            assert after.last_seq == 23, (backend, after.last_seq)
            assert guarded.kinds_calls == 2, (
                backend, guarded.kinds_calls)
            assert guarded.seq_calls >= 2, (backend, guarded.seq_calls)
            tail = window.tail()
            assert tail.records and tail.records[-1].event_id == "e23", (
                backend, tail.records[-1] if tail.records else None)
        finally:
            inner.close()
    finally:
        store.close()
    print(f"✅ [{backend}] indexed display reads + page_base parity/incremental")


class _TargetJournalGuard:
    """event.targets 索引读取守卫：全量 iter_events/get_event 直接失败。"""

    def __init__(self, inner) -> None:
        self._inner = inner
        self.kind_calls = 0
        self.page_calls = 0
        self.seq_calls = 0

    def iter_events(self, *args, **kwargs):
        raise AssertionError("event.targets 不得调用全量 iter_events")

    def get_event(self, *args, **kwargs):
        raise AssertionError("event.targets 不得逐目标 get_event")

    def iter_events_by_kinds(self, *args, **kwargs):
        self.kind_calls += 1
        return self._inner.iter_events_by_kinds(*args, **kwargs)

    def page_user_turn_targets_before(self, *args, **kwargs):
        self.page_calls += 1
        return self._inner.page_user_turn_targets_before(*args, **kwargs)

    def seqs_by_ids(self, *args, **kwargs):
        self.seq_calls += 1
        return self._inner.seqs_by_ids(*args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._inner, name)


def _target_runtime(ctx: ContextManager, sid: str):
    from types import SimpleNamespace

    from deeparche.core.tools import ToolRegistry
    from deeparche.product.api import ProductRuntime
    from deeparche.product.api.commands import register_commands
    from deeparche.product.api.runtime import (
        CommandRuntime, CostRuntime, SessionLifecycle, SessionRuntime,
        WorkspaceAssembler,
    )

    reg = ToolRegistry()
    register_commands(reg)
    rt = object.__new__(ProductRuntime)
    rt.work_dir = str(ctx.event_journal.sessions_dir
                      if hasattr(ctx.event_journal, "sessions_dir") else ".")
    rt._generation = 1
    rt._session_id_override = sid
    rt.components = SimpleNamespace(context=ctx, tools=reg)
    rt._attachments = {}
    rt._controller_attachment_id = None
    rt._services = (WorkspaceAssembler(rt), SessionRuntime(rt),
                    CommandRuntime(rt), CostRuntime(rt),
                    SessionLifecycle(rt))
    return rt


def _assert_target_pages(rt, oracle: list[dict], *, tag: str) -> None:
    from deeparche.product.orch.completion_view import visible_event_page

    all_page = visible_event_page(oracle, limit=500)
    all_ids = [row[0] for row in all_page["rows"]]
    for limit in (1, 2, 3, 5):
        pages: list[list[tuple[str, str, str]]] = []
        before: int | None = None
        for _ in range(1000):
            got = rt.event_targets(limit=limit, before_seq=before)
            want = visible_event_page(
                oracle, limit=limit, before_seq=before)
            assert got == want, (tag, limit, before, got, want)
            pages.append(list(got["rows"]))
            if not got["has_more"]:
                assert got["next_before_seq"] is None, (tag, got)
                break
            nxt = got["next_before_seq"]
            assert nxt is not None and (before is None or nxt < before), (
                tag, before, nxt, got)
            before = nxt
        else:
            raise AssertionError(f"{tag}: 分页未终止")
        flat = [row for page in reversed(pages) for row in page]
        assert [row[0] for row in flat] == all_ids, (
            tag, limit, [row[0] for row in flat], all_ids)
    # 空/0 游标与非法参数 fail-visible
    assert rt.event_targets(limit=2, before_seq=0) == {
        "rows": [], "has_more": False, "next_before_seq": None}
    for bad in (0, -1, 501, True, "x"):
        try:
            rt.event_targets(limit=bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"{tag}: 非法 limit 未拒绝 {bad!r}")


def test_event_targets_indexed_reads(backend: str,
                                     factory: StoreFactory) -> None:
    """event.targets 索引分页与全量 visible_event_page 逐项等价（双后端）。"""
    store, _root = _make_store(factory, f"targets_{backend}")
    try:
        def _turn(ctx: ContextManager, text: str, seq_fix: list | None = None):
            ev = ctx.add_user(text)
            if seq_fix is not None:
                seq_fix.append(ev)
            ctx.add_assistant(Turn(role="assistant", parts=[
                Part(type="text", text=f"a-{text}")]))
            return ev

        # 场景 A：turn_meta/reclaim + reset 隐藏旧 12 轮，仅新 5 轮可见。
        sid = "targets_reset"
        journal = store.open_journal(sid)
        ctx = ContextManager("SYS")
        ctx.attach_event_journal(journal)
        ctx.ensure_epoch("SYS", [])
        old = [_turn(ctx, f"old{i}") for i in range(1, 13)]
        ctx.append_control("sys_turn_meta", {
            "target_event_id": old[1].event_id, "duration_ms": 5,
        }, critical=True)
        ctx.append_control("sys_reclaim", {
            "target_event_ids": [old[1].event_id], "note": " [reclaimed]",
        }, critical=True)
        ctx.reset_with_turns([])
        new = [_turn(ctx, f"new{i}") for i in range(1, 6)]
        ctx.flush_event_journal()
        oracle = list(journal.iter_events())
        guard = _TargetJournalGuard(journal)
        ctx.detach_event_journal()
        ctx.attach_event_journal(guard, sync=False)
        rt = _target_runtime(ctx, sid)
        assert not hasattr(rt, "_full_events_for_targets")
        rt._full_events = lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("event.targets 不得调用 _full_events"))
        try:
            _assert_target_pages(rt, oracle, tag=f"{backend}:reset")
            assert guard.kind_calls >= 1 and guard.page_calls >= 1, (
                backend, guard.kind_calls, guard.page_calls)
            got_ids = [row[0] for row in rt.event_targets(limit=50)["rows"]]
            assert got_ids == [ev.event_id for ev in new], (
                backend, got_ids)
        finally:
            del rt._full_events
            ctx.detach_event_journal()
            journal.close()

        # 场景 B：revert + branch 链；跨页跳过隐藏段 + 追加旧游标稳定。
        sid = "targets_branch"
        journal = store.open_journal(sid)
        ctx = ContextManager("SYS")
        ctx.attach_event_journal(journal)
        ctx.ensure_epoch("SYS", [])
        users = [_turn(ctx, f"u{i}") for i in range(1, 9)]
        ctx.append_control("sys_revert", {
            "target_event_id": users[1].event_id}, critical=True)
        mid = [_turn(ctx, f"mid{i}") for i in range(1, 3)]
        ctx.apply_branch_revert(users[3].event_id)
        tail_users = [_turn(ctx, f"v{i}") for i in range(1, 4)]
        ctx.flush_event_journal()
        oracle = list(journal.iter_events())
        guard = _TargetJournalGuard(journal)
        ctx.detach_event_journal()
        ctx.attach_event_journal(guard, sync=False)
        rt = _target_runtime(ctx, sid)
        rt._full_events = lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("event.targets 不得调用 _full_events"))
        try:
            _assert_target_pages(rt, oracle, tag=f"{backend}:branch")
            expected_visible = [
                ev.event_id for ev in (*users[:4], *tail_users)]
            got_ids = [row[0] for row in rt.event_targets(limit=50)["rows"]]
            assert got_ids == expected_visible, (
                backend, got_ids, expected_visible)
            assert not any(ev.event_id in got_ids for ev in mid)

            page = rt.event_targets(limit=2)
            cursor = page["next_before_seq"]
            assert cursor is not None
            old_older = rt.event_targets(limit=2, before_seq=cursor)
            appended = _turn(ctx, "appended")
            ctx.flush_event_journal()
            oracle2 = list(journal.iter_events())
            assert rt.event_targets(
                limit=2, before_seq=cursor) == old_older, (
                backend, "追加后旧 cursor 必须稳定")
            new_page = rt.event_targets(limit=2)
            assert new_page["rows"][-1][0] == appended.event_id, new_page
            _assert_target_pages(rt, oracle2, tag=f"{backend}:appended")
            assert guard.seq_calls >= 1, (backend, guard.seq_calls)
        finally:
            del rt._full_events
            ctx.detach_event_journal()
            journal.close()

        # 场景 C：空会话（仅 epoch 控制事件）。
        sid = "targets_empty"
        journal = store.open_journal(sid)
        ctx = ContextManager("SYS")
        ctx.attach_event_journal(journal)
        ctx.ensure_epoch("SYS", [])
        ctx.flush_event_journal()
        oracle = list(journal.iter_events())
        guard = _TargetJournalGuard(journal)
        ctx.detach_event_journal()
        ctx.attach_event_journal(guard, sync=False)
        rt = _target_runtime(ctx, sid)
        rt._full_events = lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("event.targets 不得调用 _full_events"))
        try:
            _assert_target_pages(rt, oracle, tag=f"{backend}:empty")
            assert rt.event_targets() == {
                "rows": [], "has_more": False, "next_before_seq": None}
        finally:
            del rt._full_events
            ctx.detach_event_journal()
            journal.close()
    finally:
        store.close()
    print(f"✅ [{backend}] event.targets 索引分页等价/无全量源/追加游标稳定")


def test_state_read_port_and_detail(backend: str,
                                    factory: StoreFactory) -> None:
    """轻量端口：load_detail 无事件读取 + latest_seq_of_kind/latest_event_ts。"""
    store, _root = _make_store(factory, f"state_{backend}")
    try:
        sid = _seed_session(store)
        detail = store.load_detail(sid)
        assert detail is not None, f"{backend}: load_detail 返回 None"
        assert detail["meta"].message_count == 2, detail["meta"]
        assert detail["meta"].count_is_estimate is False
        assert detail["checkpoint"] == {"baseline": "b"}
        assert store.load_detail("missing") is None

        ro = store.open_journal("state-missing", read_only=True)
        try:
            assert ro.latest_seq() is None
            assert ro.latest_seq_of_kind("sys_compaction") is None
            assert ro.latest_event_ts() is None
            for bad_kind in ("", None):
                try:
                    ro.latest_seq_of_kind(bad_kind)
                except ValueError:
                    pass
                else:
                    raise AssertionError(
                        f"{backend}: 非法 kind 未拒绝 {bad_kind!r}")
        finally:
            ro.close()

        raw = [
            {"event_id": "r1", "seq": 1, "kind": "epoch",
             "payload": {"system": "SYS"}, "ts": "t1"},
            _raw_turn(2, "user", "u", "r2"),
            {"event_id": "r3", "seq": 3, "kind": "sys_compaction",
             "payload": {"index": 1, "summary": "s1"}, "ts": "t3"},
            _raw_turn(4, "assistant", "a", "r4"),
            {"event_id": "r5", "seq": 5, "kind": "sys_compaction",
             "payload": {"index": 2, "summary": "s2"}, "ts": "t5"},
        ]
        _append_raw(store, "state-port", raw)
        ro = store.open_journal("state-port", read_only=True)
        try:
            assert ro.latest_seq() == 5
            assert ro.latest_seq_of_kind("sys_compaction") == 5
            assert ro.latest_seq_of_kind("epoch") == 1
            assert ro.latest_seq_of_kind("missing") is None
            assert ro.latest_event_ts() == "t5"
        finally:
            ro.close()
        raw_detail = store.load_detail("state-port")
        assert raw_detail is not None
        assert raw_detail["meta"].message_count == -1
        assert raw_detail["meta"].count_is_estimate is True
        assert raw_detail["checkpoint"] == {}
    finally:
        store.close()
    print(f"✅ [{backend}] 轻量状态端口（load_detail / kind seq / latest ts）")


def test_list_order_tie_break(backend: str, factory: StoreFactory) -> None:
    """list_sessions/scan_sessions 稳定排序：命名优先 + 时间倒序 + id 升序。"""
    from unittest import mock

    store, _root = _make_store(factory, f"order_{backend}")
    try:
        with mock.patch("time.time", return_value=1000.0):
            for sid in ("c", "a", "b"):
                _seed_session(store, sid)
            _seed_session(store, "z")
            assert store.set_name("z", "命名") is True
        expected = ["z", "a", "b", "c"]
        listed = [m.session_id for m in store.list_sessions()]
        assert listed == expected, (backend, listed)
        scanned = [m.session_id for m in store.scan_sessions().sessions]
        assert scanned == expected, (backend, scanned)
    finally:
        store.close()
    print(f"✅ [{backend}] list 稳定排序 tie-break（命名/时间/session_id）")


def test_clone_storage_contract(backend: str,
                                factory: StoreFactory) -> None:
    """clone_session_storage：head/prefix/边界/staging/失败清理/同语义合同。"""
    from unittest import mock

    store, _root = _make_store(factory, f"clone_{backend}")
    try:
        src = _seed_session(store, "clone-src")
        _append_raw(store, src, [
            _raw_turn(5, "user", "u2", "e5"),
            _raw_turn(6, "assistant", "a2", "e6"),
        ])
        ro = store.open_journal(src, read_only=True)
        try:
            src_events = list(ro.iter_events())
        finally:
            ro.close()
        assert [int(e["seq"]) for e in src_events] == [1, 2, 3, 5, 6]
        source_before = {
            e.rel: e.path.read_bytes() for e in store.session_entries(src)}
        schema_version = (
            DB_SCHEMA_VERSION if backend == "sqlite" else FILE_SCHEMA_VERSION)

        # head：完整克隆；目标可 list/load_window；源只读不变。
        head = store.clone_session_storage(src, "clone-head")
        assert head.source_id == src and head.target_id == "clone-head"
        assert head.through_seq is None
        assert head.events_copied == 5 and head.max_seq == 6
        assert head.source_head == 6
        assert head.schema_version == schema_version
        assert head.size_bytes > 0
        assert "clone-head" in {
            m.session_id for m in store.list_sessions()}
        ro = store.open_journal("clone-head", read_only=True)
        try:
            assert list(ro.iter_events()) == src_events
        finally:
            ro.close()
        loaded = store.load_window("clone-head")
        assert loaded is not None, f"{backend}: head 目标不可加载"
        assert [int(e["seq"]) for e in loaded["events"]] == [1, 2, 3, 5, 6]
        archive = loaded.get("event_archive")
        if archive is not None:
            archive.close()
        if backend == "sqlite":
            assert {p.name for p in (
                store.sessions_dir / "clone-head").iterdir()} == {
                    "session.db"}
        else:
            assert {p.name for p in (
                store.sessions_dir / "clone-head").iterdir()} == {
                    "events.jsonl", "session.json"}
        assert {e.rel: e.path.read_bytes()
                for e in store.session_entries(src)} == source_before, (
            f"{backend}: clone 不得修改源会话产物")

        # prefix 边界：0/首条/中间/不存在/次末/末条/越界。
        cases = ((0, []), (1, [1]), (2, [1, 2]), (3, [1, 2, 3]),
                 (4, [1, 2, 3]), (6, [1, 2, 3, 5, 6]),
                 (99, [1, 2, 3, 5, 6]))
        for through, expected in cases:
            target = f"clone-prefix-{through}"
            res = store.clone_session_storage(
                src, target, through_seq=through)
            assert res.through_seq == through
            assert res.events_copied == len(expected), (
                backend, through, res)
            assert res.max_seq == (expected[-1] if expected else 0)
            assert res.source_head == 6
            assert res.schema_version == schema_version
            ro = store.open_journal(target, read_only=True)
            try:
                got = list(ro.iter_events())
            finally:
                ro.close()
            want = [e for e in src_events if int(e["seq"]) <= through]
            assert got == want, (backend, through, got, want)
            assert [int(e["seq"]) for e in got] == expected
            if backend == "sqlite":
                assert {p.name for p in (
                    store.sessions_dir / target).iterdir()} == {
                        "session.db"}
            else:
                assert {p.name for p in (
                    store.sessions_dir / target).iterdir()} == {
                        "events.jsonl"}

        for bad in (-1, True, False, 1.5, "2"):
            try:
                store.clone_session_storage(
                    src, "clone-bad", through_seq=bad)
            except ValueError:
                pass
            else:
                raise AssertionError(
                    f"{backend}: 非法 through_seq 未拒绝 {bad!r}")
            assert not (store.sessions_dir / "clone-bad").exists()
        for bad_src, bad_dst in (
                ("", "clone-x"), ("../evil", "clone-x"),
                (src, "a/b"), (src, ".."), (src, "x\\y")):
            try:
                store.clone_session_storage(bad_src, bad_dst)
            except ValueError:
                pass
            else:
                raise AssertionError(
                    f"{backend}: 非法路径 id 未拒绝 "
                    f"{(bad_src, bad_dst)!r}")
            assert not (store.sessions_dir / "clone-x").exists()
        try:
            store.clone_session_storage("missing-src", "clone-missing")
        except FileNotFoundError:
            pass
        else:
            raise AssertionError(f"{backend}: 缺失源必须 fail-visible")

        # 目标已存在：拒绝且既有目标不变；staging 无残留。
        head_before = {
            e.rel: e.path.read_bytes()
            for e in store.session_entries("clone-head")}
        try:
            store.clone_session_storage(src, "clone-head")
        except FileExistsError:
            pass
        else:
            raise AssertionError(f"{backend}: 目标已存在必须拒绝")
        assert {e.rel: e.path.read_bytes()
                for e in store.session_entries("clone-head")} == head_before

        # 失败注入：staging 已构建后抛错 -> 目标不存在、staging 清理干净。
        if backend == "sqlite":
            patch_target = (
                "deeparche.orch.sqlite_session._validate_clone_sqlite_db")
        else:
            patch_target = (
                "deeparche.orch.session._publish_clone_directory")
        before_dirs = sorted(p.name for p in store.sessions_dir.iterdir())
        with mock.patch(patch_target,
                        side_effect=RuntimeError("injected")):
            try:
                store.clone_session_storage(src, "clone-fail")
            except RuntimeError as exc:
                assert "injected" in str(exc), exc
            else:
                raise AssertionError(f"{backend}: 注入失败未传播")
        assert not (store.sessions_dir / "clone-fail").exists()
        assert sorted(
            p.name for p in store.sessions_dir.iterdir()) == before_dirs
        assert not list(
            store.sessions_dir.parent.glob(".clone-staging-*")), (
            f"{backend}: staging 目录泄漏")

        # 隐藏 staging 目标（`.` 前缀）对 list/scan 不可见（半成品不可发现）。
        store.clone_session_storage(
            src, ".clone-stage-probe", through_seq=2)
        assert ".clone-stage-probe" not in {
            m.session_id for m in store.list_sessions()}
        assert ".clone-stage-probe" not in {
            m.session_id for m in store.scan_sessions().sessions}
        assert store.delete(".clone-stage-probe") is True

        # 产品补齐状态行后 prefix 目标成为正常可加载会话。
        store.save_index(
            "clone-prefix-2", system_prompt="SYS",
            checkpoint={"baseline": "b"}, cost_data={"schema": 2},
            message_count=2, count_is_estimate=False)
        loaded = store.load_window("clone-prefix-2")
        assert loaded is not None, f"{backend}: 补齐状态后 prefix 不可加载"
        assert [int(e["seq"]) for e in loaded["events"]] == [1, 2]
        archive = loaded.get("event_archive")
        if archive is not None:
            archive.close()
        assert {e.rel: e.path.read_bytes()
                for e in store.session_entries(src)} == source_before
    finally:
        store.close()
    print(f"✅ [{backend}] clone_session_storage：head/prefix/边界/失败清理"
          " + 源只读")


def test_finalize_staged_contract(backend: str,
                                  factory: StoreFactory) -> None:
    """staging → 最终 sid 原子发布：隐藏/可见性/失败不覆盖/参数校验。"""
    from unittest import mock
    store, _root = _make_store(factory, f"finalize_{backend}")
    try:
        src = _seed_session(store, "fin-src")
        staging = ".fin-stage"
        store.clone_session_storage(src, staging)
        assert staging not in {m.session_id for m in store.list_sessions()}
        assert staging not in {
            m.session_id for m in store.scan_sessions().sessions}
        final = "fin-target"
        if backend == "sqlite":
            import sqlite3
            db = store.sessions_dir / staging / "session.db"
            conn = sqlite3.connect(str(db))
            try:
                conn.execute("PRAGMA foreign_keys = OFF")
                conn.execute(
                    "UPDATE session_meta SET session_id = ? "
                    "WHERE session_id = ?", (final, src))
                conn.execute(
                    "UPDATE session_state SET session_id = ? "
                    "WHERE session_id = ?", (final, src))
                conn.execute(
                    "UPDATE session_derived SET session_id = ? "
                    "WHERE session_id = ?", (final, src))
                conn.commit()
            finally:
                conn.close()
        else:
            store.save_index(
                staging, system_prompt="SYS",
                checkpoint={"baseline": "b"}, cost_data={"schema": 2},
                message_count=2, count_is_estimate=False)
        # 发布 rename 失败：最终 sid 不可见、staging 保留（调用方可清理/重试）。
        patch_target = (
            "deeparche.orch.sqlite_session._publish_clone_directory"
            if backend == "sqlite"
            else "deeparche.orch.session._publish_clone_directory")
        with mock.patch(
                patch_target,
                side_effect=RuntimeError("injected-finalize")):
            try:
                store.finalize_cloned_session(staging, final)
            except RuntimeError as exc:
                assert "injected-finalize" in str(exc), exc
            else:
                raise AssertionError(f"{backend}: 注入发布失败未传播")
        assert (store.sessions_dir / staging).is_dir()
        assert not (store.sessions_dir / final).exists()
        assert final not in {m.session_id for m in store.list_sessions()}
        store.finalize_cloned_session(staging, final)
        assert not (store.sessions_dir / staging).exists()
        assert final in {m.session_id for m in store.list_sessions()}
        assert final in {m.session_id for m in store.scan_sessions().sessions}
        meta = next(m for m in store.list_sessions()
                    if m.session_id == final)
        assert meta.message_count == 2, (backend, meta)
        loaded = store.load_window(final)
        assert loaded is not None, f"{backend}: finalize 后目标不可加载"
        try:
            assert [int(e["seq"]) for e in loaded["events"]] == [1, 2, 3]
        finally:
            archive = loaded.get("event_archive")
            if archive is not None:
                archive.close()
        if backend == "sqlite":
            import json as _json
            meta_cache = _json.loads(
                (store.sessions_dir / final / "session.meta.json")
                .read_text(encoding="utf-8"))
            assert meta_cache["session_id"] == final, meta_cache
        else:
            import json as _json
            idx = _json.loads(
                (store.sessions_dir / final / "session.json")
                .read_text(encoding="utf-8"))
            assert idx["meta"]["session_id"] == final, idx
        for bad in ("", "../escape", ".."):
            try:
                store.finalize_cloned_session(bad, "fin-bad")
            except ValueError:
                pass
            else:
                raise AssertionError(f"{backend}: 非法 staging id 必须拒绝")
        try:
            store.finalize_cloned_session("missing-stage", "fin-missing")
        except FileNotFoundError:
            pass
        else:
            raise AssertionError(f"{backend}: 缺失 staging 必须 fail-visible")
        try:
            store.finalize_cloned_session(final, final)
        except ValueError:
            pass
        else:
            raise AssertionError(f"{backend}: staging==target 必须拒绝")
        staging2 = ".fin-stage2"
        store.clone_session_storage(src, staging2)
        try:
            store.finalize_cloned_session(staging2, final)
        except FileExistsError:
            pass
        else:
            raise AssertionError(f"{backend}: 目标已存在必须拒绝")
        assert (store.sessions_dir / staging2).is_dir()
        assert store.delete(staging2) is True
        if backend == "sqlite":
            import sqlite3
            from deeparche.orch.session import SessionCloneError
            staging_fk = ".fin-fk-stage"
            final_fk = "fin-fk-target"
            store.clone_session_storage(src, staging_fk)
            db_fk = store.sessions_dir / staging_fk / "session.db"
            conn = sqlite3.connect(str(db_fk))
            try:
                conn.execute("PRAGMA foreign_keys = OFF")
                for table in ("session_meta", "session_state",
                              "session_derived"):
                    conn.execute(
                        f"UPDATE {table} SET session_id = ? "
                        "WHERE session_id = ?", (final_fk, src))
                conn.execute(
                    "INSERT INTO session_state "
                    "(session_id, system_prompt, system_spec_json, "
                    " checkpoint_json) VALUES (?, ?, ?, ?)",
                    ("ghost-session", "S", "{}", "{}"))
                conn.commit()
            finally:
                conn.close()
            try:
                store.finalize_cloned_session(staging_fk, final_fk)
            except SessionCloneError as exc:
                assert "外键" in str(exc), exc
            else:
                raise AssertionError("sqlite: FK 违规 staging 必须拒绝发布")
            assert (store.sessions_dir / staging_fk).is_dir()
            assert not (store.sessions_dir / final_fk).exists()
            assert final_fk not in {
                m.session_id for m in store.list_sessions()}
            assert store.delete(staging_fk) is True
    finally:
        store.close()
    print(f"✅ [{backend}] finalize_cloned_session：隐藏 staging/原子发布/"
          "失败不覆盖/参数校验")


def test_writer_lease_port(backend: str, factory: StoreFactory) -> None:
    """writer lease 归属存储层；只读 journal 拒绝写租约。"""
    store, _root = _make_store(factory, f"lease_{backend}")
    try:
        sid = _seed_session(store, "leased")
        lease = store.acquire_writer(sid, "contract-owner")
        assert store.writer_lease(sid) is not None, (
            f"{backend}: acquire_writer 后 writer_lease 为空")
        journal = store.open_journal(sid, lease=lease)
        journal.close()
        try:
            store.open_journal(sid, read_only=True, lease=lease)
        except ValueError:
            pass
        else:
            raise AssertionError(
                f"{backend}: 只读 journal 必须拒绝写租约")
        store.release_writer(sid, "contract-owner")
        assert store.writer_lease(sid) is None, "release 后仍持有租约"
    finally:
        store.close()
    print(f"✅ [{backend}] writer lease 端口 + 只读 journal 拒绝租约")


def test_writer_lease_owner_contract(backend: str,
                                     factory: StoreFactory) -> None:
    """owner-bound writer lease（OUT-000875 C1）：同 owner 幂等、异 owner busy、
    错 owner release 不释放且可见、release 一次真释放后再 release no-op、
    close 无条件清理 owner 表；owner token 仅内存不写 writer.json。"""
    store, root = _make_store(factory, f"owner_{backend}")
    lease_a = None
    lease_d = None
    try:
        sid = _seed_session(store, "owned")
        op = owner_path(store.sessions_dir, sid)
        lease_a = store.acquire_writer(sid, "owner-A")
        raw_after_acquire = op.read_text(encoding="utf-8")
        assert "owner-A" not in raw_after_acquire, "owner token 不得写入 writer.json"
        epoch = lease_a.writer_epoch
        same = store.acquire_writer(sid, "owner-A")
        assert same is lease_a, f"{backend}: 同 owner 重入应返回同一 lease 对象"
        assert lease_a.writer_epoch == epoch, "同 owner 重入不得递增 writer_epoch"
        assert op.read_text(encoding="utf-8") == raw_after_acquire, (
            "同 owner 重入不得改写锁产物/重取 OS 锁")
        assert lease_is_held(store.sessions_dir, sid) is True
        assert store.writer_lease(sid) is lease_a
        # 另一 store（同进程）OS 写租约仍 busy，原 owner1 租约不变
        other = factory(root)
        try:
            try:
                other.acquire_writer(sid, "owner-other-store")
            except SessionBusy:
                pass
            else:
                raise AssertionError(
                    f"{backend}: 另一 store 活跃时 acquire 必须 OS busy")
            assert other.writer_lease(sid) is None
        finally:
            other.close()
        assert lease_a.active and store.writer_lease(sid) is lease_a
        try:
            store.acquire_writer(sid, "owner-B")
        except SessionBusy as exc:
            assert isinstance(exc, SessionOwnerBusy), (
                f"{backend}: 同 store 异 owner 应为 SessionBusy 子类")
            assert "另一个运行实例" in str(exc) and "另一个进程" not in str(exc), exc
            assert exc.session_id == sid
        else:
            raise AssertionError(f"{backend}: 异 owner acquire 必须 busy")
        assert store.writer_lease(sid) is lease_a
        try:
            store.release_writer(sid, "owner-B")
        except WriterOwnerMismatch as exc:
            assert isinstance(exc, SessionLeaseError) and isinstance(exc, RuntimeError)
            assert "owner 不匹配" in str(exc) or "拒绝" in str(exc), exc
        else:
            raise AssertionError(f"{backend}: 错 owner release 必须可见报错")
        assert lease_a.active is True
        assert store.writer_lease(sid) is lease_a
        assert lease_is_held(store.sessions_dir, sid) is True
        for bad in ("", "   ", None):
            for call in (lambda b=bad: store.acquire_writer(sid, b),
                         lambda b=bad: store.release_writer(sid, b)):
                try:
                    call()
                except ValueError:
                    pass
                else:
                    raise AssertionError(
                        f"{backend}: 空/缺失 owner={bad!r} 必须 fail-visible")
        store.release_writer(sid, "owner-A")
        assert lease_a.active is False, "owner 匹配 release 应真释放"
        assert store.writer_lease(sid) is None
        assert lease_is_held(store.sessions_dir, sid) is False
        store.release_writer(sid, "owner-A")   # 再次 release 幂等 no-op
        store.release_writer(sid, "owner-B")   # 无 active 时任何 owner no-op
        lease_c = store.acquire_writer(sid, "owner-C")
        assert lease_c.writer_epoch > epoch, (
            f"{backend}: 新 owner 取得应递增 writer_epoch")
        store.release_writer(sid, "owner-C")
        # SessionStore.close：无条件释放本 store 全部租约并清 owner 记录
        lease_d = store.acquire_writer(sid, "owner-D")
        store.close()
        assert lease_d.active is False
        assert lease_is_held(store.sessions_dir, sid) is False
        store2 = factory(root)
        try:
            lease_e = store2.acquire_writer(sid, "owner-E")
            assert lease_e is not None and lease_e.active
            store2.release_writer(sid, "owner-E")
        finally:
            store2.close()
        assert lease_d.active is False
    finally:
        try:
            store.close()
        except Exception:                                   # noqa: BLE001
            pass
    print(f"✅ [{backend}] owner lease 契约：同 owner 幂等/异 owner busy/"
          "错 owner release 可见/再 release 幂等/close 清 owner")


def test_writer_lease_owner_multithread_atomic(backend: str,
                                               factory: StoreFactory) -> None:
    """多线程不同 owner 同时 acquire 空闲 session：恰一个成功，其余 busy
    （store 侧原子判定——不靠预检/不产生两个 lease）。"""
    store, _root = _make_store(factory, f"owner_mt_{backend}")
    try:
        sid = _seed_session(store, "mt")
        n = 4
        barrier = threading.Barrier(n)
        results: list[tuple[str, object]] = []
        lock = threading.Lock()

        def _worker(idx: int) -> None:
            owner = f"thread-owner-{idx}"
            barrier.wait(timeout=10)
            try:
                lease = store.acquire_writer(sid, owner)
                with lock:
                    results.append(("ok", (owner, lease)))
            except SessionBusy as exc:
                with lock:
                    results.append(("busy", (owner, type(exc).__name__)))

        threads = [threading.Thread(target=_worker, args=(i,))
                   for i in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)
            assert not t.is_alive(), "多线程 acquire 线程未结束"
        ok = [x for x in results if x[0] == "ok"]
        busy = [x for x in results if x[0] == "busy"]
        assert len(ok) == 1 and len(busy) == n - 1, results
        winner_owner, winner_lease = ok[0][1]
        assert store.writer_lease(sid) is winner_lease
        assert lease_is_held(store.sessions_dir, sid) is True
        store.release_writer(sid, winner_owner)
        assert store.writer_lease(sid) is None
        assert lease_is_held(store.sessions_dir, sid) is False
    finally:
        store.close()
    print(f"✅ [{backend}] 多线程异 owner 原子 acquire：恰 1 成功/其余 busy")


def test_ensure_journal_owner_contract(backend: str,
                                       factory: StoreFactory) -> None:
    """ensure_session_journal owner 约定（C1）：无 owner fail-visible、同 owner
    幂等不重取/不增 epoch、不同 owner busy、失败按同 owner 释放清理、带 lease 直用。"""
    from deeparche.orch.session_journal import ensure_session_journal

    store, _root = _make_store(factory, f"ensure_owner_{backend}")
    ctx = ContextManager("SYS")
    ctx2 = ContextManager("SYS")
    ctx3 = ContextManager("SYS")
    ctx4 = ContextManager("SYS")
    try:
        for bad in (None, "", "   "):
            try:
                ensure_session_journal(ctx, store, "ej1", owner_id=bad)
            except (ValueError, RuntimeError) as exc:
                assert "owner" in str(exc).lower(), exc
            else:
                raise AssertionError(
                    f"{backend}: 无 owner 需 acquire 必须 fail-visible")
        assert ctx.event_journal is None
        assert store.writer_lease("ej1") is None
        assert lease_is_held(store.sessions_dir, "ej1") is False

        j = ensure_session_journal(ctx, store, "ej1", owner_id="root-X")
        lease = store.writer_lease("ej1")
        assert j is not None and lease is not None
        op = owner_path(store.sessions_dir, "ej1")
        raw_before = op.read_text(encoding="utf-8")
        epoch = lease.writer_epoch
        again = ensure_session_journal(ctx, store, "ej1", owner_id="root-X")
        assert again is j
        assert store.writer_lease("ej1") is lease
        assert lease.writer_epoch == epoch
        assert op.read_text(encoding="utf-8") == raw_before, (
            "同 turn/装配重复 ensure 不得重取 OS 锁/改写 writer.json")

        try:
            ensure_session_journal(ctx2, store, "ej1", owner_id="root-Y")
        except SessionBusy as exc:
            assert isinstance(exc, SessionOwnerBusy), (
                f"{backend}: 同 store 异 owner ensure 应 busy")
        else:
            raise AssertionError(f"{backend}: 异 owner ensure 必须 busy")
        assert ctx2.event_journal is None
        assert ctx.event_journal is j
        assert store.writer_lease("ej1") is lease

        def _fail_attach(journal, *, sync=True):
            raise RuntimeError("attach boom")

        ctx3.attach_event_journal = _fail_attach
        try:
            ensure_session_journal(ctx3, store, "ej2", owner_id="root-Z")
        except RuntimeError as exc:
            assert "attach boom" in str(exc)
        else:
            raise AssertionError(f"{backend}: attach 失败必须抛出")
        assert ctx3.event_journal is None
        assert store.writer_lease("ej2") is None, (
            "ensure 失败清理必须按同 owner 释放新建租约")
        assert lease_is_held(store.sessions_dir, "ej2") is False
        # owner 表已清理：不同 owner 可取得 ej2
        l2 = store.acquire_writer("ej2", "root-W")
        assert l2 is not None and l2.active
        store.release_writer("ej2", "root-W")

        l3 = store.acquire_writer("ej3", "root-L")
        j3 = ensure_session_journal(ctx4, store, "ej3", lease=l3)
        assert j3 is not None and store.writer_lease("ej3") is l3
        j3.close()
        assert store.writer_lease("ej3") is l3, (
            "带 lease 直用：ensure/journal 成功不释放调用方租约")
        store.release_writer("ej3", "root-L")
        j3.close()
    finally:
        for c in (ctx, ctx2, ctx3, ctx4):
            jr = getattr(c, "event_journal", None)
            if jr is not None:
                try:
                    jr.close()
                except Exception:                           # noqa: BLE001
                    pass
        store.close()
    print(f"✅ [{backend}] ensure owner：无 owner 可见失败/重复幂等不增 epoch/"
          "异 owner busy/失败同 owner 清理/带 lease 不释放")


def test_file_clone_raw_bytes_and_extra_entries() -> None:
    """File clone：raw 行字节保留；head 复制 session.json；不复制 extra 产物。"""
    import json
    root = Path(tempfile.mkdtemp(prefix="store_contract_file_clone_"))
    state_dir = root / "sessions" / "fsrc" / ".state"

    def _extra(sessions_dir: Path, sid: str):
        del sessions_dir
        if sid != "fsrc" or not state_dir.is_dir():
            return []
        return [(p.relative_to(root / "sessions").as_posix(), p)
                for p in sorted(state_dir.rglob("*")) if p.is_file()]

    store = FileSessionStore(root / "sessions", extra_entries=_extra)
    try:
        d = store.sessions_dir / "fsrc"
        d.mkdir(parents=True)
        lines = [
            b'{"event_id":"e1","seq":1,"kind":"epoch",'
            b'"payload":{"system":"SYS"},"ts":"t1"}\n',
            (json.dumps(
                {"event_id": "e2", "seq": 2, "kind": "turn",
                 "payload": {"turn": {"role": "user", "event_id": "e2",
                                      "parts": [{"type": "text",
                                                 "text": "中文"}]}},
                 "ts": "t2"}, ensure_ascii=True,
                separators=(",", ":")) + "\n").encode("utf-8"),
            (json.dumps(
                {"event_id": "e5", "seq": 5, "kind": "turn",
                 "payload": {"turn": {"role": "assistant",
                                      "event_id": "e5",
                                      "parts": [{"type": "text",
                                                 "text": "ok"}]}},
                 "ts": "t5"}, ensure_ascii=False) + "\n").encode("utf-8"),
        ]
        (d / "events.jsonl").write_bytes(b"".join(lines))
        state_dir.mkdir()
        (state_dir / "x.json").write_text('{"v":1}', encoding="utf-8")
        store.save_index(
            "fsrc", system_prompt="SYS", checkpoint={"baseline": "b"},
            cost_data={"schema": 2}, message_count=2,
            count_is_estimate=False)
        src_events_bytes = (d / "events.jsonl").read_bytes()
        src_index_bytes = (d / "session.json").read_bytes()

        head = store.clone_session_storage("fsrc", "fhead")
        assert head.through_seq is None and head.events_copied == 3
        assert head.max_seq == 5 and head.source_head == 5
        assert head.schema_version == FILE_SCHEMA_VERSION
        target = store.sessions_dir / "fhead"
        assert {p.name for p in target.iterdir()} == {
            "events.jsonl", "session.json"}
        assert (target / "events.jsonl").read_bytes() == src_events_bytes
        assert (target / "session.json").read_bytes() == src_index_bytes
        assert not (target / ".state").exists(), "不得复制 extra/sidecar"
        loaded = store.load_window("fhead")
        assert loaded is not None
        loaded["event_archive"].close()

        pref = store.clone_session_storage("fsrc", "fpre", through_seq=3)
        assert pref.events_copied == 2 and pref.max_seq == 2
        assert pref.source_head == 5
        pref_dir = store.sessions_dir / "fpre"
        assert {p.name for p in pref_dir.iterdir()} == {"events.jsonl"}
        assert (pref_dir / "events.jsonl").read_bytes() == b"".join(
            lines[:2]), "prefix 必须保留原始行字节且不包含 >N 事件"
        assert (d / "events.jsonl").read_bytes() == src_events_bytes
        assert (d / "session.json").read_bytes() == src_index_bytes
        assert (state_dir / "x.json").is_file()
        print("✅ File clone：raw 行字节保留 + 不复制 extra 产物")
    finally:
        store.close()


def test_ensure_session_journal_requires_port() -> None:
    """平台 helper 只经存储端口建 journal；无 open_journal fail-visible。"""
    from deeparche.orch.session_journal import ensure_session_journal

    ctx = ContextManager("SYS")
    fake = SimpleNamespace(sessions_dir=Path(tempfile.mkdtemp(
        prefix="store_contract_fake_")))
    try:
        ensure_session_journal(ctx, fake, "s1")
    except RuntimeError as exc:
        assert "open_journal" in str(exc), exc
    else:
        raise AssertionError("缺 open_journal 的存储必须 fail-visible")
    assert ctx.event_journal is None, "失败路径不得挂载 journal"
    print("✅ ensure_session_journal 只经 open_journal 端口（缺失 fail-visible）")


def _journal_import_offenders(path: Path) -> list[str]:
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    bad: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.module == "deeparche.orch.event_journal":
                for alias in node.names:
                    if alias.name == "EventJournal":
                        bad.append(f"{path.name}:{node.lineno} 导入 EventJournal")
        elif isinstance(node, ast.Call):
            fn = node.func
            if isinstance(fn, ast.Name) and fn.id == "EventJournal":
                bad.append(f"{path.name}:{node.lineno} 构造 EventJournal")
            elif isinstance(fn, ast.Attribute) and fn.attr == "EventJournal":
                bad.append(f"{path.name}:{node.lineno} 构造 EventJournal")
    return bad


def test_product_has_no_concrete_event_journal() -> None:
    """import 边界：product 不得直接 import/构造 concrete EventJournal。"""
    offenders: list[str] = []
    for path in sorted(PRODUCT_ROOT.rglob("*.py")):
        offenders.extend(_journal_import_offenders(path))
    assert not offenders, (
        "product 必须经 SessionStore.open_journal 获取 EventJournalPort："
        + "；".join(offenders))
    print("✅ product 无 concrete EventJournal import/构造（端口边界）")


def test_file_clone_exception_contract() -> None:
    """File clone/finalize 异常合同：损坏事件/索引 fail-visible 且无半成品。"""
    from deeparche.orch.event_journal import EventLogCorrupt
    from deeparche.orch.session import (
        FileSessionStore,
        SessionCloneError,
        SessionIndexUnsupported,
    )

    root = Path(tempfile.mkdtemp(prefix="store_contract_file_exc_"))
    store = FileSessionStore(root / "sessions")
    try:
        src = _seed_session(store, "ex-src")
        src_dir = store.sessions_dir / src
        ev_path = src_dir / "events.jsonl"
        idx_path = src_dir / "session.json"
        src_before = {
            e.rel: e.path.read_bytes()
            for e in store.session_entries(src)
        }
        original_events = ev_path.read_bytes()
        lines = original_events.splitlines(keepends=True)
        bad_events = b"{not-json}\n" + b"".join(lines[1:])
        ev_path.write_bytes(bad_events)
        for through in (None, 2):
            target = f"ex-bad-{through}"
            try:
                store.clone_session_storage(
                    src, target, through_seq=through)
            except EventLogCorrupt:
                pass
            else:
                raise AssertionError(
                    f"损坏 events 应 EventLogCorrupt（through={through}）")
            assert not (store.sessions_dir / target).exists()
            assert not list(store.sessions_dir.parent.glob(
                ".clone-staging-*"))
            assert ev_path.read_bytes() == bad_events
        ev_path.write_bytes(original_events)
        original_idx = idx_path.read_bytes()
        bad_indexes = (
            b"{bad",
            b"[]",
            b'{"format":"session-index","meta":[]}',
            b'{"format":"session-index","meta":{}}',
            b'{"format":"other","meta":{"count_is_estimate":false}}',
        )
        for i, bad_idx in enumerate(bad_indexes):
            idx_path.write_bytes(bad_idx)
            try:
                store.clone_session_storage(src, f"ex-bad-idx-{i}")
            except SessionIndexUnsupported:
                pass
            else:
                raise AssertionError(
                    f"损坏源索引应 SessionIndexUnsupported：{bad_idx!r}")
            assert not (store.sessions_dir / f"ex-bad-idx-{i}").exists()
            assert not list(store.sessions_dir.parent.glob(
                ".clone-staging-*"))
        idx_path.write_bytes(original_idx)
        for i, bad_idx in enumerate(bad_indexes):
            staging = f".ex-fin-{i}"
            final = f"ex-fin-target-{i}"
            store.clone_session_storage(src, staging)
            (store.sessions_dir / staging / "session.json").write_bytes(
                bad_idx)
            try:
                store.finalize_cloned_session(staging, final)
            except SessionCloneError:
                pass
            else:
                raise AssertionError(
                    f"损坏 staging 索引应 SessionCloneError：{bad_idx!r}")
            assert (store.sessions_dir / staging).is_dir()
            assert not (store.sessions_dir / final).exists()
            assert store.delete(staging) is True
        assert {
            e.rel: e.path.read_bytes()
            for e in store.session_entries(src)
        } == src_before
    finally:
        store.close()
    print("✅ File clone/finalize 异常合同：损坏事件/索引 fail-visible"
          " + 无半成品")


def _seed_typed_source(store: SessionStore,
                       sid: str = "typed-src") -> str:
    ctx = ContextManager("SYS")
    journal = store.open_journal(sid)
    ctx.attach_event_journal(journal)
    ctx.ensure_epoch("SYS", [])
    ctx.add_user("use task")
    ctx.add_assistant(Turn(role="assistant", parts=[Part(
        type="tool_call", tool_call_id="c1", tool_name="task",
        tool_arguments={"prompt": "x"})]))
    ctx.add_tool_result(
        "c1", "task",
        '<probe_result status="ok" session="old-child">done'
        '</probe_result>')
    ctx.append_control("sys_typed_probe", {
        "session_id": "old-child", "subagent_id": "old-child",
        "status": "ok", "depth": 1, "usage": None, "cost": None},
        critical=True)
    ctx.flush_event_journal()
    journal.close()
    store.save_index(
        sid, name="typed source", system_prompt="SYS",
        system_spec={"model": "fake"},
        checkpoint={"baseline": "b"},
        cost_data={"schema": 2, "marker": "src"},
        message_count=3, count_is_estimate=False,
        role="assistant", last_active=123.0)
    return sid


def _snapshot_from_store(store: SessionStore, sid: str,
                         target: str) -> SessionSnapshot:
    snap = copy.deepcopy(store.read_staged_snapshot(sid, source_id=sid))
    snap.meta.session_id = target
    return snap


def _sqlite_payloads(db_path: Path) -> dict[str, str]:
    conn = sqlite3.connect(str(db_path))
    try:
        return {str(row[0]): str(row[1]) for row in conn.execute(
            "SELECT event_id, payload_json FROM events")}
    finally:
        conn.close()


def test_public_meta_derivation() -> None:
    cp_primary = {}
    ident = derive_session_identity(cp_primary)
    assert isinstance(ident, SessionIdentity)
    assert ident.agent_kind == "primary"
    assert ident.parent_session_id == "" and ident.depth == 0
    cp_sub = {"agent_type": "subagent", "parent": "p", "root": "r",
              "lineage": ["p", "c"], "agent": "helper"}
    ident = derive_session_identity(cp_sub)
    assert (ident.agent_kind, ident.parent_session_id,
            ident.root_session_id, ident.depth,
            ident.agent) == ("subagent", "p", "r", 2, "helper")
    ident = derive_session_identity({
        "agent_type": "subagent", "parent": "p"})
    assert ident.root_session_id == "p" and ident.depth == 1
    fork = derive_session_fork({
        "parent_session_id": "p", "root_session_id": "r",
        "from_event_id": "e1", "from_seq": 3, "name": "fn"})
    assert isinstance(fork, SessionFork)
    assert (fork.fork_parent_session_id, fork.fork_root_session_id,
            fork.forked_from_event_id, fork.forked_at_seq,
            fork.fork_name) == ("p", "r", "e1", 3, "fn")
    assert derive_session_fork(None) == SessionFork()
    assert derive_session_identity(None) == SessionIdentity()
    assert derive_session_fork({}) == SessionFork()
    assert validate_session_id(".stage-1") == ".stage-1"
    assert len(new_session_id()) == 12
    for bad in ("", ".", "..", "a/b", "a\\b", "x\x00"):
        try:
            validate_session_id(bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"非法 session_id 未拒绝：{bad!r}")
    cost = rebuild_cost_data({}, [], preserve_cache_on_empty=False,
                             include_keepalive=False)
    assert cost.get("schema") == 2
    assert SessionSnapshotWrite is SessionSnapshot
    print("✅ 公开 SessionMeta 派生/安全 id/成本重建表面")


def test_storage_public_surface(backend: str, factory: StoreFactory) -> None:
    store, _root = _make_store(factory, f"storage_{backend}")
    try:
        sid = _seed_typed_source(store, "surface-1")
        layout = store.session_layout(sid)
        assert isinstance(layout, SessionLayout)
        assert layout.exists and layout.native
        assert layout.attachments_dir.parent == layout.session_dir
        assert layout.session_dir.name == sid
        inspection = store.inspect_session_storage(sid)
        assert isinstance(inspection, SessionStorageInspection)
        assert inspection.backend == backend
        assert inspection.meta_cache == "ok"
        validated = store.validate_session_storage(sid)
        assert validated.backend == backend
        try:
            store.validate_session_storage(sid, expected_id="other")
        except SessionCloneError:
            pass
        else:
            raise AssertionError("expected_id 不匹配未 fail-visible")
        missing = store.session_layout("missing-x")
        assert not missing.exists and not missing.native
        assert store.inspect_session_storage(
            "missing-x").backend == "missing"
        try:
            store.validate_session_storage("missing-x")
        except FileNotFoundError:
            pass
        else:
            raise AssertionError("缺失会话未 fail-visible")
        store.save_index(
            sid, system_prompt="SYS", checkpoint={"baseline": "b"},
            cost_data={"schema": 2}, message_count=3,
            count_is_estimate=False)
        assert store.load_detail(sid)["meta"].role == "assistant"
        store.update_session_meta(sid, role="user", last_active=321.0)
        detail = store.load_detail(sid)
        assert detail["meta"].role == "user"
        assert abs(detail["meta"].last_active - 321.0) < 1e-6
        sync_meta = store.session_layout(sid).session_dir / META_FILENAME
        if backend == "sqlite":
            assert inspection.db_schema_version == DB_SCHEMA_VERSION
            assert inspection.user_version == DB_SCHEMA_VERSION
            assert sync_meta.is_file()
            sync_meta.unlink()
            assert store.inspect_session_storage(
                sid).meta_cache == "missing"
            assert store.repair_meta_cache(sid) is True
            assert store.inspect_session_storage(sid).meta_cache == "ok"
            assert store.repair_meta_cache(sid) is False
            sync_meta.write_text("not json", encoding="utf-8")
            assert store.inspect_session_storage(
                sid).meta_cache == "invalid"
            assert store.repair_meta_cache(sid) is True
            assert store.inspect_session_storage(sid).meta_cache == "ok"
            legacy = store.sessions_dir / "legacy-1"
            legacy.mkdir(parents=True)
            (legacy / "events.jsonl").write_text(
                json.dumps({"event_id": "e1", "seq": 1, "kind": "epoch",
                            "payload": {"system": "S"}, "ts": "t"}) + "\n",
                encoding="utf-8")
            (legacy / "session.json").write_text(json.dumps({
                "format": "session-index",
                "meta": {"session_id": "legacy-1", "role": "default",
                         "created_at": 1.0, "last_active": 1.0,
                         "message_count": 1,
                         "count_is_estimate": False, "name": ""},
                "system_prompt": "S", "cost_data": {}, "checkpoint": {},
            }), encoding="utf-8")
            legacy_layout = store.session_layout("legacy-1")
            assert legacy_layout.legacy_file
            assert store.inspect_session_storage(
                "legacy-1").backend == "legacy"
            try:
                store.validate_session_storage("legacy-1")
            except SessionIndexUnsupported:
                pass
            else:
                raise AssertionError("legacy 会话未 fail-visible")
        else:
            assert inspection.db_schema_version is None
            assert store.repair_meta_cache(sid) is False
        print(f"✅ [{backend}] layout/inspect/validate/repair/save_index"
              " role/last_active")
    finally:
        store.close()


def test_typed_snapshot_and_meta_update(backend: str,
                                        factory: StoreFactory) -> None:
    store, _root = _make_store(factory, f"typed_{backend}")
    try:
        sid = _seed_typed_source(store, "typed-1")
        before = len(list(store.open_journal(
            sid, read_only=True).iter_events()))
        detail = store.load_detail(sid)
        snap = _snapshot_from_store(store, sid, sid)
        snap.meta.name = "typed"
        snap.meta.role = "user"
        snap.meta.last_active = 456.0
        snap.meta.message_count = 5
        snap.meta.count_is_estimate = True
        snap.state.system_prompt = "TYPED"
        snap.state.system_spec = {"typed": 1}
        snap.state.checkpoint = {"baseline": "b", "typed": True}
        snap.derived.cost_data = {"schema": 2, "marker": "typed"}
        store.write_session_snapshot(sid, snap)
        detail = store.load_detail(sid)
        written = store.read_staged_snapshot(sid, source_id=sid)
        assert detail["meta"].name == "typed"
        assert detail["meta"].role == "user"
        assert abs(detail["meta"].last_active - 456.0) < 1e-6
        assert detail["meta"].message_count == 5
        assert detail["meta"].count_is_estimate is True
        assert written.state.system_prompt == "TYPED"
        assert written.state.system_spec == {"typed": 1}
        assert written.state.checkpoint == {"baseline": "b", "typed": True}
        assert written.derived.cost_data == {"schema": 2, "marker": "typed"}
        after = len(list(store.open_journal(
            sid, read_only=True).iter_events()))
        assert before == after, "typed A/B/D 写入不得改事件真源"
        store.update_session_meta(
            sid, name="renamed", role="tool", last_active=789.0,
            message_count=6, count_is_estimate=False)
        detail = store.load_detail(sid)
        written = store.read_staged_snapshot(sid, source_id=sid)
        assert detail["meta"].name == "renamed"
        assert detail["meta"].role == "tool"
        assert abs(detail["meta"].last_active - 789.0) < 1e-6
        assert detail["meta"].message_count == 6
        assert detail["meta"].count_is_estimate is False
        assert written.state.checkpoint == {"baseline": "b", "typed": True}
        assert written.derived.cost_data == {"schema": 2, "marker": "typed"}
        for kwargs in ({"message_count": True},
                       {"last_active": "x"},
                       {"count_is_estimate": 1},
                       {"name": 3}):
            try:
                store.update_session_meta(sid, **kwargs)
            except ValueError:
                pass
            else:
                raise AssertionError(f"非法局部更新未拒绝：{kwargs}")
        if backend == "file":
            bad = _snapshot_from_store(store, sid, sid)
            bad.meta.agent_kind = "subagent"
            try:
                store.write_session_snapshot(sid, bad)
            except ValueError:
                pass
            else:
                raise AssertionError("File 身份列未与 checkpoint 派生对齐")
        else:
            snap2 = _snapshot_from_store(store, sid, sid)
            snap2.meta.agent_kind = "subagent"
            snap2.meta.parent_session_id = "p"
            snap2.meta.root_session_id = "p"
            snap2.meta.depth = 1
            store.write_session_snapshot(sid, snap2)
            assert store.load_detail(sid)["meta"].agent_kind == "subagent"
        print(f"✅ [{backend}] write_session_snapshot/update_session_meta"
              " A/B/D 语义")
    finally:
        store.close()


def test_staged_typed_rewrite(backend: str,
                              factory: StoreFactory) -> None:
    store, _root = _make_store(factory, f"staged_{backend}")
    try:
        sid = _seed_typed_source(store, "rewrite-src")
        journal = store.open_journal(sid, read_only=True)
        try:
            source_max = int(journal.latest_seq() or 0)
        finally:
            journal.close()
        source_layout = store.session_layout(sid)
        source_dir = source_layout.session_dir
        is_sqlite = (source_dir / DB_FILENAME).is_file()
        source_events_bytes = ((source_dir / "events.jsonl").read_bytes()
                               if not is_sqlite else b"")
        source_payloads = (_sqlite_payloads(source_dir / DB_FILENAME)
                           if is_sqlite else {})
        stage = ".stage-typed"
        store.clone_session_storage(sid, stage)
        staged = store.read_staged_snapshot(stage, source_id=sid)
        assert staged.meta.session_id == sid
        assert staged.meta.name == "typed source"
        assert staged.meta.message_count == 3
        assert staged.meta.count_is_estimate is False
        assert staged.state.system_prompt == "SYS"
        assert staged.state.system_spec == {"model": "fake"}
        assert staged.state.checkpoint == {"baseline": "b"}
        assert staged.derived.cost_data == {"schema": 2, "marker": "src"}
        target = "rewrite-target"
        snap = _snapshot_from_store(store, sid, target)
        snap.meta.name = "forked"
        snap.meta.fork_parent_session_id = sid
        snap.meta.fork_root_session_id = sid
        snap.meta.forked_from_event_id = "e-x"
        snap.meta.forked_at_seq = source_max
        snap.meta.fork_name = "typed"
        snap.meta.created_at = 111.0
        snap.meta.last_active = 222.0

        def _rewrite(kind: str, payload: dict) -> dict | None:
            text = json.dumps(payload, ensure_ascii=False)
            if "old-child" not in text:
                return None
            new = json.loads(text)
            if new.get("session_id") == "old-child":
                new["session_id"] = "new-child"
            if new.get("subagent_id") == "old-child":
                new["subagent_id"] = "new-child"
            turn = new.get("turn")
            if isinstance(turn, dict):
                for part in turn.get("parts") or []:
                    if isinstance(part, dict) and isinstance(
                            part.get("tool_result"), str):
                        part["tool_result"] = part["tool_result"].replace(
                            'session="old-child"', 'session="new-child"')
            return new

        append_seq = source_max + 1
        store.rewrite_staged_session(
            stage, target_id=target, snapshot=snap,
            event_transform=EventTransform(
                rewrite=_rewrite, prefilter_tokens=("old-child",)),
            append_events=[EventWrite(
                seq=append_seq, event_id="typed-append",
                kind="sys_notice", payload={"text": "appended"},
                ts="t-append")])
        visible = {meta.session_id for meta in store.list_sessions()}
        assert stage not in visible and target not in visible
        if is_sqlite:
            staged_payloads = _sqlite_payloads(
                store.session_layout(stage).session_dir / DB_FILENAME)
            epoch_id = next(
                eid for eid, text in staged_payloads.items()
                if '"system"' in text and "old-child" not in text)
            assert staged_payloads[epoch_id] == source_payloads[epoch_id]
            assert not any("old-child" in text
                           for text in staged_payloads.values())
            assert any("new-child" in text
                       for text in staged_payloads.values())
        else:
            staged_bytes = (store.session_layout(
                stage).session_dir / "events.jsonl").read_bytes()
            src_lines = source_events_bytes.splitlines(keepends=True)
            new_lines = staged_bytes.splitlines(keepends=True)
            assert src_lines[0] in new_lines, "未命中行原字节必须保持"
            assert b"old-child" not in staged_bytes
            assert b"new-child" in staged_bytes
        store.finalize_cloned_session(stage, target)
        loaded = store.load_window(target)
        assert loaded is not None
        events = list(loaded["events"])
        assert any(event["seq"] == append_seq
                   and event["kind"] == "sys_notice" for event in events)
        control = next(event for event in events
                       if event["kind"] == "sys_typed_probe")
        assert control["payload"]["session_id"] == "new-child"
        assert control["payload"]["subagent_id"] == "new-child"
        text = next(
            part["tool_result"] for event in events
            if event["kind"] == "turn"
            for part in ((event["payload"].get("turn") or {})
                         .get("parts") or [])
            if isinstance(part, dict)
            and isinstance(part.get("tool_result"), str)
            and "probe_result" in part["tool_result"])
        assert 'session="new-child"' in text
        loaded["event_archive"].close()
        detail = store.load_detail(target)
        assert detail["meta"].name == "forked"
        assert detail["meta"].fork_parent_session_id == sid
        assert detail["meta"].fork_name == "typed"
        assert detail["checkpoint"] == snap.state.checkpoint
        if is_sqlite:
            assert _sqlite_payloads(
                source_dir / DB_FILENAME) == source_payloads
        else:
            assert (source_dir / "events.jsonl").read_bytes() == \
                source_events_bytes
        # 空前缀 staging：仅追加 epoch。
        pstage = ".stage-prefix"
        store.clone_session_storage(sid, pstage, through_seq=0)
        empty = store.read_staged_snapshot(pstage, source_id=sid)
        assert empty.meta.message_count == 0
        assert empty.meta.count_is_estimate is True
        ptarget = "prefix-target"
        now = time.time()
        psnap = SessionSnapshot(
            meta=SessionMetaWrite(
                session_id="", name="prefix", created_at=now,
                last_active=now, message_count=1,
                count_is_estimate=False),
            state=SessionStateWrite(system_prompt="SYS"),
            derived=SessionDerivedWrite())
        store.rewrite_staged_session(
            pstage, target_id=ptarget, snapshot=psnap,
            append_events=[EventWrite(
                seq=1, event_id="epoch-1", kind="epoch",
                payload={"system": "SYS", "tools": []}, ts="t1")])
        store.finalize_cloned_session(pstage, ptarget)
        loaded = store.load_window(ptarget)
        assert loaded is not None
        assert loaded["meta"].session_id == ptarget, "空 session_id 必须绑定 target"
        assert [event["seq"] for event in loaded["events"]] == [1]
        loaded["event_archive"].close()
        # 失败回滚：回调抛错 => staging 不半写。
        fstage = ".stage-fail"
        store.clone_session_storage(sid, fstage)
        fdir = store.session_layout(fstage).session_dir
        f_before = ((fdir / "events.jsonl").read_bytes()
                    if not is_sqlite else b"")
        f_payloads = (_sqlite_payloads(fdir / DB_FILENAME)
                      if is_sqlite else {})
        fsnap = _snapshot_from_store(store, sid, "fail-target")
        try:
            store.rewrite_staged_session(
                fstage, target_id="fail-target", snapshot=fsnap,
                event_transform=EventTransform(
                    rewrite=lambda kind, payload: (_ for _ in ()).throw(
                        RuntimeError("boom")),
                    prefilter_tokens=("old-child",)))
        except RuntimeError:
            pass
        else:
            raise AssertionError("transform 异常未传播")
        if is_sqlite:
            assert _sqlite_payloads(fdir / DB_FILENAME) == f_payloads
            conn = sqlite3.connect(str(fdir / DB_FILENAME))
            try:
                rows = [str(row[0]) for row in conn.execute(
                    "SELECT session_id FROM session_meta")]
            finally:
                conn.close()
            assert rows == [sid]
        else:
            assert (fdir / "events.jsonl").read_bytes() == f_before
        store.delete(fstage)
        # append seq 回退/重复 => fail-visible 且不改 staging。
        bstage = ".stage-bad"
        store.clone_session_storage(sid, bstage)
        bdir = store.session_layout(bstage).session_dir
        bsnap = _snapshot_from_store(store, sid, "bad-target")
        try:
            store.rewrite_staged_session(
                bstage, target_id="bad-target", snapshot=bsnap,
                append_events=[EventWrite(
                    seq=1, event_id="bad-1", kind="turn",
                    payload={})])
        except ValueError:
            pass
        else:
            raise AssertionError("append seq 回退未 fail-visible")
        if is_sqlite:
            conn = sqlite3.connect(str(bdir / DB_FILENAME))
            try:
                rows = [str(row[0]) for row in conn.execute(
                    "SELECT session_id FROM session_meta")]
            finally:
                conn.close()
            assert rows == [sid]
        store.delete(bstage)
        print(f"✅ [{backend}] read/rewrite_staged_session：定向变换/"
              "raw 保持/append/空前缀/失败回滚/源不变")
    finally:
        store.close()


def test_import_api_and_migration_fixture() -> None:
    root = Path(tempfile.mkdtemp(prefix="store_contract_import_"))
    legacy = FileSessionStore(root / "sessions")
    store = SqliteSessionStore(root / "sessions")
    out = SqliteSessionStore(root / "out")
    try:
        legacy_sid = _seed_typed_source(legacy, "legacy-inplace")
        source_detail = legacy.load_detail(legacy_sid)
        source_snap = _snapshot_from_store(legacy, legacy_sid, legacy_sid)
        journal = legacy.open_journal(legacy_sid, read_only=True)
        try:
            source_events = list(journal.iter_events())
        finally:
            journal.close()
        legacy_index = (legacy.session_layout(legacy_sid).session_dir
                        / "session.json").read_bytes()
        legacy_events = (legacy.session_layout(legacy_sid).session_dir
                         / "events.jsonl").read_bytes()
        stage = ".import-inplace"
        store.create_import_staging(stage)
        store.write_import_snapshot(stage, source_snap)
        writes = [EventWrite(
            seq=int(event["seq"]), event_id=str(event["event_id"]),
            kind=str(event["kind"]), payload=dict(event.get("payload") or {}),
            ts=str(event.get("ts") or "")) for event in source_events]
        stats = store.append_import_events(stage, writes[:2])
        assert isinstance(stats, ImportStats)
        stats = store.append_import_events(stage, writes[2:])
        assert stats.events_written == len(writes)
        assert stats.min_seq == 1 and stats.max_seq == len(writes)
        attachment = (store.session_layout(stage).attachments_dir
                      / "uploads" / "att-1" / "data.bin")
        attachment.parent.mkdir(parents=True)
        attachment.write_bytes(b"import-attachment")
        assert not (store.session_layout(stage).session_dir
                    / (DB_FILENAME + "-wal")).exists()
        validated = store.validate_import_staging(
            stage, target_id=legacy_sid)
        assert validated.backend == "sqlite"
        assert validated.meta_cache == "ok"
        assert validated.wal_pending is False
        store.finalize_import(stage, legacy_sid)
        assert not store.session_layout(stage).exists
        target_dir = store.session_layout(legacy_sid).session_dir
        assert (target_dir / DB_FILENAME).is_file()
        assert (target_dir / META_FILENAME).is_file()
        assert (target_dir / "session.json").read_bytes() == legacy_index
        assert (target_dir / "events.jsonl").read_bytes() == legacy_events
        loaded = store.load_window(legacy_sid)
        assert loaded is not None
        target_events = list(loaded["events"])
        assert [event["seq"] for event in target_events] == [
            event["seq"] for event in source_events]
        assert [(event["event_id"], event["kind"])
                for event in target_events] == [
            (event["event_id"], event["kind"])
            for event in source_events]
        for source, target in zip(source_events, target_events):
            assert source.get("payload") == target.get("payload")
        detail = store.load_detail(legacy_sid)
        written = store.read_staged_snapshot(
            legacy_sid, source_id=legacy_sid)
        assert detail["meta"].name == "typed source"
        assert detail["meta"].role == "assistant"
        assert detail["meta"].message_count == 3
        assert detail["checkpoint"] == {"baseline": "b"}
        assert written.state.system_prompt == "SYS"
        assert written.state.system_spec == {"model": "fake"}
        assert written.state.checkpoint == {"baseline": "b"}
        assert written.derived.cost_data == {"schema": 2, "marker": "src"}
        target_attachment = (store.session_layout(legacy_sid).attachments_dir
                             / "uploads" / "att-1" / "data.bin")
        assert target_attachment.read_bytes() == b"import-attachment"
        loaded["event_archive"].close()

        out_stage = ".import-out"
        out.create_import_staging(out_stage)
        out_target = "out-1"
        out_snap = _snapshot_from_store(legacy, legacy_sid, out_target)
        out.write_import_snapshot(out_stage, out_snap)
        out.append_import_events(out_stage, writes)
        out.validate_import_staging(out_stage, target_id=out_target)
        out.finalize_import(out_stage, out_target)
        assert (out.sessions_dir / out_target).is_dir()
        assert out.load_window(out_target) is not None
        # 冲突：目标已存在 => 不覆盖，staging 保留。
        conflict = ".import-conflict"
        out.create_import_staging(conflict)
        out.write_import_snapshot(conflict, out_snap)
        try:
            out.finalize_import(conflict, out_target)
        except FileExistsError:
            pass
        else:
            raise AssertionError("目标冲突未 fail-visible")
        assert out.session_layout(conflict).exists
        out.delete(conflict)
        # WAL 残留 => validate fail-visible。
        wal_stage = ".import-wal"
        out.create_import_staging(wal_stage)
        out.write_import_snapshot(wal_stage, out_snap)
        (out.session_layout(wal_stage).session_dir
         / (DB_FILENAME + "-wal")).write_bytes(b"pending")
        try:
            out.validate_import_staging(wal_stage, target_id=out_target)
        except SessionCloneError:
            pass
        else:
            raise AssertionError("WAL 残留未 fail-visible")
        (out.session_layout(wal_stage).session_dir
         / (DB_FILENAME + "-wal")).unlink()
        out.delete(wal_stage)
        # 批量 seq 回退 => 零写入。
        bad_stage = ".import-bad"
        out.create_import_staging(bad_stage)
        out.write_import_snapshot(bad_stage, out_snap)
        try:
            out.append_import_events(bad_stage, [
                EventWrite(seq=2, event_id="b1", kind="turn", payload={}),
                EventWrite(seq=1, event_id="b2", kind="turn", payload={})])
        except ValueError:
            pass
        else:
            raise AssertionError("批量 seq 回退未 fail-visible")
        conn = sqlite3.connect(
            str(out.session_layout(bad_stage).session_dir / DB_FILENAME))
        try:
            count = int(conn.execute(
                "SELECT COUNT(*) FROM events").fetchone()[0])
        finally:
            conn.close()
        assert count == 0
        out.delete(bad_stage)
        # message_count=-1（计数未知哨兵）import 直写（不再钳制 0）。
        unknown_target = "out-unknown-count"
        unknown_snap = _snapshot_from_store(legacy, legacy_sid, unknown_target)
        unknown_snap.meta.message_count = -1
        unknown_snap.meta.count_is_estimate = True
        unknown_stage = ".import-unknown-count"
        out.create_import_staging(unknown_stage)
        out.write_import_snapshot(unknown_stage, unknown_snap)
        staged_unknown = out.read_staged_snapshot(
            unknown_stage, source_id=unknown_target)
        assert staged_unknown.meta.message_count == -1, staged_unknown.meta
        assert staged_unknown.meta.count_is_estimate is True
        out.append_import_events(unknown_stage, writes)
        out.validate_import_staging(unknown_stage, target_id=unknown_target)
        out.finalize_import(unknown_stage, unknown_target)
        metas = {meta.session_id: meta for meta in out.list_sessions()}
        assert metas[unknown_target].message_count == -1
        assert metas[unknown_target].count_is_estimate is True
        # 小于 -1 的负数非法（只有 -1 是未知哨兵）。
        bad_count_stage = ".import-bad-count"
        out.create_import_staging(bad_count_stage)
        bad_count_snap = _snapshot_from_store(
            legacy, legacy_sid, "out-bad-count")
        bad_count_snap.meta.message_count = -2
        try:
            out.write_import_snapshot(bad_count_stage, bad_count_snap)
        except ValueError:
            pass
        else:
            raise AssertionError("message_count < -1 未 fail-visible")
        out.delete(bad_count_stage)
        # File 后端不支持 import。
        fstore = FileSessionStore(root / "file-only")
        for call in (
                lambda: fstore.create_import_staging(".x"),
                lambda: fstore.write_import_snapshot(
                    ".x", source_snap),
                lambda: fstore.append_import_events(".x", []),
                lambda: fstore.validate_import_staging(
                    ".x", target_id="t"),
                lambda: fstore.finalize_import(".x", "t")):
            try:
                call()
            except SessionIndexUnsupported:
                pass
            else:
                raise AssertionError("File import API 未 fail-visible")
        print("✅ SQLite migration/import：staging/批次/FK/WAL/meta cache/"
              "finalize/原地合并/冲突；File 明确不支持")
    finally:
        store.close()
        out.close()
        legacy.close()


def test_public_error_and_lease_surface() -> None:
    assert issubclass(SessionIndexUnsupported, RuntimeError)
    assert issubclass(SessionCloneError, RuntimeError)
    assert issubclass(EventLogCorrupt, ValueError)
    assert EventNotFoundError.__name__ == "EventNotFoundError"
    assert issubclass(SessionBusy, RuntimeError)
    assert issubclass(SessionLeaseLost, RuntimeError)
    assert issubclass(SessionLeaseError, RuntimeError)
    assert CloneStorageResult.__name__ == "CloneStorageResult"
    assert SessionScanResult.__name__ == "SessionScanResult"
    assert SessionScanSkip.__name__ == "SessionScanSkip"
    assert SessionIdentity().agent_kind == "primary"
    assert SessionFork().forked_at_seq == 0
    root = Path(tempfile.mkdtemp(prefix="store_contract_lease_"))
    lease = SessionLease.acquire(root, "lease-sid")
    try:
        assert lease_is_held(root, "lease-sid") is True
        try:
            SessionLease.acquire(root, "lease-sid")
        except SessionBusy:
            pass
        else:
            raise AssertionError("第二租约未 SessionBusy")
    finally:
        lease.release()
    assert lease_is_held(root, "lease-sid") is False
    cost = rebuild_cost_data({}, [], preserve_cache_on_empty=False,
                             include_keepalive=False)
    assert cost.get("schema") == 2
    print("✅ 公开错误/租约/成本 API 表面")


def test_storage_api_no_raw_sql_leak() -> None:
    import deeparche.orch.session as session_mod
    assert not hasattr(session_mod, "sqlite3")
    methods = (
        "session_layout", "inspect_session_storage",
        "validate_session_storage", "repair_meta_cache",
        "write_session_snapshot", "update_session_meta",
        "read_staged_snapshot", "rewrite_staged_session",
        "create_import_staging", "write_import_snapshot",
        "append_import_events", "validate_import_staging",
        "finalize_import")
    forbidden = ("sqlite3", "PRAGMA", "session_meta", "session_state",
                 "session_derived", "payload_json")
    for cls in (FileSessionStore, SqliteSessionStore):
        for name in methods:
            text = str(inspect.signature(getattr(cls, name)))
            for token in forbidden:
                assert token not in text, f"{cls.__name__}.{name}: {token}"
    for cls in (SessionSnapshot, SessionMetaWrite, SessionStateWrite,
                SessionDerivedWrite, EventWrite, EventTransform,
                SessionLayout, SessionStorageInspection):
        text = str(inspect.signature(cls))
        for token in forbidden:
            assert token not in text, f"{cls.__name__}: {token}"
    print("✅ 公开存储 API 无 sqlite3/PRAGMA/物理表/SQL 暴露")


def main() -> None:
    failed = 0
    total = 0
    for backend, factory in BACKENDS:
        for fn in (test_protocol_surfaces, test_journal_read_write_roundtrip,
                   test_lifecycle_and_copy, test_list_order_tie_break,
                   test_writer_lease_port, test_writer_lease_owner_contract,
                   test_writer_lease_owner_multithread_atomic,
                   test_ensure_journal_owner_contract,
                   test_clone_storage_contract,
                   test_finalize_staged_contract,
                   test_display_projection_indexed_reads,
                   test_event_targets_indexed_reads,
                   test_state_read_port_and_detail,
                   test_storage_public_surface,
                   test_typed_snapshot_and_meta_update,
                   test_staged_typed_rewrite):
            total += 1
            try:
                fn(backend, factory)
            except Exception as exc:  # noqa: BLE001
                failed += 1
                import traceback
                traceback.print_exc()
                print(f"❌ {fn.__name__}[{backend}] 失败: {exc}")
    for fn in (test_ensure_session_journal_requires_port,
               test_file_clone_raw_bytes_and_extra_entries,
               test_file_clone_exception_contract,
               test_product_has_no_concrete_event_journal,
               test_public_meta_derivation,
               test_import_api_and_migration_fixture,
               test_public_error_and_lease_surface,
               test_storage_api_no_raw_sql_leak):
        total += 1
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            failed += 1
            import traceback
            traceback.print_exc()
            print(f"❌ {fn.__name__} 失败: {exc}")
    if failed:
        print(f"\n会话存储共享合同：{total - failed}/{total} 通过")
        sys.exit(1)
    print(f"\n会话存储共享合同全部通过 ✅（{total} 项；"
          f"后端: {', '.join(name for name, _ in BACKENDS)}）")


if __name__ == "__main__":
    main()
