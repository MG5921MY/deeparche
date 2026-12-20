#!/usr/bin/env python3
"""SQLite 会话存储核心测试（PLAN-000446 Phase 1 / OUT-000703）。

覆盖：
- session.db schema/version（A session_meta / B session_state / C events /
  D session_derived + window/branch/epoch 视图与 kind 索引）；
- 事件 append-only / 分页 / 批量回滚 / 只读拒绝写；
- 窗口查询（sys_compaction）与 load_window_at；
- durable 分支（sys_branch）加载；
- session.meta.json 固定小体积、可删除/可重建、原子写、无临时残留；
- recover_window 幂等（只补一条 recovery）；
- load_window 只读（不修改 session.db 内容）。

共享端口合同在 tests/test_session_store_contract.py（BACKENDS 同时含
file / sqlite）。运行：python tests/test_sqlite_session_store.py
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
import tempfile
from pathlib import Path
from uuid import uuid4

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

from deeparche.orch.event_journal import EventJournalError  # noqa: E402
from deeparche.orch.session import (  # noqa: E402
    FileSessionStore,
    SessionIndexUnsupported,
    SessionMeta,
)
from deeparche.orch.sqlite_session import (  # noqa: E402
    DB_FILENAME,
    DB_SCHEMA_VERSION,
    META_FILENAME,
    META_SCHEMA_VERSION,
    SqliteSessionStore,
)

TS = "2026-12-15T00:00:00Z"


def _store() -> SqliteSessionStore:
    root = Path(tempfile.mkdtemp(prefix="sqlite_session_"))
    return SqliteSessionStore(root / "sessions")


def _ev(seq: int, kind: str, payload: dict, *,
        event_id: str | None = None) -> dict:
    return {
        "event_id": event_id or f"evt-{seq:06d}-{uuid4().hex[:8]}",
        "seq": int(seq),
        "kind": kind,
        "payload": payload,
        "ts": TS,
    }


def _user_turn(text: str = "hi", *, event_id: str = "u1") -> dict:
    return {"turn": {"role": "user", "event_id": event_id,
                     "parts": [{"type": "text", "text": text}]}}


def _assistant_turn(text: str = "yo", *, event_id: str = "a1") -> dict:
    return {"turn": {"role": "assistant", "event_id": event_id,
                     "parts": [{"type": "text", "text": text}]}}


def _seed(store: SqliteSessionStore, sid: str = "s1", *,
          system: str = "SYS", name: str = "") -> str:
    journal = store.open_journal(sid)
    try:
        journal.append(_ev(1, "epoch", {"system": system}))
        journal.append(_ev(2, "turn", _user_turn()))
        journal.append(_ev(3, "turn", _assistant_turn()))
    finally:
        journal.close()
    store.save_index(
        sid, name=name, system_prompt=system,
        checkpoint={"baseline": "b"}, cost_data={"schema": 2},
        message_count=2, count_is_estimate=False)
    return sid


def _hash_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _schema_names(db_path: Path) -> set[str]:
    conn = sqlite3.connect(str(db_path))
    try:
        return {str(r[0]) for r in conn.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type IN ('table', 'view')")}
    finally:
        conn.close()


def test_schema_meta_cache_and_size() -> None:
    store = _store()
    try:
        sid = _seed(store, "schema", name="命名")
        d = store.sessions_dir / sid
        db_path = d / DB_FILENAME
        meta_path = d / META_FILENAME
        assert db_path.is_file(), "session.db 必须存在"
        assert meta_path.is_file(), "session.meta.json 必须存在"

        conn = sqlite3.connect(str(db_path))
        try:
            version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            assert version == DB_SCHEMA_VERSION, version
            event_cols = {str(r[1]) for r in conn.execute(
                "PRAGMA table_info(events)")}
            assert {"seq", "event_id", "kind", "payload_json",
                    "created_at", "turn_id"} <= event_cols, event_cols
            meta_cols = {str(r[1]) for r in conn.execute(
                "PRAGMA table_info(session_meta)")}
            assert {"session_id", "name", "agent_kind", "fork_name",
                    "created_at", "last_active", "message_count",
                    "count_is_estimate"} <= meta_cols, meta_cols
            indexes = {str(r[1]) for r in conn.execute(
                "PRAGMA index_list('events')")}
            assert "idx_events_kind_seq" in indexes, indexes
        finally:
            conn.close()
        names = _schema_names(db_path)
        assert {"session_meta", "session_state", "session_derived",
                "events", "window_events", "branch_events",
                "epoch_events"} <= names, names

        data = json.loads(meta_path.read_text(encoding="utf-8"))
        assert data["format"] == "session-meta", data.get("format")
        assert data["schema_version"] == META_SCHEMA_VERSION
        assert data["session_id"] == sid
        assert data["name"] == "命名", data
        assert data["message_count"] == 2, data
        assert data["count_is_estimate"] is False
        for forbidden in ("cost_data", "checkpoint", "system_prompt",
                          "system_spec", "events", "messages"):
            assert forbidden not in data, f"meta 不得含 {forbidden}"
        before = meta_path.stat().st_size
        assert before < 2048, before

        journal = store.open_journal(sid)
        try:
            for seq in range(4, 204):
                journal.append(_ev(seq, "notice", {"n": seq}))
        finally:
            journal.close()
        after = meta_path.stat().st_size
        assert after < 2048, after
        assert abs(after - before) <= 8, (before, after)
        assert not list(d.glob(".*.tmp")), "原子写不得残留临时文件"
        print("✅ schema/version + meta cache 固定小体积（不随事件增长）")
    finally:
        store.close()


def test_events_append_only_pages_and_rollback() -> None:
    store = _store()
    try:
        journal = store.open_journal("pages")
        try:
            events = [_ev(seq, "notice", {"n": seq}) for seq in range(1, 21)]
            journal.append_many(events)
            assert journal.earliest_seq() == 1
            assert journal.latest_seq() == 20
            page = journal.page_after(5, 3)
            assert [e["seq"] for e in page.events] == [6, 7, 8], page
            assert page.has_before is True and page.has_after is True
            page = journal.page_before(6, 3)
            assert [e["seq"] for e in page.events] == [3, 4, 5], page
            assert page.has_before is True and page.has_after is True
            page = journal.page_before(1, 3)
            assert page.events == ()
            assert page.has_before is False and page.has_after is True
            page = journal.page_after(20, 3)
            assert page.events == ()
            assert page.has_before is True and page.has_after is False
            got = journal.get_event(str(events[4]["event_id"]))
            assert got["seq"] == 5, got
            assert got["payload"]["n"] == 5, got

            try:
                journal.append_many([
                    _ev(21, "notice", {"n": 21}),
                    _ev(21, "notice", {"n": 22}),
                ])
            except EventJournalError:
                pass
            else:
                raise AssertionError("重复 seq 的批量写入必须整批失败")
            assert journal.latest_seq() == 20, "失败批次不得留下半写"
        finally:
            journal.close()

        ro = store.open_journal("pages", read_only=True)
        try:
            try:
                ro.append(_ev(21, "notice", {"n": 21}))
            except EventJournalError:
                pass
            else:
                raise AssertionError("只读 journal 必须拒绝 append")
        finally:
            ro.close()
        print("✅ 事件 append-only + pages/get_event + 批量回滚/只读拒绝")
    finally:
        store.close()


def test_window_query_and_load_window_at() -> None:
    store = _store()
    try:
        journal = store.open_journal("win")
        try:
            epoch = _ev(1, "epoch", {"system": "SYS"})
            user = _ev(2, "turn", _user_turn())
            journal.append(epoch)
            journal.append(user)
            journal.append(_ev(3, "turn", _assistant_turn()))
            comp_id = "evt-000004-window"
            window = {
                "window_id": "w1",
                "from_seq": 1,
                "through_seq": 4,
                "summary_event_id": comp_id,
                "retained_tail_start_id": user["event_id"],
                "pinned_event_ids": [],
                "prefix_event_ids": [],
                "window_event_ids": [
                    epoch["event_id"], user["event_id"], comp_id],
                "reason": "compaction",
            }
            journal.append(_ev(4, "sys_compaction",
                               {**window, "index": 1, "summary": "sum"},
                               event_id=comp_id))
            journal.append(_ev(5, "turn", _user_turn("next", event_id="u2")))
        finally:
            journal.close()
        store.save_index(
            "win", system_prompt="SYS", checkpoint={"baseline": "b"},
            cost_data={"schema": 2}, message_count=3,
            count_is_estimate=False)

        loaded = store.load_window("win")
        assert loaded is not None
        assert loaded["windowed"] is True, loaded["windowed"]
        assert [e["seq"] for e in loaded["events"]] == [1, 2, 4, 5], (
            [e["seq"] for e in loaded["events"]])
        assert loaded["context_window"]["window_id"] == "w1"
        assert loaded["compaction_index"] == 1
        assert loaded["event_archive"].latest_seq() == 5
        assert loaded["cost_data"]["schema"] == 2

        at = store.load_window_at("win", 4)
        assert at is not None
        assert at["windowed"] is True
        assert at["window_through"] == 4
        assert [e["seq"] for e in at["events"]] == [1, 2, 4]

        before_window = store.load_window_at("win", 3)
        assert before_window is not None
        assert before_window["windowed"] is False
        assert before_window["branch_full"] is True
        assert [e["seq"] for e in before_window["events"]] == [1, 2, 3]
        print("✅ sys_compaction 窗口索引查询 + load_window_at")
    finally:
        store.close()


def test_branch_query() -> None:
    store = _store()
    try:
        journal = store.open_journal("branch")
        try:
            journal.append(_ev(1, "epoch", {"system": "SYS"}))
            journal.append(_ev(2, "turn", _user_turn()))
            assistant = _ev(3, "turn", _assistant_turn())
            journal.append(assistant)
            journal.append(_ev(4, "sys_branch", {
                "branch_id": "b1",
                "target_event_id": assistant["event_id"],
                "target_seq": 3,
                "source_window_id": None,
                "branch_head_event_id": assistant["event_id"],
                "reason": "revert",
            }))
            journal.append(_ev(5, "turn", _user_turn("after", event_id="u2")))
        finally:
            journal.close()
        store.save_index(
            "branch", system_prompt="SYS", checkpoint={"baseline": "b"},
            cost_data={"schema": 2}, message_count=2,
            count_is_estimate=False)

        loaded = store.load_window("branch")
        assert loaded is not None
        assert loaded["branch"]["branch_id"] == "b1"
        assert loaded["branch_full"] is True
        assert loaded["target_seq"] == 3
        assert loaded["next_seq"] == 6
        assert [e["seq"] for e in loaded["events"]] == [1, 2, 3, 5], (
            [e["seq"] for e in loaded["events"]])
        print("✅ durable sys_branch 分支加载（隐藏 (target, branch] 事件）")
    finally:
        store.close()


def test_meta_cache_rebuild_and_atomic() -> None:
    store = _store()
    try:
        sid = _seed(store, "cache", name="旧名")
        d = store.sessions_dir / sid
        meta_path = d / META_FILENAME
        assert meta_path.is_file()

        meta_path.unlink()
        metas = {m.session_id: m for m in store.list_sessions()}
        assert metas[sid].message_count == 2, metas[sid]
        assert metas[sid].name == "旧名", metas[sid]
        assert not meta_path.exists(), "list 只读 cache，不写盘"

        loaded = store.load_window(sid)
        assert loaded is not None
        assert loaded["meta"].message_count == 2

        meta_path.write_text("not-json", encoding="utf-8")
        loaded = store.load_window(sid)
        assert loaded is not None, "DB 是权威：坏 cache 不影响加载"
        metas = {m.session_id: m for m in store.list_sessions()}
        assert metas[sid].message_count == 2

        store.save_index(
            sid, name="旧名", system_prompt="SYS",
            checkpoint={"baseline": "b"}, cost_data={"schema": 2},
            message_count=2, count_is_estimate=False)
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        assert data["format"] == "session-meta"
        assert data["name"] == "旧名"
        assert not list(d.glob(".*.tmp")), "原子替换不得残留临时文件"
        print("✅ meta cache 删除/损坏后从 DB 重建；save_index 原子修复")
    finally:
        store.close()


def test_recover_window_idempotent() -> None:
    store = _store()
    try:
        journal = store.open_journal("dang")
        try:
            journal.append(_ev(1, "turn", {"turn": {
                "role": "assistant",
                "parts": [{
                    "type": "tool_call",
                    "tool_call_id": "c1",
                    "tool_name": "x",
                }],
            }}))
        finally:
            journal.close()
        assert store.recover_window("dang") is not None
        assert store.recover_window("dang") is not None
        ro = store.open_journal("dang", read_only=True)
        try:
            events = list(ro.iter_events())
        finally:
            ro.close()
        recovery = [e for e in events if e["kind"] == "sys_recovery"]
        assert len(recovery) == 1, f"重复 recover 不得重复补 recovery：{events}"
        assert recovery[0]["payload"]["reason"] == "missing_tool_result"
        print("✅ recover_window 幂等（两次仅一条 sys_recovery）")
    finally:
        store.close()


def test_load_window_is_pure_read() -> None:
    store = _store()
    try:
        sid = _seed(store, "ro")
        db_path = store.sessions_dir / sid / DB_FILENAME
        before = _hash_file(db_path)
        loaded = store.load_window(sid)
        assert loaded is not None
        assert _hash_file(db_path) == before, "load_window 不得修改 session.db"
        loaded["event_archive"].close()

        empty = _store()
        try:
            ro = empty.open_journal("missing", read_only=True)
            try:
                assert list(ro.iter_events()) == []
            finally:
                ro.close()
            assert not (empty.sessions_dir / "missing").exists(), (
                "只读打开缺失会话不得建目录")
        finally:
            empty.close()
        print("✅ load_window 纯读 + 只读缺失会话不落盘")
    finally:
        store.close()


def test_save_index_requires_count_flag_on_new() -> None:
    store = _store()
    try:
        try:
            store.save_index("new", system_prompt="SYS")
        except Exception as exc:  # noqa: BLE001
            assert "count_is_estimate" in str(exc), exc
        else:
            raise AssertionError("新建会话必须显式 count_is_estimate")
        assert store.list_sessions() == [], "失败的新建不得被发现"
        store.save_index("new", system_prompt="SYS",
                         message_count=0, count_is_estimate=False)
        metas = {m.session_id: m for m in store.list_sessions()}
        assert metas["new"].message_count == 0
        print("✅ 新建显式 count_is_estimate；失败不产生可发现会话")
    finally:
        store.close()


def test_set_name_and_update_checkpoint() -> None:
    store = _store()
    try:
        sid = _seed(store, "meta", name="旧名")
        assert store.set_name(sid, "新名") is True
        metas = {m.session_id: m for m in store.list_sessions()}
        assert metas[sid].name == "新名", metas[sid]
        assert store.update_checkpoint(sid, {"baseline": "c"}) is True
        loaded = store.load_window(sid)
        assert loaded is not None
        assert loaded["checkpoint"]["baseline"] == "c", loaded["checkpoint"]
        assert loaded["system_prompt"] == "SYS"
        assert loaded["cost_data"]["schema"] == 2
        assert loaded["meta"].name == "新名"
        assert store.update_checkpoint("missing", {}) is False
        assert store.set_name("missing", "x") is False
        print("✅ set_name/update_checkpoint：局部更新 + 保留 system/cost")
    finally:
        store.close()


def test_attachments_entries_and_copy() -> None:
    store = _store()
    other = None
    try:
        sid = _seed(store, "attach")
        attach = store.sessions_dir / sid / "attachments" / "nested"
        attach.mkdir(parents=True, exist_ok=True)
        payload = b"attachment-bytes"
        (attach / "a.bin").write_bytes(payload)
        rels = {e.rel for e in store.session_entries(sid)}
        assert f"{sid}/attachments/nested/a.bin" in rels, rels
        assert f"{sid}/{DB_FILENAME}" in rels
        assert f"{sid}/{META_FILENAME}" in rels

        other = SqliteSessionStore(store.sessions_dir.parent / "other")
        result = store.copy_to(sid, other)
        assert result.get("ok") is True, result
        copied = (other.sessions_dir / sid / "attachments" / "nested"
                  / "a.bin")
        assert copied.read_bytes() == payload, "附件必须随会话产物复制"
        assert store.delete(sid) is True
        assert copied.is_file(), "copy 是复制，不得移动目标附件"
        print("✅ attachments 产物集合 + copy_to 完整复制")
    finally:
        if other is not None:
            other.close()
        store.close()


def test_legacy_file_format_fail_visible() -> None:
    """0.50.10 旧 File 目录：列表跳过 + 诊断；按 id 操作 fail-visible + 迁移提示。"""
    store = _store()
    old1 = store.sessions_dir / "old-legacy"
    old1.mkdir(parents=True)
    (old1 / "events.jsonl").write_text(
        json.dumps({"event_id": "e1", "seq": 1, "kind": "epoch",
                    "payload": {"system": "old"}}, ensure_ascii=False) + "\n",
        encoding="utf-8")
    (old1 / "session.json").write_text(
        json.dumps({"session_id": "old-legacy"}), encoding="utf-8")
    (store.sessions_dir / "junk").mkdir()
    (store.sessions_dir / "junk" / "notes.txt").write_text(
        "not a session", encoding="utf-8")
    legacy_before = {
        p.relative_to(old1).as_posix(): p.read_bytes()
        for p in sorted(old1.rglob("*")) if p.is_file()}
    try:
        scan = store.scan_sessions()
        assert scan.sessions == (), scan.sessions
        assert scan.legacy_ids == ("old-legacy",), scan.legacy_ids
        reasons = {item.session_id: item.reason for item in scan.skipped}
        assert reasons.get("old-legacy") == "legacy", reasons
        assert reasons.get("junk") == "unrecognized", reasons
        assert scan.errors == (), scan.errors
        assert store.list_sessions() == [], "legacy 不得毒化集合列表"
        for call in (lambda: store.load_window("old-legacy"),
                     lambda: store.load_window_at("old-legacy", 1),
                     lambda: store.recover_window("old-legacy"),
                     lambda: store.open_journal("old-legacy"),
                     lambda: store.save_index(
                         "old-legacy", system_prompt="SYS", message_count=0,
                         count_is_estimate=False),
                     lambda: store.update_checkpoint("old-legacy", {}),
                     lambda: store.set_name("old-legacy", "x"),
                     lambda: store.delete("old-legacy"),
                     lambda: store.clone_session_storage(
                         "old-legacy", "new-target"),
                     lambda: store.copy_to("old-legacy", store)):
            try:
                call()
            except SessionIndexUnsupported as exc:
                text = str(exc)
                assert "0.50.10" in text, text
                assert "迁移脚本" in text, text
                assert "old-legacy" in text, text
            else:
                raise AssertionError(f"旧格式必须 fail-visible：{call}")
        assert not (old1 / DB_FILENAME).exists(), "不得为旧目录新建 session.db"
        assert not (old1 / META_FILENAME).exists(), "不得为旧目录写 meta"
        assert not (store.sessions_dir / "new-target").exists(), (
            "legacy clone 失败不得留目标")
        legacy_after = {
            p.relative_to(old1).as_posix(): p.read_bytes()
            for p in sorted(old1.rglob("*")) if p.is_file()}
        assert legacy_after == legacy_before, "旧目录不得被修改"
        print("✅ 0.50.10 旧格式：list 跳过 + 诊断；按 id 操作 fail-visible（提示迁移脚本）")
    finally:
        store.close()


def test_scan_sessions_mixed_workspace_diagnostics() -> None:
    """mixed workspace：有效会话返回；legacy/unrecognized/unreadable 诊断；legacy 未改。"""
    store = _store()
    try:
        _seed(store, "new-1", name="新1")
        _seed(store, "new-2")
        legacy = store.sessions_dir / "legacy000001"
        legacy.mkdir(parents=True)
        (legacy / "events.jsonl").write_text(
            json.dumps({"event_id": "e1", "seq": 1, "kind": "epoch",
                        "payload": {"system": "old"}},
                       ensure_ascii=False) + "\n",
            encoding="utf-8")
        (legacy / "session.json").write_text(
            json.dumps({"session_id": "legacy000001"}), encoding="utf-8")
        junk = store.sessions_dir / "junk"
        junk.mkdir()
        (junk / "notes.txt").write_text("not a session", encoding="utf-8")
        broken = store.sessions_dir / "broken00001"
        broken.mkdir()
        (broken / DB_FILENAME).write_bytes(b"not-a-sqlite-db")
        legacy_before = {
            p.relative_to(legacy).as_posix(): p.read_bytes()
            for p in sorted(legacy.rglob("*")) if p.is_file()}

        scan = store.scan_sessions()
        assert {m.session_id for m in scan.sessions} == {"new-1", "new-2"}
        assert all(isinstance(m, SessionMeta) for m in scan.sessions)
        assert scan.legacy_ids == ("legacy000001",), scan.legacy_ids
        reasons = {item.session_id: item.reason for item in scan.skipped}
        assert reasons.get("legacy000001") == "legacy", reasons
        assert reasons.get("junk") == "unrecognized", reasons
        assert reasons.get("broken00001") == "unreadable", reasons
        assert any("broken00001" in err for err in scan.errors), scan.errors
        assert {m.session_id for m in store.list_sessions()} == {
            "new-1", "new-2"}
        legacy_after = {
            p.relative_to(legacy).as_posix(): p.read_bytes()
            for p in sorted(legacy.rglob("*")) if p.is_file()}
        assert legacy_after == legacy_before, "legacy 目录不得被修改"
        assert not (legacy / DB_FILENAME).exists(), "不得为 legacy 新建 DB"
        assert not (legacy / META_FILENAME).exists(), "不得为 legacy 写 meta"
        print("✅ mixed workspace 扫描：有效 list + legacy/unrecognized/unreadable 诊断"
              " + legacy 未改")
    finally:
        store.close()


def test_list_reads_meta_without_opening_db() -> None:
    """session.list 只读 meta cache；DB 损坏仍可列出（不打开 session.db）。"""
    store = _store()
    try:
        sid = _seed(store, "meta-only", name="仅缓存")
        db_path = store.sessions_dir / sid / DB_FILENAME
        meta_path = store.sessions_dir / sid / META_FILENAME
        assert meta_path.is_file()
        db_path.write_bytes(b"not-a-sqlite-db")
        metas = {m.session_id: m for m in store.list_sessions()}
        assert metas[sid].name == "仅缓存", metas[sid]
        assert metas[sid].message_count == 2, metas[sid]
        print("✅ list 只读 session.meta.json（坏 DB 不影响列出）")
    finally:
        store.close()

    store = _store()
    try:
        sid = _seed(store, "meta-rebuild")
        meta_path = store.sessions_dir / sid / META_FILENAME
        meta_path.write_text("broken", encoding="utf-8")
        metas = {m.session_id: m for m in store.list_sessions()}
        assert metas[sid].message_count == 2, metas[sid]
        assert not list(meta_path.parent.glob(".*.tmp"))
        print("✅ meta cache 损坏 ⇒ 单会话从 DB 重建（list 语义）")
    finally:
        store.close()


def test_transcript_parity_file_vs_sqlite() -> None:
    """同一事件集在 File/SQLite 后端的展示语义逐字节一致。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.types import Part, Turn

    root = Path(tempfile.mkdtemp(prefix="sqlite_parity_"))
    file_store = FileSessionStore(root / "file")
    sql_store = SqliteSessionStore(root / "sqlite")
    try:
        ctx = ContextManager("SYS")
        ctx.add_user("hello")
        ctx.add_assistant(Turn(role="assistant", parts=[Part(
            type="tool_call", tool_call_id="c1", tool_name="t")]))
        ctx.add_tool_result("c1", "t", "R")
        ctx.add_assistant(Turn(role="assistant", parts=[
            Part(type="text", text="done")]))
        events = list(ctx.events)
        checkpoint = {"baseline": "b", "usage_ledger": {"total": {}}}
        cost = {"schema": 2, "total": {"input_tokens": 3, "output_tokens": 2}}
        for store in (file_store, sql_store):
            journal = store.open_journal("parity")
            try:
                journal.append_many(events)
            finally:
                journal.close()
            store.save_index(
                "parity", name="一致性", system_prompt="SYS",
                checkpoint=checkpoint, cost_data=cost,
                message_count=4, count_is_estimate=False)

        loaded_file = file_store.load_window("parity")
        loaded_sql = sql_store.load_window("parity")
        assert loaded_file is not None and loaded_sql is not None
        try:
            assert loaded_file["transcript"] == loaded_sql["transcript"]
            assert [e["event_id"] for e in loaded_file["events"]] == [
                e["event_id"] for e in loaded_sql["events"]]
            assert loaded_file["system_prompt"] == loaded_sql["system_prompt"]
            assert loaded_file["checkpoint"] == loaded_sql["checkpoint"]
            # File 的 UNBOUNDED 路径会顺带把 cost cache 规范化为结构化缓存
            # （事件已全量在内存）；SQLite 命中 cache 不读全量。语义核
            # 心（schema/total）必须一致。
            assert (loaded_file["cost_data"].get("schema")
                    == loaded_sql["cost_data"].get("schema") == 2)
            assert (loaded_file["cost_data"].get("total")
                    == loaded_sql["cost_data"].get("total"))
            assert (loaded_file["meta"].message_count
                    == loaded_sql["meta"].message_count)
            assert loaded_file["windowed"] == loaded_sql["windowed"] is False
        finally:
            loaded_file["event_archive"].close()
            loaded_sql["event_archive"].close()

        # 窗口化：transcript 是展示尾页（压缩不隐藏历史），两端必须一致。
        wctx = ContextManager("SYS")
        uids: dict[str, str] = {}
        for i in range(70):
            wctx.add_user(f"u{i}")
            uids[f"u{i}"] = str(wctx.turns[-1].event_id)
            wctx.add_assistant(Turn(role="assistant", parts=[
                Part(type="text", text=f"a{i}")]))
        wctx.apply_compaction({
            "summary": "SUM", "source": "model", "index": 1,
            "tail_start_id": uids["u60"],
            "pinned_ids": [uids["u0"]], "prefix_ids": []})
        win_events = list(wctx.events)
        for store in (file_store, sql_store):
            journal = store.open_journal("parity-win")
            try:
                journal.append_many(win_events)
            finally:
                journal.close()
            store.save_index(
                "parity-win", name="窗口", system_prompt="SYS",
                checkpoint={"baseline": "w"}, cost_data={"schema": 2},
                message_count=140, count_is_estimate=False)
        win_file = file_store.load_window("parity-win")
        win_sql = sql_store.load_window("parity-win")
        assert win_file is not None and win_sql is not None
        try:
            assert win_file["windowed"] is True and win_sql["windowed"] is True
            assert win_file["transcript"] == win_sql["transcript"], (
                len(win_file["transcript"]), len(win_sql["transcript"]))
            assert 0 < len(win_sql["transcript"]) < 140, (
                len(win_sql["transcript"]))
            assert [e["event_id"] for e in win_file["events"]] == [
                e["event_id"] for e in win_sql["events"]]
            assert win_file["context_window"] == win_sql["context_window"]
        finally:
            win_file["event_archive"].close()
            win_sql["event_archive"].close()
        print("✅ SQLite ↔ File 展示语义一致（transcript/system/checkpoint/cost）")
    finally:
        file_store.close()
        sql_store.close()


def _sidecar_entries(root: Path, sid: str) -> list[tuple[str, Path]]:
    state_dir = Path(root) / sid / ".state"
    if not state_dir.exists():
        return []
    return [(p.relative_to(root).as_posix(), p)
            for p in sorted(state_dir.rglob("*")) if p.is_file()]


def test_extra_entries_copy_move_delete() -> None:
    """旁路产物（extra_entries）随 copy/move/delete 一起走（目录自包含）。"""
    root = Path(tempfile.mkdtemp(prefix="sqlite_extra_"))
    store = SqliteSessionStore(root / "a", extra_entries=_sidecar_entries)
    other = SqliteSessionStore(root / "b", extra_entries=_sidecar_entries)
    try:
        sid = _seed(store, "s1")
        state = store.sessions_dir / sid / ".state"
        state.mkdir(parents=True)
        (state / "x.json").write_text('{"v":1}', encoding="utf-8")

        rels = {e.rel for e in store.session_entries(sid)}
        assert f"{sid}/.state/x.json" in rels, rels

        result = store.copy_to(sid, other)
        assert result.get("ok") is True, result
        assert (other.sessions_dir / sid / ".state" / "x.json").is_file()

        store.delete(sid)
        assert not (root / "a" / sid).exists()
        assert not (root / "a" / f"{sid}.state").exists()

        result = store.copy_to("missing", other)
        assert result.get("reason") == "missing", result

        # 只有旁路产物的会话目录：delete 仍可清理并返回 True。
        lonely = store.sessions_dir / "lonely"
        (lonely / ".state").mkdir(parents=True)
        (lonely / ".state" / "x.json").write_text("{}", encoding="utf-8")
        assert store.delete("lonely") is True
        assert not lonely.exists()
        print("✅ extra_entries：产物集合 + copy/move/delete 自包含")
    finally:
        other.close()
        store.close()


def test_copy_live_journal_snapshot() -> None:
    """可写 journal 未关闭时 copy_to 必须含 WAL 已提交事件（一致性快照）。"""
    root = Path(tempfile.mkdtemp(prefix="sqlite_live_copy_"))
    store = SqliteSessionStore(root / "a")
    other = SqliteSessionStore(root / "b")
    try:
        journal = store.open_journal("live")
        try:
            journal.append_many([_ev(seq, "notice", {"n": seq})
                                 for seq in range(1, 6)])
            result = store.copy_to("live", other)
            assert result.get("ok") is True, result
        finally:
            journal.close()
        loaded = other.load_window("live")
        assert loaded is not None
        try:
            assert [e["seq"] for e in loaded["events"]] == [1, 2, 3, 4, 5]
        finally:
            loaded["event_archive"].close()
        print("✅ copy_to 一致性快照（活跃 WAL 事件不丢）")
    finally:
        other.close()
        store.close()


def test_product_factory_returns_sqlite() -> None:
    """产品工厂默认 SQLite；旧 File 后端保留为平台后端（不删除）。"""
    from deeparche.product.orch.session_store import make_session_store

    root = Path(tempfile.mkdtemp(prefix="sqlite_factory_"))
    store = make_session_store(root / "sessions")
    try:
        assert isinstance(store, SqliteSessionStore), type(store)
        sid = _seed(store, "factory")
        d = store.sessions_dir / sid
        assert (d / DB_FILENAME).is_file()
        assert (d / META_FILENAME).is_file()
        assert not (d / "events.jsonl").exists()
        assert isinstance(FileSessionStore(root / "file"), FileSessionStore)
        print("✅ 产品工厂默认 SQLite；FileSessionStore 平台后端保留")
    finally:
        store.close()


def _db_rows(db_path: Path, table: str) -> list[tuple]:
    conn = sqlite3.connect(str(db_path))
    try:
        order = "seq" if table == "events" else "session_id"
        return [tuple(r) for r in conn.execute(
            f"SELECT * FROM {table} ORDER BY {order}")]
    finally:
        conn.close()


def _db_schema_sql(db_path: Path) -> list[tuple]:
    conn = sqlite3.connect(str(db_path))
    try:
        return [tuple(r) for r in conn.execute(
            "SELECT type, name, sql FROM sqlite_master "
            "WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name")]
    finally:
        conn.close()


def test_clone_storage_sqlite_deep() -> None:
    """SQLite clone：head 等价/prefix raw SQL/边界/schema/大小/WAL/失败清理。"""
    from unittest import mock
    from deeparche.orch import sqlite_session as sqlite_mod

    store = _store()
    try:
        sid = _seed(store, "src", system="SYS", name="源")
        source_db = store.sessions_dir / sid / DB_FILENAME
        # 额外原始 payload_json 字节（compact + ensure_ascii）+ 大量尾部事件。
        conn = sqlite3.connect(str(source_db))
        try:
            raw_payload = json.dumps(
                {"turn": {"role": "user", "event_id": "raw-4",
                          "parts": [{"type": "text",
                                     "text": "中文 payload"}]},
                 "note": "raw-spacing"}, ensure_ascii=True,
                separators=(",", ":"))
            conn.execute(
                "INSERT INTO events "
                "(seq, event_id, kind, payload_json, created_at, turn_id) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (4, "raw-4", "turn", raw_payload, TS, "raw-4"))
            rows = []
            for seq in range(10, 130):
                turn = {
                    "turn": {"role": "assistant", "event_id": f"a-{seq}",
                             "parts": [{"type": "text",
                                        "text": f"tail-{seq}-" + "x" * 4096}]}}
                rows.append((
                    seq, f"evt-{seq:06d}-tail", "turn",
                    json.dumps(turn, ensure_ascii=False), TS, f"a-{seq}"))
            conn.executemany(
                "INSERT INTO events "
                "(seq, event_id, kind, payload_json, created_at, turn_id) "
                "VALUES (?, ?, ?, ?, ?, ?)", rows)
            conn.commit()
        finally:
            conn.close()
        # 源旁路产物（平台不复制）。
        attach_dir = store.sessions_dir / sid / "attachments"
        attach_dir.mkdir()
        (attach_dir / "a.bin").write_bytes(b"attachment")
        state_dir = store.sessions_dir / sid / ".state"
        state_dir.mkdir()
        (state_dir / "x.json").write_text("{}", encoding="utf-8")
        src_meta_bytes = (store.sessions_dir / sid / META_FILENAME).read_bytes()
        src_db_hash = _hash_file(source_db)
        total_events = 3 + 1 + 120
        source_max_seq = 129
        source_schema = _db_schema_sql(source_db)
        source_rows = {
            table: _db_rows(source_db, table)
            for table in ("session_meta", "session_state", "session_derived",
                          "events")}
        def _side_products(session_dir: Path) -> dict:
            return {
                p.relative_to(session_dir).as_posix(): p.read_bytes()
                for p in sorted(session_dir.rglob("*"))
                if p.is_file() and not p.name.startswith(DB_FILENAME)}

        raw_before = _side_products(store.sessions_dir / sid)

        # ---- head：一致性 backup；全部行/索引/schema/user_version 等价 ----
        head = store.clone_session_storage(sid, "head")
        assert head.through_seq is None
        assert head.events_copied == total_events, head
        assert head.max_seq == source_max_seq, head
        assert head.source_head == source_max_seq, head
        assert head.schema_version == DB_SCHEMA_VERSION
        head_dir = store.sessions_dir / "head"
        head_db = head_dir / DB_FILENAME
        assert head.size_bytes == head_db.stat().st_size
        assert {p.name for p in head_dir.iterdir()} == {DB_FILENAME}
        assert _db_schema_sql(head_db) == source_schema
        for table, rows in source_rows.items():
            assert _db_rows(head_db, table) == rows, table
        conn = sqlite3.connect(str(head_db))
        try:
            assert int(conn.execute(
                "PRAGMA user_version").fetchone()[0]) == DB_SCHEMA_VERSION
            idx = {str(r[0]) for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'")}
        finally:
            conn.close()
        assert "idx_events_kind_seq" in idx
        assert "idx_events_user_target_seq" in idx
        assert "head" in {m.session_id for m in store.list_sessions()}
        loaded = store.load_window("head")
        assert loaded is not None
        assert len(loaded["events"]) == total_events
        loaded["event_archive"].close()
        assert _hash_file(source_db) == src_db_hash, "head clone 修改了源 DB"
        assert (store.sessions_dir / sid / META_FILENAME).read_bytes() == \
            src_meta_bytes

        # ---- prefix：raw SQL 复制；schema+events only；目标大小近 prefix ----
        boundary = 20
        prefix = store.clone_session_storage(sid, "prefix", through_seq=boundary)
        assert prefix.through_seq == boundary
        want_count = sum(1 for seq, *_ in source_rows["events"] if seq <= boundary)
        want_max = max(seq for seq, *_ in source_rows["events"]
                       if seq <= boundary)
        assert prefix.events_copied == want_count, prefix
        assert prefix.max_seq == want_max, prefix
        assert prefix.source_head == source_max_seq
        prefix_dir = store.sessions_dir / "prefix"
        prefix_db = prefix_dir / DB_FILENAME
        assert {p.name for p in prefix_dir.iterdir()} == {DB_FILENAME}
        assert prefix.size_bytes == prefix_db.stat().st_size
        # 大量尾部不复制且无 tail free pages：目标远小于源 DB。
        assert prefix.size_bytes < source_db.stat().st_size * 0.65, (
            prefix.size_bytes, source_db.stat().st_size)
        conn = sqlite3.connect(str(prefix_db))
        try:
            got_rows = conn.execute(
                "SELECT seq, event_id, kind, payload_json, created_at, "
                "turn_id FROM events ORDER BY seq").fetchall()
        finally:
            conn.close()
        # 精确对比源 prefix 行（含 raw payload_json 原字节）。
        src_conn = sqlite3.connect(str(source_db))
        try:
            want_rows = src_conn.execute(
                "SELECT seq, event_id, kind, payload_json, created_at, "
                "turn_id FROM events WHERE seq <= ? ORDER BY seq",
                (boundary,)).fetchall()
        finally:
            src_conn.close()
        assert got_rows == want_rows
        raw_row = [r for r in got_rows if r[1] == "raw-4"]
        assert raw_row and "\\u4e2d\\u6587" in raw_row[0][3], raw_row
        assert raw_row[0][3] == json.dumps(
            {"turn": {"role": "user", "event_id": "raw-4",
                      "parts": [{"type": "text",
                                 "text": "中文 payload"}]},
             "note": "raw-spacing"}, ensure_ascii=True,
            separators=(",", ":"))
        conn = sqlite3.connect(str(prefix_db))
        try:
            assert int(conn.execute(
                "PRAGMA user_version").fetchone()[0]) == DB_SCHEMA_VERSION
            objects = {str(r[0]) for r in conn.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type IN ('table', 'view')")}
            assert {"session_meta", "session_state", "session_derived",
                    "events", "window_events", "branch_events",
                    "epoch_events"} <= objects, objects
            indexes = {str(r[0]) for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'")}
            assert {"idx_events_kind_seq",
                    "idx_events_user_target_seq"} <= indexes, indexes
            fk_state = conn.execute(
                "PRAGMA foreign_key_list(session_state)").fetchall()
            fk_der = conn.execute(
                "PRAGMA foreign_key_list(session_derived)").fetchall()
            assert fk_state and fk_state[0][2] == "session_meta", fk_state
            assert fk_der and fk_der[0][2] == "session_meta", fk_der
            for table in ("session_meta", "session_state", "session_derived"):
                assert conn.execute(
                    f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
            assert conn.execute(
                "SELECT MAX(seq) FROM events").fetchone()[0] == want_max
        finally:
            conn.close()
        # 产品在目标补齐状态行后成为正常会话。
        store.save_index(
            "prefix", system_prompt="SYS", checkpoint={"baseline": "b"},
            cost_data={"schema": 2}, message_count=want_count,
            count_is_estimate=False)
        loaded = store.load_window("prefix")
        assert loaded is not None
        assert [int(e["seq"]) for e in loaded["events"]] == [
            seq for seq, *_ in source_rows["events"] if seq <= boundary]
        loaded["event_archive"].close()
        assert "prefix" in {m.session_id for m in store.list_sessions()}
        assert _hash_file(source_db) == src_db_hash

        # 边界：空 prefix / 小于首条 / 等于首条 / seq 不存在 / 越界。
        first_seq = source_rows["events"][0][0]
        assert first_seq == 1
        for through, want_n in ((0, 0), (3, 3), (9, 4), (200, total_events)):
            res = store.clone_session_storage(
                sid, f"b-{through}", through_seq=through)
            assert res.events_copied == want_n, (through, res)
            if through == 0:
                assert res.max_seq == 0
                assert store.load_window(f"b-{through}") is None
            if through == 200:
                assert res.max_seq == source_max_seq
        # 负/布尔/非法目标路径 fail-visible 且无残留。
        for bad in (-1, True):
            try:
                store.clone_session_storage(sid, "bad-seq", through_seq=bad)
            except ValueError:
                pass
            else:
                raise AssertionError(f"非法 through_seq 未拒绝：{bad!r}")
        try:
            store.clone_session_storage(sid, "../escape")
        except ValueError:
            pass
        else:
            raise AssertionError("路径遍历目标未拒绝")
        assert not (store.sessions_dir.parent / "escape").exists()

        # ---- WAL / 活跃 reader：head/prefix 均见已提交 WAL 内容 ----
        live_j = store.open_journal("live")
        try:
            live_j.append_many([
                _ev(seq, "notice", {"n": seq}) for seq in range(1, 6)])
            reader = sqlite3.connect(
                (store.sessions_dir / "live" / DB_FILENAME).resolve().as_uri()
                + "?mode=ro", uri=True)
            try:
                reader.execute("BEGIN")
                reader.execute("SELECT COUNT(*) FROM events").fetchone()
                live_head = store.clone_session_storage("live", "live-head")
                live_prefix = store.clone_session_storage(
                    "live", "live-prefix", through_seq=4)
                reader.execute("COMMIT")
            finally:
                reader.close()
            assert live_head.events_copied == 5, live_head
            assert live_prefix.events_copied == 4, live_prefix
            live_j.append(_ev(6, "notice", {"n": 6}))
        finally:
            live_j.close()
        for target, want_seqs in (("live-head", [1, 2, 3, 4, 5]),
                                  ("live-prefix", [1, 2, 3, 4])):
            ro = store.open_journal(target, read_only=True)
            try:
                assert [int(e["seq"]) for e in ro.iter_events()] == want_seqs
            finally:
                ro.close()
        ro = store.open_journal("live", read_only=True)
        try:
            assert [int(e["seq"]) for e in ro.iter_events()] == [
                1, 2, 3, 4, 5, 6]
        finally:
            ro.close()

        # ---- 失败注入 / 目标已存在：清理 staging，不留半套 ----
        before_names = sorted(p.name for p in store.sessions_dir.iterdir())
        with mock.patch.object(
                sqlite_mod, "_normalize_staged_db",
                side_effect=RuntimeError("head-injected")):
            try:
                store.clone_session_storage(sid, "fail-head")
            except RuntimeError as exc:
                assert "head-injected" in str(exc)
            else:
                raise AssertionError("head 注入失败未传播")
        with mock.patch.object(
                sqlite_mod, "_validate_clone_sqlite_db",
                side_effect=RuntimeError("prefix-injected")):
            try:
                store.clone_session_storage(sid, "fail-prefix", through_seq=5)
            except RuntimeError as exc:
                assert "prefix-injected" in str(exc)
            else:
                raise AssertionError("prefix 注入失败未传播")
        assert not (store.sessions_dir / "fail-head").exists()
        assert not (store.sessions_dir / "fail-prefix").exists()
        assert sorted(p.name for p in store.sessions_dir.iterdir()) == \
            before_names
        assert not list(
            store.sessions_dir.parent.glob(".clone-staging-*"))
        # 目标已存在：拒绝且不改既有目标。
        head_hash = _hash_file(head_db)
        try:
            store.clone_session_storage(sid, "head")
        except FileExistsError:
            pass
        else:
            raise AssertionError("已有目标未拒绝")
        assert _hash_file(head_db) == head_hash
        # 源旁路产物保持原样（未被复制到目标，也未被修改）。
        assert _side_products(store.sessions_dir / sid) == raw_before
        assert (store.sessions_dir / sid / META_FILENAME).read_bytes() == \
            src_meta_bytes
        print("✅ SQLite clone：head 等价 + prefix raw SQL/边界/schema/大小/"
              "WAL 一致 + staging 失败清理")
    finally:
        store.close()


def test_display_projection_queries_use_indexes() -> None:
    """展示投影读取：kind 集合走 idx_events_kind_seq，event_id 走 UNIQUE 索引。"""
    store = _store()
    try:
        sid = _seed(store, "idx")
        journal = store.open_journal(sid)
        try:
            journal.append_many([
                _ev(4, "sys_reset", {}),
                _ev(5, "sys_turn_meta", {"target_event_id": "e1"}),
            ])
        finally:
            journal.close()
        db_path = store.sessions_dir / sid / DB_FILENAME
        conn = sqlite3.connect(str(db_path))
        try:
            kinds = ("sys_reset", "sys_revert", "sys_branch", "sys_reclaim",
                     "sys_turn_meta", "text_revision")
            marks = ", ".join("?" for _ in kinds)
            sql = (f"SELECT seq, event_id, kind, payload_json, created_at, "
                   f"turn_id FROM events WHERE kind IN ({marks}) "
                   "AND seq > ? AND seq <= ? ORDER BY seq ASC")
            plan = " ".join(str(r[3]) for r in conn.execute(
                "EXPLAIN QUERY PLAN " + sql, [*kinds, 0, 200]))
            assert "idx_events_kind_seq" in plan, plan
            assert "SCAN events" not in plan, plan
            plan_ids = " ".join(str(r[3]) for r in conn.execute(
                "EXPLAIN QUERY PLAN SELECT event_id, seq FROM events "
                "WHERE event_id IN (?, ?)", ("a", "b")))
            assert ("sqlite_autoindex_events_1" in plan_ids
                    or "event_id=?" in plan_ids), plan_ids
            assert "SCAN events" not in plan_ids, plan_ids
            # event.detail 单事件读取：event_id 等值走 UNIQUE 索引（不扫全表）。
            plan_one = " ".join(str(r[3]) for r in conn.execute(
                "EXPLAIN QUERY PLAN SELECT seq, event_id, kind, "
                "payload_json, created_at, turn_id FROM events "
                "WHERE event_id = ?", ("a",)))
            assert ("sqlite_autoindex_events_1" in plan_one
                    or "event_id=?" in plan_one), plan_one
            assert "SCAN events" not in plan_one, plan_one
            plan_desc = " ".join(str(r[3]) for r in conn.execute(
                "EXPLAIN QUERY PLAN SELECT seq, event_id, kind, "
                "payload_json, created_at, turn_id FROM events "
                "INDEXED BY idx_events_user_target_seq "
                "WHERE kind IN ('turn', 'sys_recovery') "
                "AND json_extract(payload_json, '$.turn.role') = 'user' "
                "AND seq > ? AND seq < ? "
                "ORDER BY seq DESC LIMIT ?", (0, 200, 10)))
            assert "idx_events_user_target_seq" in plan_desc, plan_desc
            assert "idx_events_kind_seq" not in plan_desc, plan_desc
            assert "TEMP B-TREE" not in plan_desc, plan_desc
            rows = conn.execute(
                "SELECT seq, event_id FROM events WHERE seq IN (2, 4)"
            ).fetchall()
            by_seq = {int(r[0]): str(r[1]) for r in rows}
        finally:
            conn.close()
        ro = store.open_journal(sid, read_only=True)
        try:
            got = list(ro.iter_events_by_kinds(
                ("sys_reset", "sys_turn_meta")))
            assert [int(e["seq"]) for e in got] == [4, 5], got
            seqs = ro.seqs_by_ids([by_seq[2], by_seq[4], "missing"])
            assert seqs == {by_seq[2]: 2, by_seq[4]: 4}, seqs
            desc = ro.page_user_turn_targets_before(
                before_seq=200, limit=2)
            assert all(
                ((e.get("payload") or {}).get("turn") or {}).get("role")
                == "user" for e in desc), desc
            assert [int(e["seq"]) for e in desc] == sorted(
                (int(e["seq"]) for e in desc), reverse=True), desc
            before_rebuild = desc
        finally:
            ro.close()
        # D 类目标索引缺失 ⇒ 只读 fail-visible；可写打开/rebuild_index 从
        # events 唯一真源重建，结果与重建前逐项一致。
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute("DROP INDEX idx_events_user_target_seq")
            conn.commit()
        finally:
            conn.close()
        ro = store.open_journal(sid, read_only=True)
        try:
            try:
                ro.page_user_turn_targets_before(before_seq=200, limit=2)
            except Exception as exc:  # noqa: BLE001
                assert "idx_events_user_target_seq" in str(exc), exc
            else:
                raise AssertionError("缺派生索引未 fail-visible")
        finally:
            ro.close()
        journal = store.open_journal(sid)
        try:
            conn = sqlite3.connect(str(db_path))
            try:
                conn.execute("DROP INDEX idx_events_user_target_seq")
                conn.commit()
            finally:
                conn.close()
            state = journal.rebuild_index()
            assert state["version"] == DB_SCHEMA_VERSION, state
            got_desc = journal.page_user_turn_targets_before(
                before_seq=200, limit=2)
            assert got_desc == before_rebuild, (got_desc, before_rebuild)
        finally:
            journal.close()
    finally:
        store.close()
    print("✅ display projection reads：SQLite 查询计划走 kind/event_id/目标索引 + 重建")


def test_windowed_tail_page_target_resolution() -> None:
    """窗口化尾页页外 target：页内快路径 + seqs_by_ids 批量解析 + fail-visible。"""
    from unittest import mock
    from deeparche.core.context import ConversationEvent
    from deeparche.core.event_window import DEFAULT_PAGE_LIMIT
    from deeparche.orch.sqlite_session import SqliteEventJournal

    target_id = "evt-000002-target"
    comp_id = "evt-000003-window"

    def _session_events(final_target: str, bulk: int) -> list[dict]:
        events = [
            _ev(1, "epoch", {"system": "SYS"},
                event_id="evt-000001-epoch"),
            _ev(2, "turn", _user_turn("target"), event_id=target_id),
            _ev(3, "sys_compaction", {
                "window_id": "w1",
                "from_seq": 1,
                "through_seq": 3,
                "summary_event_id": comp_id,
                "retained_tail_start_id": target_id,
                "pinned_event_ids": [],
                "prefix_event_ids": [],
                "window_event_ids": [
                    "evt-000001-epoch", target_id, comp_id],
                "reason": "compaction",
                "index": 1,
                "summary": "SUM",
            }, event_id=comp_id),
        ]
        for seq in range(4, bulk + 4):
            events.append(_ev(seq, "sys_notice", {"n": seq}))
        events.append(_ev(bulk + 4, "sys_turn_meta",
                          {"target_event_id": final_target}))
        return events

    def _append(store, sid: str, events: list[dict]) -> None:
        journal = store.open_journal(sid)
        try:
            journal.append_many(
                [ConversationEvent.from_dict(ev) for ev in events])
        finally:
            journal.close()
        store.save_index(
            sid, system_prompt="SYS", checkpoint={"baseline": "b"},
            cost_data={"schema": 2},
            message_count=DEFAULT_PAGE_LIMIT, count_is_estimate=False)

    root = Path(tempfile.mkdtemp(prefix="sqlite_tail_target_"))
    file_store = FileSessionStore(root / "file")
    store = SqliteSessionStore(root / "sqlite")
    try:
        # 3000 事件大 session：页外 target 位于展示尾页之前。
        events = _session_events(target_id, 2996)
        _append(file_store, "tail", events)
        _append(store, "tail", events)

        seq_calls: list[tuple[str, ...]] = []
        get_calls: list[str] = []
        page_sizes: list[int] = []
        iter_calls: list[int] = []
        real_seqs = SqliteEventJournal.seqs_by_ids
        real_get = SqliteEventJournal.get_event
        real_page = SqliteEventJournal.page_before
        real_iter = SqliteEventJournal.iter_events

        def _counting_seqs(self, event_ids):
            ids = tuple(str(e) for e in event_ids)
            seq_calls.append(ids)
            return real_seqs(self, ids)

        def _counting_get(self, event_id):
            get_calls.append(str(event_id))
            return real_get(self, event_id)

        def _counting_page(self, seq, limit=DEFAULT_PAGE_LIMIT):
            page = real_page(self, seq, limit)
            page_sizes.append(len(page.events))
            return page

        def _counting_iter(self, *args, **kwargs):
            iter_calls.append(1)
            return real_iter(self, *args, **kwargs)

        with mock.patch.object(SqliteEventJournal, "seqs_by_ids",
                               _counting_seqs), \
                mock.patch.object(SqliteEventJournal, "get_event",
                                  _counting_get), \
                mock.patch.object(SqliteEventJournal, "page_before",
                                  _counting_page), \
                mock.patch.object(SqliteEventJournal, "iter_events",
                                  _counting_iter):
            loaded_sql = store.load_window("tail")
        assert loaded_sql is not None
        try:
            assert loaded_sql["windowed"] is True
            # 页外 target：仅一次批量坐标查询，且只含未命中集合。
            assert seq_calls == [(target_id,)], seq_calls
            assert get_calls == [], get_calls
            # 不重扫全量事件；尾页只按页读取有界事件。
            assert iter_calls == [], "窗口化尾页不得 iter_events 全量重扫"
            assert page_sizes and sum(page_sizes) == DEFAULT_PAGE_LIMIT, (
                page_sizes)
            assert 0 < len(loaded_sql["transcript"]) <= DEFAULT_PAGE_LIMIT, (
                len(loaded_sql["transcript"]))

            loaded_file = file_store.load_window("tail")
            assert loaded_file is not None
            try:
                assert loaded_file["windowed"] is True
                assert (loaded_file["transcript"]
                        == loaded_sql["transcript"]), (
                    "File/SQLite 窗口化尾页语义不一致")
                assert [e["event_id"] for e in loaded_file["events"]] == [
                    e["event_id"] for e in loaded_sql["events"]]
            finally:
                loaded_file["event_archive"].close()

            # 页内 target 走页内 seq_by_id 快路径（不调用批量 resolver）。
            page = [
                _ev(1, "turn", _user_turn("in-page"), event_id="u-inpage"),
                _ev(2, "sys_turn_meta", {"target_event_id": "u-inpage"}),
            ]

            def _forbidden(_ids):
                raise AssertionError("页内 target 不得调用批量 resolver")

            records = SqliteSessionStore._tail_page_records(
                page, resolve_seqs=_forbidden)
            assert "u-inpage" in [r.event_id for r in records], records

            # 无 resolver 时页外 target 仍 fail-visible（缺陷原状守卫）。
            ro = store.open_journal("tail", read_only=True)
            try:
                tail = store._display_tail_events(
                    ro, int(ro.latest_seq() or 0))
                assert target_id not in {str(e["event_id"]) for e in tail}
                try:
                    SqliteSessionStore._tail_page_records(tail)
                except ValueError as exc:
                    assert target_id in str(exc), exc
                else:
                    raise AssertionError(
                        "页外 target 无 resolver 时必须 fail-visible")
            finally:
                ro.close()
        finally:
            loaded_sql["event_archive"].close()

        # target 确实不存在：两个后端都 fail-visible（不静默空记录）。
        miss_id = "evt-0404-missing"
        missing_events = _session_events(miss_id, 200)
        _append(file_store, "tail-missing", missing_events)
        _append(store, "tail-missing", missing_events)
        for label, target_store in (("sqlite", store), ("file", file_store)):
            try:
                target_store.load_window("tail-missing")
            except ValueError as exc:
                assert miss_id in str(exc), (label, exc)
            else:
                raise AssertionError(f"{label}: target 缺失必须 fail-visible")
        print("✅ 窗口化尾页 target：页内快路径 + 页外批量坐标 + 缺失 fail-visible")
    finally:
        file_store.close()
        store.close()


def main() -> None:
    failed = 0
    total = 0
    for fn in (test_schema_meta_cache_and_size,
               test_events_append_only_pages_and_rollback,
               test_window_query_and_load_window_at,
               test_branch_query,
               test_meta_cache_rebuild_and_atomic,
               test_recover_window_idempotent,
               test_load_window_is_pure_read,
               test_save_index_requires_count_flag_on_new,
               test_set_name_and_update_checkpoint,
               test_attachments_entries_and_copy,
               test_legacy_file_format_fail_visible,
               test_scan_sessions_mixed_workspace_diagnostics,
               test_list_reads_meta_without_opening_db,
               test_transcript_parity_file_vs_sqlite,
               test_extra_entries_copy_move_delete,
                test_copy_live_journal_snapshot,
                test_product_factory_returns_sqlite,
                test_clone_storage_sqlite_deep,
                test_display_projection_queries_use_indexes,
                test_windowed_tail_page_target_resolution):
        total += 1
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            failed += 1
            import traceback
            traceback.print_exc()
            print(f"❌ {fn.__name__} 失败: {exc}")
    if failed:
        print(f"\nSQLite 会话存储核心：{total - failed}/{total} 通过")
        sys.exit(1)
    print(f"\nSQLite 会话存储核心全部通过 ✅（{total} 项）")


if __name__ == "__main__":
    main()
