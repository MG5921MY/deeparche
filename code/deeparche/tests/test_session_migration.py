#!/usr/bin/env python3
"""0.50.10 File 会话 → per-session SQLite 迁移测试（PLAN-000446 Phase 3 / OUT-000705）。

覆盖：
- dry-run 不写盘；will_migrate/failed 分类；
- 有 session.json / events-only / fork / 多段 / 附件 / 旁路产物；
- 字段映射：meta/identity/fork/system/system_spec/checkpoint/cost/events；
- event_id/seq/turn/成本/附件不丢；torn tail 显式报告；
- 失败不替换目标（原子性）与 unknown/fail-visible；
- 幂等 / keep-old 备份 / delete-old；
- 隔离输出模式（源只读）；
- 新运行时对旧格式 fail-visible、迁移后 list/open/load_window 正常；
- CLI --dry-run/--json/--report/--sha256；
- 迁移管理面位置（product/migrations）与 registry 静态元数据（不自动迁移）。

运行：python tests/test_session_migration.py
"""

from __future__ import annotations

import ast
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

from deeparche.core.context import ConversationEvent  # noqa: E402
from deeparche.product.orch.config import InputAttachmentConfig  # noqa: E402
from deeparche.product.orch.input_attachment import (  # noqa: E402
    InputAttachmentService,
)
from deeparche.product.orch.paths import session_uploads_dir  # noqa: E402
from deeparche.product.orch.session_store import make_session_store  # noqa: E402
from deeparche.product.migrations.session_storage import (  # noqa: E402
    BACKUP_DIRNAME,
    MIGRATION_FORMAT,
    STAGING_DIRNAME,
    STATUS_ALREADY,
    STATUS_CONFLICT,
    STATUS_FAILED,
    STATUS_MIGRATED,
    STATUS_WILL_MIGRATE,
    main as migration_main,
    migrate_sessions,
)
from deeparche.orch.session import (  # noqa: E402
    FileSessionStore,
    SessionIndexUnsupported,
)
from deeparche.orch.sqlite_session import (  # noqa: E402
    ATTACHMENTS_DIRNAME,
    DB_FILENAME,
    META_FILENAME,
    SqliteSessionStore,
)

TS = "2026-12-01T00:00:00Z"


# ============================================================
# fixtures
# ============================================================

def _sessions_dir() -> Path:
    root = Path(tempfile.mkdtemp(prefix="session_migration_"))
    sessions = root / ".deeparche" / "sessions"
    sessions.mkdir(parents=True)
    return sessions


def _event(seq: int, kind: str, payload: dict, *, ts: str = TS) -> dict:
    return {
        "event_id": f"evt-{seq:06d}-{seq:08x}",
        "seq": int(seq),
        "kind": kind,
        "payload": payload,
        "ts": ts,
    }


def _user_turn(event_id: str = "u1", text: str = "hi") -> dict:
    return {"turn": {"role": "user", "event_id": event_id,
                     "parts": [{"type": "text", "text": text}]}}


def _assistant_turn(event_id: str = "a1", *, input_tokens: int = 3,
                    output_tokens: int = 2) -> dict:
    return {
        "turn": {"role": "assistant", "event_id": event_id,
                 "parts": [{"type": "text", "text": "ok"}]},
        "usage": {"input_tokens": input_tokens,
                  "output_tokens": output_tokens, "calls": 1},
    }


def _write_events(directory: Path, events: list[dict], *,
                  by_segment: list[int] | None = None,
                  torn_line: str = "") -> None:
    """按 ``by_segment`` 切分写到 ``events.jsonl.N``（旧→新）。"""
    groups: list[list[dict]]
    if by_segment:
        groups = []
        start = 0
        for size in by_segment:
            groups.append(events[start:start + size])
            start += size
        if start < len(events):
            groups.append(events[start:])
    else:
        groups = [events]
    if not groups:
        groups = [[]]
    # 最后一个组写 events.jsonl；其余写 .N（N=组数-1 ... 1）
    for index, group in enumerate(groups[:-1]):
        number = len(groups) - 1 - index
        text = "\n".join(json.dumps(e, ensure_ascii=False) for e in group)
        (directory / f"events.jsonl.{number}").write_text(
            text + ("\n" if text else ""), encoding="utf-8")
    text = "\n".join(json.dumps(e, ensure_ascii=False) for e in groups[-1])
    if text:
        text += "\n"
    text += torn_line
    (directory / "events.jsonl").write_text(text, encoding="utf-8")


def _write_index(directory: Path, *, session_id: str, name: str = "",
                 created: float = 100.5, last_active: float = 200.25,
                 message_count: int = 2, count_is_estimate: bool = False,
                 system_prompt: str = "SYS",
                 system_spec: dict | None = None,
                 cost_data: dict | None = None,
                 checkpoint: dict | None = None,
                 fork: dict | None = None) -> None:
    payload = {
        "format": "session-index",
        "meta": {
            "session_id": session_id,
            "role": "default",
            "created_at": created,
            "last_active": last_active,
            "message_count": message_count,
            "count_is_estimate": count_is_estimate,
            "name": name,
        },
        "system_prompt": system_prompt,
        "system_spec": system_spec,
        "cost_data": cost_data or {},
        "checkpoint": checkpoint or {},
    }
    if fork:
        payload["fork"] = fork
    (directory / "session.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _workspace(sessions: Path) -> Path:
    return sessions.parent.parent


def _uploads_root(sessions: Path) -> Path:
    return _workspace(sessions) / ".deeparche" / "uploads"


def _seed_legacy_uploads(sessions: Path, sid: str, *,
                         attachment_id: str = "att-legacy001",
                         safe_name: str = "pic.png",
                         payload: bytes = b"PNG-LEGACY",
                         status: str = "ready",
                         session_id: str | None = None,
                         meta_overrides: dict | None = None) -> dict:
    base = _uploads_root(sessions) / sid
    adir = base / attachment_id
    adir.mkdir(parents=True)
    (adir / safe_name).write_bytes(payload)
    meta = {
        "schema": 1,
        "attachment_id": attachment_id,
        "session_id": session_id or sid,
        "work_dir": str(_workspace(sessions)),
        "display_name": safe_name,
        "media_type": "image/png",
        "size_bytes": len(payload),
        "sha256": hashlib.sha256(payload).hexdigest(),
        "safe_name": safe_name,
        "relative_path": (f".deeparche/uploads/{sid}/{attachment_id}/"
                          f"{safe_name}"),
        "status": status,
        "created_at": "2026-12-01T00:00:00Z",
        "created_at_epoch": 1796000000.0,
        "bound_at": "" if status == "ready" else "2026-12-01T01:00:00Z",
    }
    if meta_overrides:
        meta.update(meta_overrides)
    (adir / ".input-attachment.json").write_text(
        json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    (base / ".input-attachment.lock").write_text("", encoding="utf-8")
    return {"root": base, "adir": adir, "attachment_id": attachment_id,
            "safe_name": safe_name, "payload": payload, "meta": meta}


def _seed_index(sessions: Path, sid: str = "abc123def456",
                *, with_uploads: bool = True) -> dict:
    directory = sessions / sid
    directory.mkdir()
    events = [
        _event(1, "epoch", {"system": "SYS", "tools": []}),
        _event(2, "turn", _user_turn("u1")),
        _event(3, "turn", _assistant_turn("a1")),
        _event(4, "turn", _user_turn("u2", "again")),
        _event(5, "turn", _assistant_turn("a2", input_tokens=4,
                                          output_tokens=1)),
    ]
    _write_events(directory, events, by_segment=[2, 1])
    (directory / "events.jsonl.index").write_text(
        '{"version": 2, "stride": 64}', encoding="utf-8")
    cost = {"schema": 2,
            "total": {"input_tokens": 99, "output_tokens": 88, "calls": 2},
            "marker": "keep"}
    checkpoint = {"agent": "reviewer", "agent_type": "subagent",
                  "parent": "parent-1", "root": "root-1",
                  "lineage": ["parent-1"], "model": "m1", "provider": "p1"}
    fork = {"parent_session_id": "fork-parent",
            "root_session_id": "fork-root",
            "from_event_id": "evt-fork",
            "from_seq": 7,
            "name": "fork-name"}
    _write_index(directory, session_id=sid, name="迁移会话",
                 created=100.5, last_active=200.25, message_count=2,
                 system_prompt="SYS", system_spec={"identity": "spec"},
                 cost_data=cost, checkpoint=checkpoint, fork=fork)
    attachments = directory / ATTACHMENTS_DIRNAME
    attachments.mkdir()
    (attachments / "note.txt").write_text("附件内容", encoding="utf-8")
    (attachments / "blob.bin").write_bytes(b"\x00\x01\x02")
    sidecar = sessions / f"{sid}.state"
    sidecar.mkdir()
    (sidecar / "todo.json").write_text(json.dumps({
        "schema": "todo/v1",
        "updated_at": 1796000001.0,
        "data": {"items": [1]},
    }), encoding="utf-8")
    uploads = (_seed_legacy_uploads(sessions, sid)
               if with_uploads else None)
    return {"events": events, "cost": cost, "checkpoint": checkpoint,
            "fork": fork, "sid": sid, "sidecar": sidecar,
            "uploads": uploads}


def _seed_events_only(sessions: Path, sid: str = "123456789abc") -> dict:
    directory = sessions / sid
    directory.mkdir()
    events = [
        _event(1, "epoch", {"system": "SYS-ONLY", "tools": []}),
        _event(2, "turn", _user_turn("u1")),
        _event(3, "turn", _assistant_turn("a1", input_tokens=5,
                                          output_tokens=4)),
    ]
    _write_events(directory, events)
    return {"events": events, "sid": sid}



# ============================================================
# tests
# ============================================================

def test_dry_run_writes_nothing_and_classifies() -> None:
    sessions = _sessions_dir()
    index = _seed_index(sessions)
    events_only = _seed_events_only(sessions)
    uploads = _uploads_root(sessions)
    before = sorted(str(p.relative_to(sessions.parent)) for p in
                    sessions.parent.rglob("*"))
    before_uploads = sorted(str(p.relative_to(uploads)) for p in
                            uploads.rglob("*"))
    report = migrate_sessions(
        sessions, uploads_dir=uploads, dry_run=True)
    after = sorted(str(p.relative_to(sessions.parent)) for p in
                   sessions.parent.rglob("*"))
    after_uploads = sorted(str(p.relative_to(uploads)) for p in
                           uploads.rglob("*"))
    assert before == after, "dry-run 不得创建/删除任何文件"
    assert before_uploads == after_uploads, "dry-run 不得改动旧 uploads"
    assert report["format"] == MIGRATION_FORMAT
    assert report["summary"]["will_migrate"] == 2, report["summary"]
    assert report["summary"]["failed"] == 0, report["summary"]
    assert report["summary"]["uploads_processed"] == 1, report["summary"]
    by_id = {r["session_id"]: r for r in report["sessions"]}
    assert by_id[index["sid"]]["events"]["count"] == 5
    assert by_id[events_only["sid"]]["events"]["count"] == 3
    assert by_id[index["sid"]]["status"] == STATUS_WILL_MIGRATE
    assert by_id[index["sid"]]["state"]["status"] == "will_move"
    assert by_id[index["sid"]]["uploads"]["status"] == "will_move"
    assert by_id[index["sid"]]["uploads"]["files"] == 3, \
        by_id[index["sid"]]["uploads"]
    unknown = by_id[events_only["sid"]]["fields"]["unknown"]
    assert "checkpoint" in unknown and "fork" in unknown, unknown
    assert not (sessions / index["sid"] / DB_FILENAME).exists()
    assert not (sessions / BACKUP_DIRNAME).exists()
    assert (uploads / index["sid"] / "att-legacy001" / "pic.png").is_file()
    print("✅ dry-run 零写入 + will_migrate/failed 分类 + assets 计划")


def test_migrate_index_session_all_fields() -> None:
    sessions = _sessions_dir()
    fixture = _seed_index(sessions)
    sid = fixture["sid"]
    uploads = fixture["uploads"]
    report = migrate_sessions(sessions, uploads_dir=_uploads_root(sessions))
    assert report["summary"]["migrated"] == 1, report["summary"]
    record = report["sessions"][0]
    assert record["status"] == STATUS_MIGRATED
    assert record["events"]["count"] == 5
    assert record["events"]["torn_dropped"] == 0
    assert record["state"]["files"] == 1, record["state"]
    assert record["uploads"]["files"] == 3, record["uploads"]
    assert record["uploads"]["attachments"] == 1
    assert record["uploads"]["refs_rewritten"] == 1
    directory = sessions / sid
    assert (directory / DB_FILENAME).is_file()
    assert (directory / META_FILENAME).is_file()
    assert not (directory / "events.jsonl").exists(), "旧事件应移入备份"
    assert not (directory / "session.json").exists(), "旧索引应移入备份"
    backups = list((sessions / BACKUP_DIRNAME).rglob("session.json"))
    assert len(backups) == 1, "默认 keep-old 必须保留旧索引备份"
    assert not list(directory.glob("events.jsonl*")), \
        "原地迁移后会话目录不得残留旧事件/索引文件（无旧新双写）"
    backup_names = {p.name for p in (sessions / BACKUP_DIRNAME).rglob("*")
                    if p.is_file()}
    assert {"session.json", "events.jsonl", "events.jsonl.1",
            "events.jsonl.index"} <= backup_names, backup_names
    assert not (sessions / f"{sid}.state").exists(), \
        "旧 sibling .state 应移入备份"
    assert not uploads["root"].exists(), "旧 workspace uploads 应移入备份"
    backup_files = {p.name for p in (sessions / BACKUP_DIRNAME).rglob("*")
                    if p.is_file()}
    assert {"todo.json", "pic.png", ".input-attachment.json"} \
        <= backup_files, backup_files
    assert (directory / ATTACHMENTS_DIRNAME / "note.txt").is_file()
    assert (directory / ".state" / "todo.json").is_file()
    target_upload = (directory / ATTACHMENTS_DIRNAME / "uploads"
                     / uploads["attachment_id"])
    assert (target_upload / uploads["safe_name"]).is_file()
    meta = json.loads((target_upload / ".input-attachment.json").read_text(
        encoding="utf-8"))
    assert meta["relative_path"] == (
        f".deeparche/sessions/{sid}/attachments/uploads/"
        f"{uploads['attachment_id']}/{uploads['safe_name']}"), meta
    assert meta["work_dir"] == str(_workspace(sessions)), meta
    store = make_session_store(sessions)
    try:
        metas = {m.session_id: m for m in store.list_sessions()}
        meta_row = metas[sid]
        assert meta_row.name == "迁移会话"
        assert meta_row.role == "default"
        assert meta_row.created_at == 100.5
        assert meta_row.last_active == 200.25
        assert meta_row.message_count == 2
        assert meta_row.count_is_estimate is False
        assert meta_row.agent_kind == "subagent"
        assert meta_row.parent_session_id == "parent-1"
        assert meta_row.root_session_id == "root-1"
        assert meta_row.depth == 1
        assert meta_row.agent == "reviewer"
        assert meta_row.fork_parent_session_id == "fork-parent"
        assert meta_row.fork_root_session_id == "fork-root"
        assert meta_row.forked_from_event_id == "evt-fork"
        assert meta_row.forked_at_seq == 7
        assert meta_row.fork_name == "fork-name"

        loaded = store.load_window(sid)
        assert loaded is not None
        assert loaded["system_prompt"] == "SYS"
        assert loaded["system_spec"] == {"identity": "spec"}
        assert loaded["checkpoint"] == fixture["checkpoint"]
        assert loaded["cost_data"] == fixture["cost"]
        assert loaded["fork"] == fixture["fork"]
        got = [(e["seq"], e["event_id"], e["kind"], e["payload"])
               for e in loaded["events"]]
        want = [(e["seq"], e["event_id"], e["kind"], e["payload"])
                for e in fixture["events"]]
        assert got == want, "event_id/seq/kind/payload 必须逐条一致"
        entries = [e.rel for e in store.session_entries(sid)]
        assert any(rel.endswith("attachments/note.txt") for rel in entries)
        assert any(rel.endswith("attachments/uploads/"
                                + uploads["attachment_id"] + "/"
                                + uploads["safe_name"])
                   for rel in entries), entries
        assert any(rel.endswith(".state/todo.json") for rel in entries), entries
    finally:
        store.close()
    state = json.loads((sessions / sid / ".state" / "todo.json").read_text(
        encoding="utf-8"))
    assert state["data"] == {"items": [1]}, state
    service = InputAttachmentService(
        str(_workspace(sessions)), config=InputAttachmentConfig())
    info = service.storage(sid)
    assert (info.files, info.bound, info.unbound) == (1, 0, 1), info
    turn = service.start_turn(sid, "看图", [uploads["attachment_id"]])
    assert turn.attachments[0].workspace_relative_path == (
        f".deeparche/sessions/{sid}/attachments/uploads/"
        f"{uploads['attachment_id']}/{uploads['safe_name']}")
    assert (Path(_workspace(sessions))
            / turn.attachments[0].workspace_relative_path).is_file()
    conn = sqlite3.connect(str(sessions / sid / DB_FILENAME))
    try:
        turn_ids = dict(conn.execute(
            "SELECT seq, turn_id FROM events WHERE seq IN (2, 3)").fetchall())
    finally:
        conn.close()
    assert turn_ids[2] == "u1", turn_ids
    assert turn_ids[3] == "a1", turn_ids
    shutil.rmtree(sessions / BACKUP_DIRNAME)
    store = SqliteSessionStore(sessions)
    try:
        assert store.load_window(sid)["system_prompt"] == "SYS", \
            "删除旧文件备份后新存储仍须独立可读"
    finally:
        store.close()
    print("✅ 有 session.json：字段/identity/fork/事件/成本/附件/旁路产物"
          " + .state/uploads 会话内 + refs 改写")


def test_migrate_events_only_derivations() -> None:
    sessions = _sessions_dir()
    fixture = _seed_events_only(sessions)
    sid = fixture["sid"]
    report = migrate_sessions(sessions)
    record = report["sessions"][0]
    assert record["status"] == STATUS_MIGRATED, record
    assert record["source"] == "events_only"
    assert record["events"]["count"] == 3
    derived = record["fields"]["derived"]
    assert "cost_data" in derived and "system_prompt" in derived, derived
    assert "session_id" in derived and "message_count" in derived, derived
    unknown = record["fields"]["unknown"]
    assert "checkpoint" in unknown and "fork" in unknown, unknown
    assert "name" in unknown and "message_count" in unknown, unknown
    store = SqliteSessionStore(sessions)
    try:
        meta = {m.session_id: m for m in store.list_sessions()}[sid]
        assert meta.name == ""
        assert meta.message_count == -1
        assert meta.count_is_estimate is True
        assert meta.last_active > 0
        loaded = store.load_window(sid)
        assert loaded is not None
        assert loaded["system_prompt"] == "SYS-ONLY"
        assert loaded["checkpoint"] == {}
        assert loaded["fork"] == {}
        assert loaded["cost_data"]["total"]["input_tokens"] == 5
        assert loaded["cost_data"]["total"]["output_tokens"] == 4
        assert [(e["seq"], e["event_id"]) for e in loaded["events"]] == [
            (e["seq"], e["event_id"]) for e in fixture["events"]]
    finally:
        store.close()
    print("✅ events-only：id/meta 推导（name 空、count 未知）+ 成本/系统")


def test_output_mode_attachments_sidecar_and_readonly_source() -> None:
    sessions = _sessions_dir()
    fixture = _seed_index(sessions)
    sid = fixture["sid"]
    out = sessions.parent / "isolated_sessions"
    report = migrate_sessions(
        sessions, output_sessions_dir=out,
        uploads_dir=_uploads_root(sessions))
    assert report["summary"]["migrated"] == 1, report["summary"]
    assert report["uploads"]["mode"] == "explicit", report["uploads"]
    source = sessions / sid
    assert (source / "events.jsonl").is_file(), "输出模式不得移动/删除源文件"
    assert (source / "session.json").is_file()
    assert fixture["sidecar"].is_dir(), "输出模式不得移动源 sibling .state"
    assert fixture["uploads"]["root"].is_dir(), "输出模式不得移动源 uploads"
    assert not (source / DB_FILENAME).exists(), "输出模式不得改动源会话"
    target = out / sid
    assert (target / DB_FILENAME).is_file()
    assert (target / META_FILENAME).is_file()
    assert (target / ATTACHMENTS_DIRNAME / "note.txt").read_text(
        encoding="utf-8") == "附件内容"
    assert (target / ATTACHMENTS_DIRNAME / "blob.bin").read_bytes() \
        == b"\x00\x01\x02"
    assert (target / ".state" / "todo.json").is_file()
    assert not (out / f"{sid}.state").exists(), "输出不得使用旧 sibling .state"
    target_upload = (target / ATTACHMENTS_DIRNAME / "uploads"
                     / fixture["uploads"]["attachment_id"])
    assert (target_upload / fixture["uploads"]["safe_name"]).is_file()
    meta = json.loads((target_upload / ".input-attachment.json").read_text(
        encoding="utf-8"))
    assert meta["relative_path"] == (
        f".deeparche/sessions/{sid}/attachments/uploads/"
        f"{fixture['uploads']['attachment_id']}/"
        f"{fixture['uploads']['safe_name']}")
    record = report["sessions"][0]
    assert record["state"]["files"] == 1, record["state"]
    assert record["uploads"]["files"] == 3, record["uploads"]
    assert record["state"]["cleanup"]["mode"] == "source_preserved"
    assert record["uploads"]["cleanup"]["mode"] == "source_preserved"
    store = SqliteSessionStore(out)
    try:
        assert [m.session_id for m in store.list_sessions()] == [sid]
        assert store.load_window(sid)["system_prompt"] == "SYS"
    finally:
        store.close()
    print("✅ 隔离输出：源只读 + 附件/旁路产物复制（新 session-local）"
          " + refs 改写 + 目标可加载")


def test_failure_atomic_and_unknown_fails() -> None:
    sessions = _sessions_dir()
    bad = sessions / "bad000000001"
    bad.mkdir()
    (bad / "events.jsonl").write_text(
        json.dumps(_event(1, "epoch", {"system": "S"})) + "\n"
        + "NOT JSON\n"
        + json.dumps(_event(3, "turn", _user_turn())) + "\n",
        encoding="utf-8")
    unknown = sessions / "unknown00001"
    unknown.mkdir()
    _write_events(unknown, [_event(1, "epoch", {"system": "U"})])
    (unknown / "weird.txt").write_text("x", encoding="utf-8")
    good = _seed_events_only(sessions, "good00000001")
    before_bad = sorted(p.name for p in bad.iterdir())
    report = migrate_sessions(sessions)
    by_id = {r["session_id"]: r for r in report["sessions"]}
    assert by_id["bad000000001"]["status"] == STATUS_FAILED
    assert "EventLogCorrupt" in by_id["bad000000001"]["error"]
    assert by_id["unknown00001"]["status"] == STATUS_FAILED
    assert "未知文件" in by_id["unknown00001"]["error"], (
        by_id["unknown00001"]["error"])
    assert by_id[good["sid"]]["status"] == STATUS_MIGRATED
    assert not (bad / DB_FILENAME).exists(), "失败不得替换目标"
    assert not (bad / META_FILENAME).exists()
    assert sorted(p.name for p in bad.iterdir()) == before_bad
    assert not (unknown / DB_FILENAME).exists()
    print("✅ 失败原子：损坏/未知文件不替换目标；其它会话继续迁移")


def test_idempotent_keep_old_and_delete_old() -> None:
    sessions = _sessions_dir()
    fixture = _seed_index(sessions)
    sid = fixture["sid"]
    first = migrate_sessions(sessions, uploads_dir=_uploads_root(sessions))
    assert first["summary"]["migrated"] == 1
    backups = list((sessions / BACKUP_DIRNAME).rglob("session.json"))
    assert len(backups) == 1
    assert (sessions / sid / ".state" / "todo.json").is_file()
    assert (sessions / sid / "attachments" / "uploads"
            / fixture["uploads"]["attachment_id"]
            / fixture["uploads"]["safe_name"]).is_file()
    second = migrate_sessions(sessions, uploads_dir=_uploads_root(sessions))
    assert second["summary"]["already_migrated"] == 1, second["summary"]
    assert second["summary"]["migrated"] == 0
    assert list((sessions / BACKUP_DIRNAME).rglob("session.json")) == backups
    assert not (sessions / f"{sid}.state").exists()
    assert not fixture["uploads"]["root"].exists()

    sessions2 = _sessions_dir()
    fixture2 = _seed_index(sessions2)
    sid2 = fixture2["sid"]
    report = migrate_sessions(
        sessions2, uploads_dir=_uploads_root(sessions2), keep_old=False)
    assert report["summary"]["migrated"] == 1
    directory = sessions2 / sid2
    assert not (directory / "events.jsonl").exists(), "delete-old 应删除旧事件"
    assert not (directory / "session.json").exists()
    assert not (sessions2 / BACKUP_DIRNAME).exists()
    assert (directory / ATTACHMENTS_DIRNAME / "note.txt").is_file()
    assert (directory / ".state" / "todo.json").is_file()
    assert (directory / "attachments" / "uploads"
            / fixture2["uploads"]["attachment_id"]
            / fixture2["uploads"]["safe_name"]).is_file()
    assert not (sessions2 / f"{sid2}.state").exists()
    assert not fixture2["uploads"]["root"].exists()
    print("✅ 幂等 + keep-old 备份 / delete-old 清理"
          "（附件/旁路产物/会话内 .state/uploads）")


def test_conflict_does_not_overwrite() -> None:
    sessions = _sessions_dir()
    fixture = _seed_index(sessions)
    sid = fixture["sid"]
    out = sessions.parent / "out_conflict"
    target = out / sid
    target.mkdir(parents=True)
    marker = target / "marker.txt"
    marker.write_text("keep", encoding="utf-8")
    report = migrate_sessions(
        sessions, output_sessions_dir=out,
        uploads_dir=_uploads_root(sessions))
    record = {r["session_id"]: r for r in report["sessions"]}[sid]
    assert record["status"] == STATUS_CONFLICT, record
    assert marker.read_text(encoding="utf-8") == "keep"
    assert not (target / DB_FILENAME).exists()
    assert (sessions / sid / "events.jsonl").is_file()
    assert fixture["sidecar"].is_dir()
    assert fixture["uploads"]["root"].is_dir()
    print("✅ 目标冲突：不覆盖、不写半迁移")


def test_zero_compat_runtime_fail_visible_then_migrated() -> None:
    sessions = _sessions_dir()
    fixture = _seed_index(sessions)
    sid = fixture["sid"]
    store = SqliteSessionStore(sessions)
    try:
        scan = store.scan_sessions()
        assert scan.sessions == (), "旧会话不得进入有效列表"
        assert scan.legacy_ids == (sid,), scan.legacy_ids
        assert store.list_sessions() == [], "legacy 不得毒化集合列表"
        try:
            store.load_window(sid)
        except SessionIndexUnsupported as exc:
            text = str(exc)
            assert "0.50.10" in text, text
            assert "迁移脚本" in text, text
        else:
            raise AssertionError("旧格式 load_window 必须 fail-visible")
    finally:
        store.close()
    migrate_sessions(sessions, uploads_dir=_uploads_root(sessions))
    store = SqliteSessionStore(sessions)
    try:
        assert store.scan_sessions().legacy_ids == ()
        assert [m.session_id for m in store.list_sessions()] == [sid]
        assert store.load_window(sid)["system_prompt"] == "SYS"
    finally:
        store.close()
    assert (sessions / sid / ".state" / "todo.json").is_file()
    assert (sessions / sid / "attachments" / "uploads"
            / fixture["uploads"]["attachment_id"]
            / fixture["uploads"]["safe_name"]).is_file()
    todo = json.loads((sessions / sid / ".state" / "todo.json").read_text(
        encoding="utf-8"))
    assert todo["data"] == {"items": [1]}, todo
    print("✅ 0 兼容：迁移前 list 跳过+诊断 / 按 id fail-visible（提示脚本）"
          "→ 迁移后 list/load/.state/uploads 正常")


def test_torn_tail_and_seq_gap_reported() -> None:
    sessions = _sessions_dir()
    torn = sessions / "torn00000001"
    torn.mkdir()
    _write_events(torn, [
        _event(1, "epoch", {"system": "T"}),
        _event(2, "turn", _user_turn()),
    ], torn_line='{"event_id": "evt-broken", "seq": 3, "kind": "turn"')
    gap = sessions / "gap000000001"
    gap.mkdir()
    _write_events(gap, [
        _event(1, "epoch", {"system": "G"}),
        _event(3, "turn", _user_turn()),
    ])
    report = migrate_sessions(sessions)
    by_id = {r["session_id"]: r for r in report["sessions"]}
    assert by_id["torn00000001"]["status"] == STATUS_MIGRATED
    assert by_id["torn00000001"]["events"]["torn_dropped"] == 1
    assert by_id["torn00000001"]["events"]["count"] == 2
    assert by_id["gap000000001"]["status"] == STATUS_MIGRATED
    assert by_id["gap000000001"]["events"]["seq_gaps"] == 1
    store = SqliteSessionStore(sessions)
    try:
        assert len(store.load_window("torn00000001")["events"]) == 2
        assert len(store.load_window("gap000000001")["events"]) == 2
    finally:
        store.close()
    print("✅ torn tail 显式丢弃并报告；seq gap 保留并报告")


def test_index_without_events_migrates_as_empty_session() -> None:
    sessions = _sessions_dir()
    sid = "empty0000001"
    directory = sessions / sid
    directory.mkdir()
    _write_index(directory, session_id=sid, name="empty", message_count=0)
    report = migrate_sessions(sessions)
    record = report["sessions"][0]
    assert record["status"] == STATUS_MIGRATED, record
    assert record["events"]["count"] == 0
    store = SqliteSessionStore(sessions)
    try:
        assert [m.session_id for m in store.list_sessions()] == [sid]
        assert store.load_window(sid) is None, "无事件会话 load 必须 fail-closed"
    finally:
        store.close()
    bad_sessions = _sessions_dir()
    only_index = bad_sessions / "onlyindex001"
    only_index.mkdir()
    (only_index / "events.jsonl.index").write_text(
        '{"version": 2, "stride": 64}', encoding="utf-8")
    bad_report = migrate_sessions(bad_sessions)
    bad_record = bad_report["sessions"][0]
    assert bad_record["status"] == STATUS_FAILED, bad_record
    assert "既无 events.jsonl 也无 session.json" in bad_record["error"]
    assert not (only_index / DB_FILENAME).exists()
    print("✅ 仅索引无事件：有索引迁移为空会话；只有派生索引失败可见")


def test_invalid_index_fails_visible() -> None:
    sessions = _sessions_dir()
    sid = "badindex0001"
    directory = sessions / sid
    directory.mkdir()
    _write_events(directory, [_event(1, "epoch", {"system": "S"})])
    (directory / "session.json").write_text(
        json.dumps({"format": "session-index",
                    "meta": {"session_id": sid, "role": "default",
                             "created_at": 1, "last_active": 1,
                             "message_count": 0, "name": ""}}),
        encoding="utf-8")
    report = migrate_sessions(sessions)
    record = report["sessions"][0]
    assert record["status"] == STATUS_FAILED, record
    assert "count_is_estimate" in record["error"]
    assert not (directory / DB_FILENAME).exists()
    print("✅ 旧索引缺 count_is_estimate：显式失败（不猜测、不写目标）")


def test_cli_json_report_sha256() -> None:
    sessions = _sessions_dir()
    fixture = _seed_index(sessions)
    report_path = sessions.parent / "migration-report.json"
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = migration_main([
            "--sessions-dir", str(sessions), "--dry-run", "--json",
            "--uploads-dir", str(_uploads_root(sessions)),
            "--report", str(report_path),
        ])
    assert code == 0, code
    data = json.loads(buffer.getvalue())
    assert data["format"] == MIGRATION_FORMAT
    assert data["summary"]["will_migrate"] == 1, data["summary"]
    assert data["summary"]["uploads_processed"] == 1, data["summary"]
    assert json.loads(report_path.read_text(encoding="utf-8")) == data
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = migration_main([
            "--sessions-dir", str(sessions), "--json", "--sha256",
            "--uploads-dir", str(_uploads_root(sessions)),
        ])
    assert code == 0, code
    data = json.loads(buffer.getvalue())
    record = data["sessions"][0]
    assert record["status"] == STATUS_MIGRATED
    assert record["uploads"]["files"] == 3, record["uploads"]
    sha = record["sha256"]
    assert len(sha["target_db"]) == 64
    assert len(sha["target_meta"]) == 64
    assert len(sha["source_session_json"]) == 64
    assert all(len(v) == 64 for v in sha["source_events"].values())
    assert (sessions / fixture["sid"] / ".state" / "todo.json").is_file()
    print("✅ CLI --dry-run/--json/--report/--sha256 + --uploads-dir")


def test_filesessionstore_roundtrip_migrates() -> None:
    sessions = _sessions_dir()
    sid = "fileback0001"
    store = FileSessionStore(sessions)
    try:
        journal = store.open_journal(sid)
        try:
            events = [
                ConversationEvent.from_dict(
                    _event(1, "epoch", {"system": "FILE-SYS", "tools": []})),
                ConversationEvent.from_dict(
                    _event(2, "turn", _user_turn("u1"))),
                ConversationEvent.from_dict(
                    _event(3, "turn", _assistant_turn(
                        "a1", input_tokens=7, output_tokens=2))),
            ]
            journal.append_many(events, critical=True)
        finally:
            journal.close()
        store.save_index(
            sid, name="File 后端", system_prompt="FILE-SYS",
            cost_data={},
            checkpoint={"agent": "a", "agent_type": "subagent",
                        "parent": "p", "root": "r", "lineage": ["p"]},
            system_spec={"mode": "file"}, message_count=2,
            count_is_estimate=False, created_at=321.5,
            fork={"parent_session_id": "fp", "root_session_id": "fr",
                  "from_event_id": "evt-x", "from_seq": 9, "name": "fn"})
    finally:
        store.close()
    assert (sessions / sid / "events.jsonl").is_file()
    assert (sessions / sid / "session.json").is_file()
    report = migrate_sessions(sessions)
    record = report["sessions"][0]
    assert record["status"] == STATUS_MIGRATED, record
    assert record["events"]["count"] == 3
    sqlite_store = SqliteSessionStore(sessions)
    try:
        meta = sqlite_store.list_sessions()[0]
        assert meta.name == "File 后端"
        assert meta.created_at == 321.5
        assert meta.agent_kind == "subagent"
        assert meta.parent_session_id == "p"
        assert meta.root_session_id == "r"
        assert meta.depth == 1
        assert meta.agent == "a"
        assert meta.fork_parent_session_id == "fp"
        assert meta.fork_root_session_id == "fr"
        assert meta.forked_from_event_id == "evt-x"
        assert meta.forked_at_seq == 9
        assert meta.fork_name == "fn"
        loaded = sqlite_store.load_window(sid)
        assert loaded is not None
        assert loaded["system_prompt"] == "FILE-SYS"
        assert loaded["system_spec"] == {"mode": "file"}
        assert loaded["fork"]["name"] == "fn"
        assert loaded["cost_data"]["total"]["input_tokens"] == 7
        assert loaded["cost_data"]["total"]["output_tokens"] == 2
        assert [e["kind"] for e in loaded["events"]] == [
            "epoch", "turn", "turn"]
    finally:
        sqlite_store.close()
    print("✅ File 后端真实写出（0.50.10 物理格式）→ 迁移 → SQLite 等价可读")


def test_events_only_without_epoch_reports_unknown() -> None:
    sessions = _sessions_dir()
    sid = "noepoch00001"
    directory = sessions / sid
    directory.mkdir()
    _write_events(directory, [
        _event(1, "turn", _user_turn("u1")),
        _event(2, "turn", _assistant_turn("a1", input_tokens=2,
                                          output_tokens=1)),
    ])
    report = migrate_sessions(sessions)
    record = report["sessions"][0]
    assert record["status"] == STATUS_MIGRATED, record
    assert "system_prompt" in record["fields"]["unknown"]
    assert "system_prompt" not in record["fields"]["derived"]
    assert "name" in record["fields"]["unknown"]
    store = SqliteSessionStore(sessions)
    try:
        loaded = store.load_window(sid)
        assert loaded is not None
        assert loaded["system_prompt"] == "", "不可推导 system 不伪造"
        assert loaded["checkpoint"] == {}
        assert loaded["fork"] == {}
        assert loaded["cost_data"]["total"]["input_tokens"] == 2
    finally:
        store.close()
    print("✅ events-only 无 epoch：system_prompt/name 显式 unknown，不造假")


def test_repair_meta_cache_after_interrupted_install() -> None:
    sessions = _sessions_dir()
    fixture = _seed_index(sessions)
    sid = fixture["sid"]
    first = migrate_sessions(sessions, uploads_dir=_uploads_root(sessions))
    assert first["summary"]["migrated"] == 1
    directory = sessions / sid
    meta_path = directory / META_FILENAME
    assert meta_path.is_file()
    meta_path.unlink()
    backup = next((sessions / BACKUP_DIRNAME).rglob("session.json"))
    shutil.copy2(backup, directory / "session.json")
    report = migrate_sessions(sessions, uploads_dir=_uploads_root(sessions))
    record = report["sessions"][0]
    assert record["status"] == STATUS_ALREADY, record
    assert any("修复" in w for w in record["warnings"]), record["warnings"]
    assert meta_path.is_file()
    assert not (directory / "session.json").exists(), "残留旧索引应移入备份"
    store = SqliteSessionStore(sessions)
    try:
        metas = {m.session_id: m for m in store.list_sessions()}
        assert metas[sid].name == "迁移会话"
        assert metas[sid].last_active == 200.25
        assert store.load_window(sid)["system_prompt"] == "SYS"
    finally:
        store.close()
    print("✅ 中断恢复：DB 已装/meta 缺失 → 幂等修复 cache 并清理旧文件")


def test_cli_dry_run_then_in_place_migrate() -> None:
    sessions = _sessions_dir()
    fixture = _seed_index(sessions, with_uploads=False)
    sid = fixture["sid"]
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = migration_main([
            "--sessions-dir", str(sessions), "--dry-run", "--json"])
    assert code == 0, code
    data = json.loads(buffer.getvalue())
    assert data["summary"]["will_migrate"] == 1, data["summary"]
    assert data["uploads"]["mode"] == "not_provided", data["uploads"]
    assert not (sessions / sid / DB_FILENAME).exists()
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = migration_main(["--sessions-dir", str(sessions), "--json"])
    assert code == 0, code
    data = json.loads(buffer.getvalue())
    assert data["summary"]["migrated"] == 1, data["summary"]
    assert (sessions / sid / DB_FILENAME).is_file()
    assert (sessions / sid / ".state" / "todo.json").is_file()
    store = SqliteSessionStore(sessions)
    try:
        assert [m.session_id for m in store.list_sessions()] == [sid]
    finally:
        store.close()
    print("✅ CLI --sessions-dir：dry-run 零写入 → 原地迁移成功"
          "（未提供 uploads 显式报告 not_provided）")


def test_product_cli_workspace_dry_run_and_migrate() -> None:
    sessions = _sessions_dir()
    fixture = _seed_index(sessions)
    sid = fixture["sid"]
    workspace = sessions.parent.parent
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = migration_main([
            "--workspace", str(workspace), "--dry-run", "--json"])
    assert code == 0, code
    data = json.loads(buffer.getvalue())
    assert Path(data["source_sessions_dir"]) == sessions.resolve(), \
        data["source_sessions_dir"]
    assert data["uploads"]["mode"] == "workspace", data["uploads"]
    assert data["summary"]["will_migrate"] == 1, data["summary"]
    assert data["summary"]["uploads_processed"] == 1, data["summary"]
    assert not (sessions / sid / DB_FILENAME).exists()
    assert fixture["uploads"]["root"].is_dir()
    assert fixture["sidecar"].is_dir()
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = migration_main(["--workspace", str(workspace), "--json"])
    assert code == 0, code
    data = json.loads(buffer.getvalue())
    assert data["summary"]["migrated"] == 1, data["summary"]
    assert (sessions / sid / DB_FILENAME).is_file()
    assert (sessions / sid / ".state" / "todo.json").is_file()
    assert (sessions / sid / "attachments" / "uploads"
            / fixture["uploads"]["attachment_id"]
            / fixture["uploads"]["safe_name"]).is_file()
    assert not fixture["uploads"]["root"].exists()
    assert not fixture["sidecar"].exists()
    store = SqliteSessionStore(sessions)
    try:
        assert [m.session_id for m in store.list_sessions()] == [sid]
    finally:
        store.close()
    print("✅ 产品 CLI --workspace：解析 sessions + 自动 workspace uploads"
          " → 迁移成功")


def test_migration_module_lives_in_product_migrations_only() -> None:
    package_dir = code_dir / "deeparche"
    product_dir = package_dir / "product"
    assert not (package_dir / "orch" / "session_migration.py").exists(), \
        "orch 不得保留 0.50.10 迁移模块"
    assert not (product_dir / "orch" / "session_migration.py").exists(), \
        "product/orch 不得保留迁移模块（迁移管理面在 product/migrations）"
    assert (product_dir / "migrations" / "__init__.py").is_file()
    assert (product_dir / "migrations" / "registry.py").is_file()
    assert (product_dir / "migrations" / "session_storage.py").is_file()
    assert importlib.util.find_spec("deeparche.orch.session_migration") is None
    assert importlib.util.find_spec(
        "deeparche.product.orch.session_migration") is None, \
        "旧模块路径 deeparche.product.orch.session_migration 不得可导入"
    assert importlib.util.find_spec(
        "deeparche.product.migrations.session_storage") is not None
    print("✅ 迁移核心仅存在 product/migrations/session_storage.py"
          "（orch 与旧 product.orch 路径均无模块）")


def test_registry_metadata_static_and_no_auto_migration() -> None:
    from deeparche.core.environment import NO_WINDOW_FLAGS
    from deeparche.product.migrations import (
        MIGRATIONS,
        MigrationSpec,
        get_migration,
    )
    from deeparche.product.migrations import registry as registry_module
    assert MIGRATIONS, "registry 必须至少登记一个迁移"
    assert all(isinstance(spec, MigrationSpec) for spec in MIGRATIONS)
    ids = [spec.id for spec in MIGRATIONS]
    assert len(ids) == len(set(ids)), ids
    text_fields = ("id", "from_format", "to_format", "scope", "module",
                   "entrypoint", "report_format", "backup", "staging",
                   "startup", "console_script")
    for spec in MIGRATIONS:
        for name in text_fields:
            value = getattr(spec, name)
            assert isinstance(value, str) and value.strip(), (spec.id, name)
        assert spec.idempotent is True
        assert spec.dry_run is True
        assert spec.entrypoint == f"{spec.module}:main"
        assert spec.console_script == "deeparche-migrate-sessions"
        assert spec.report_format.startswith("session-storage-migration/")
        assert get_migration(spec.id) is spec
    try:
        get_migration("no-such-migration")
    except KeyError:
        pass
    else:
        raise AssertionError("未知迁移 id 必须显式 KeyError")
    source_path = Path(registry_module.__file__)
    tree = ast.parse(source_path.read_text(encoding="utf-8"),
                     filename=str(source_path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            assert all(alias.name
                       != "deeparche.product.migrations.session_storage"
                       for alias in node.names), node.lineno
        elif isinstance(node, ast.ImportFrom):
            assert (node.module or "") \
                != "deeparche.product.migrations.session_storage", node.lineno
        elif isinstance(node, ast.Call):
            name = getattr(node.func, "id", None) \
                or getattr(node.func, "attr", None)
            assert name not in ("main", "migrate_sessions"), node.lineno
    env = dict(os.environ)
    env["PYTHONPATH"] = (str(code_dir) + os.pathsep
                         + env.get("PYTHONPATH", ""))
    probe = subprocess.run(
        [sys.executable, "-c",
         "import sys; import deeparche.product.migrations; "
         "assert 'deeparche.product.migrations.session_storage' "
         "not in sys.modules; print('registry-import-ok')"],
        capture_output=True, text=True, env=env,
        creationflags=NO_WINDOW_FLAGS)
    assert probe.returncode == 0, probe.stderr or probe.stdout
    assert "registry-import-ok" in probe.stdout, probe.stdout
    print("✅ registry：id 唯一/字段完整/不 import 执行实现/"
          "包导入不加载实现（不自动迁移）")


def test_cli_help_shows_primary_output_dir_only() -> None:
    buffer = io.StringIO()
    try:
        with contextlib.redirect_stdout(buffer):
            migration_main(["--help"])
    except SystemExit as exc:
        assert exc.code == 0, exc.code
    else:
        raise AssertionError("--help 应以 SystemExit(0) 结束")
    text = buffer.getvalue()
    assert "--workspace" in text and "--sessions-dir" in text, text
    assert "--output-dir" in text, text
    assert "--uploads-dir" in text, text
    assert "--output-sessions-dir" not in text, text
    print("✅ CLI help：--output-dir/--uploads-dir 主名，旧 "
          "--output-sessions-dir 不展示")


def test_cli_workspace_sibling_output_and_path_rejections() -> None:
    sessions = _sessions_dir()
    fixture = _seed_index(sessions)
    sid = fixture["sid"]
    workspace = sessions.parent.parent
    sibling = sessions.parent / "sessions-migrated"
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = migration_main([
            "--workspace", str(workspace), "--output-dir", str(sibling),
            "--json",
        ])
    assert code == 0, code
    data = json.loads(buffer.getvalue())
    assert data["summary"]["migrated"] == 1, data["summary"]
    assert Path(data["source_sessions_dir"]) == sessions.resolve()
    assert Path(data["target_sessions_dir"]) == sibling.resolve()
    assert (sessions / sid / "events.jsonl").is_file()
    assert not (sessions / sid / DB_FILENAME).exists()
    assert (sibling / sid / DB_FILENAME).is_file()
    assert (sibling / sid / META_FILENAME).is_file()
    assert (sibling / sid / ".state" / "todo.json").is_file()
    assert (sibling / sid / "attachments" / "uploads"
            / fixture["uploads"]["attachment_id"]
            / fixture["uploads"]["safe_name"]).is_file()
    assert not (sibling / f"{sid}.state").exists()
    assert fixture["uploads"]["root"].is_dir(), "输出模式源 uploads 保持只读"

    source_resolved = sessions.resolve()
    example = source_resolved.parent / f"{source_resolved.name}-migrated"
    for label, bad in (
            ("same", sessions),
            ("output_inside_source", sessions / "nested-out"),
            ("source_inside_output", sessions.parent)):
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = migration_main([
                "--workspace", str(workspace), "--output-dir", str(bad),
                "--json",
            ])
        assert code == 2, (label, code, buffer.getvalue())
        error = json.loads(buffer.getvalue())["error"]
        assert str(source_resolved) in error, (label, error)
        assert str(bad.resolve()) in error, (label, error)
        assert "sibling" in error and str(example) in error, (label, error)
    print("✅ CLI：--workspace 主入口 + sibling output 允许；"
          "same/nested 拒绝且报 resolved 路径与 sibling 示例")


def test_sessions_dir_explicit_uploads_and_not_provided() -> None:
    sessions = _sessions_dir()
    fixture = _seed_index(sessions)
    sid = fixture["sid"]
    report = migrate_sessions(sessions)
    assert report["uploads"]["mode"] == "not_provided", report["uploads"]
    assert report["summary"]["uploads_processed"] == 0
    assert fixture["uploads"]["root"].is_dir(), "缺省不得猜测/移动 uploads"
    assert (sessions / sid / ".state" / "todo.json").is_file()

    sessions2 = _sessions_dir()
    fixture2 = _seed_index(sessions2)
    sid2 = fixture2["sid"]
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = migration_main([
            "--sessions-dir", str(sessions2),
            "--uploads-dir", str(_uploads_root(sessions2)), "--json",
        ])
    assert code == 0, code
    data = json.loads(buffer.getvalue())
    assert data["uploads"]["mode"] == "explicit", data["uploads"]
    assert data["summary"]["uploads_processed"] == 1, data["summary"]
    assert (sessions2 / sid2 / "attachments" / "uploads"
            / fixture2["uploads"]["attachment_id"]
            / fixture2["uploads"]["safe_name"]).is_file()
    assert not fixture2["uploads"]["root"].exists()
    print("✅ --sessions-dir：未提供 uploads 明确报告；显式 --uploads-dir "
          "才迁移")


def test_uploads_conflict_orphans_and_unsupported_reported() -> None:
    sessions = _sessions_dir()
    fixture = _seed_index(sessions)
    sid = fixture["sid"]
    target_uploads = (sessions / sid / ATTACHMENTS_DIRNAME
                      / "uploads")
    target_uploads.mkdir()
    marker = target_uploads / "keep.txt"
    marker.write_text("keep", encoding="utf-8")
    orphan = _seed_legacy_uploads(sessions, "orphan000001")
    state_orphan = sessions / "stateonly0001.state"
    state_orphan.mkdir()
    (state_orphan / "goal.json").write_text("{}", encoding="utf-8")
    report = migrate_sessions(sessions, uploads_dir=_uploads_root(sessions))
    record = {r["session_id"]: r for r in report["sessions"]}[sid]
    assert record["status"] == STATUS_CONFLICT, record
    assert "attachments/uploads" in record["error"], record["error"]
    assert not (sessions / sid / DB_FILENAME).exists()
    assert marker.read_text(encoding="utf-8") == "keep"
    assert fixture["uploads"]["root"].is_dir(), "冲突不得移动旧 uploads"
    assert fixture["sidecar"].is_dir(), "冲突不得移动旧 .state"
    uploads = report["uploads"]
    orphan_ids = {item["session_id"] for item in uploads["orphans"]}
    assert "orphan000001" in orphan_ids, uploads
    assert orphan["root"].is_dir(), "无法关联的 uploads 不迁移/不删除"
    state_orphan_ids = {item["session_id"]
                        for item in uploads["state_orphans"]}
    assert "stateonly0001" in state_orphan_ids, uploads
    assert state_orphan.is_dir(), "无法关联的 .state 不迁移/不删除"
    assert report["summary"]["uploads_orphans"] >= 1, report["summary"]
    print("✅ 目标冲突 + 无法关联 uploads/.state 报告 visible"
          "（不覆盖/不迁移/不删除）")


def test_uploads_missing_metadata_preserved_and_reported() -> None:
    sessions = _sessions_dir()
    fixture = _seed_index(sessions, with_uploads=False)
    sid = fixture["sid"]
    valid = _seed_legacy_uploads(sessions, sid)
    raw_dir = valid["root"] / "att-nometa001"
    raw_dir.mkdir()
    (raw_dir / "orphan.bin").write_bytes(b"orphan-bytes")
    report = migrate_sessions(sessions, uploads_dir=_uploads_root(sessions))
    record = report["sessions"][0]
    assert record["status"] == STATUS_MIGRATED, record
    assert record["uploads"]["status"] == "partial", record["uploads"]
    unsupported = {item["attachment_id"]
                   for item in record["uploads"]["unsupported"]}
    assert "att-nometa001" in unsupported, record["uploads"]
    assert report["summary"]["uploads_unsupported_attachments"] == 1, \
        report["summary"]
    target_uploads = sessions / sid / "attachments" / "uploads"
    assert (target_uploads / "att-nometa001" / "orphan.bin").read_bytes() \
        == b"orphan-bytes", "无元数据附件原样搬运（不伪造 meta）"
    assert not (target_uploads / "att-nometa001"
                / ".input-attachment.json").exists()
    assert (target_uploads / valid["attachment_id"]
            / valid["safe_name"]).is_file()
    print("✅ 无元数据 uploads 附件原样保留并显式报告 unsupported"
          "（不伪造 schema/status/ref）")


def test_locks_never_migrated_or_deleted() -> None:
    sessions = _sessions_dir()
    fixture = _seed_index(sessions, with_uploads=False)
    sid = fixture["sid"]
    lock = sessions / ".locks" / sid / "writer.lock"
    lock.parent.mkdir(parents=True)
    lock.write_bytes(b"lock-owner")
    migrate_sessions(sessions)
    assert lock.read_bytes() == b"lock-owner", ".locks 不得删除/改写"
    backups = sessions / BACKUP_DIRNAME
    assert not any(p.name == "writer.lock" for p in backups.rglob("*"))

    sessions2 = _sessions_dir()
    fixture2 = _seed_index(sessions2, with_uploads=False)
    sid2 = fixture2["sid"]
    lock2 = sessions2 / ".locks" / sid2 / "writer.lock"
    lock2.parent.mkdir(parents=True)
    lock2.write_bytes(b"lock-owner-2")
    out = sessions2.parent / "out_locks"
    migrate_sessions(sessions2, output_sessions_dir=out)
    assert lock2.read_bytes() == b"lock-owner-2"
    assert not (out / ".locks").exists(), "输出不得复制 .locks"
    assert not any(p.name == "writer.lock" for p in out.rglob("*"))
    print("✅ .locks 原地/输出均不迁移/不复制/不删除")


def test_already_migrated_relocates_old_assets() -> None:
    sessions = _sessions_dir()
    fixture = _seed_events_only(sessions)
    sid = fixture["sid"]
    first = migrate_sessions(sessions)
    assert first["summary"]["migrated"] == 1
    sidecar = sessions / f"{sid}.state"
    sidecar.mkdir()
    (sidecar / "todo.json").write_text(json.dumps({
        "schema": "todo/v1", "updated_at": 1.0,
        "data": {"items": [2]}}), encoding="utf-8")
    uploads = _seed_legacy_uploads(
        sessions, sid, attachment_id="att-legacy002",
        safe_name="doc.txt", payload=b"doc", status="bound")
    report = migrate_sessions(sessions, uploads_dir=_uploads_root(sessions))
    record = report["sessions"][0]
    assert record["status"] == STATUS_ALREADY, record
    assert record["state"]["status"] == "migrated", record["state"]
    assert record["uploads"]["status"] == "migrated", record["uploads"]
    assert (sessions / sid / ".state" / "todo.json").is_file()
    assert (sessions / sid / "attachments" / "uploads"
            / uploads["attachment_id"] / uploads["safe_name"]).is_file()
    assert not sidecar.exists()
    assert not uploads["root"].exists()
    print("✅ 已迁移会话仍收口旧 sibling .state / workspace uploads")


def test_session_migration_module_has_no_raw_storage_dependencies() -> None:
    source_path = (code_dir / "deeparche" / "product" / "migrations"
                   / "session_storage.py")
    source = source_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(source_path))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            imported.update(f"{module}.{alias.name}"
                            for alias in node.names)
    assert "sqlite3" not in imported, "迁移工具不得 import sqlite3"
    forbidden = {
        "deeparche.orch.session._session_identity_from_index",
        "deeparche.orch.session._session_fork_from_index",
        "deeparche.orch.sqlite_session._safe_id",
        "deeparche.orch.sqlite_session.DB_FILENAME",
        "deeparche.orch.sqlite_session.META_FILENAME",
        "deeparche.orch.sqlite_session.META_FORMAT",
        "deeparche.orch.sqlite_session.META_SCHEMA_VERSION",
        "deeparche.orch.sqlite_session.DB_SCHEMA_VERSION",
        "deeparche.orch.sqlite_session.ATTACHMENTS_DIRNAME",
    }
    assert not (imported & forbidden), sorted(imported & forbidden)
    for name in imported:
        if name.startswith("deeparche."):
            symbol = name.rsplit(".", 1)[-1]
            assert not symbol.startswith("_"), name
    lowered = source.lower()
    for pattern in (r"\bpragma\b", r"\bsqlite3\b", r"\bsession_meta\b",
                    r"\bsession_state\b", r"\bsession_derived\b"):
        assert re.search(pattern, lowered) is None, (
            f"迁移工具源码不得出现 {pattern!r}")
    print("✅ AST/文本：无 sqlite3/PRAGMA/会话表 SQL/平台私有符号/物理常量")


def test_import_goes_through_platform_public_api() -> None:
    sessions = _sessions_dir()
    _seed_events_only(sessions)
    calls = {"create": 0, "write": 0, "append": 0, "validate": 0,
             "finalize": 0, "update_meta": 0}
    captured: dict[str, int] = {}
    names = {
        "create": "create_import_staging",
        "write": "write_import_snapshot",
        "append": "append_import_events",
        "validate": "validate_import_staging",
        "finalize": "finalize_import",
        "update_meta": "update_session_meta",
    }
    originals = {attr: getattr(SqliteSessionStore, attr)
                 for attr in names.values()}

    def _wrap(key: str, fn):
        def wrapped(*args, **kwargs):
            calls[key] += 1
            if key == "write":
                captured["message_count"] = int(
                    args[2].meta.message_count)
            return fn(*args, **kwargs)
        return wrapped

    try:
        for key, attr in names.items():
            setattr(SqliteSessionStore, attr, _wrap(key, originals[attr]))
        report = migrate_sessions(sessions)
    finally:
        for attr, fn in originals.items():
            setattr(SqliteSessionStore, attr, fn)
    assert report["summary"]["migrated"] == 1, report["summary"]
    assert calls["create"] == 1, calls
    assert calls["write"] == 1, calls
    assert calls["append"] >= 1, calls
    assert calls["validate"] >= 1, calls
    assert calls["finalize"] == 1, calls
    # -1（计数未知）由平台 import 直写；不得 finalize 后二次写入。
    assert captured["message_count"] == -1, captured
    assert calls["update_meta"] == 0, calls
    module = sys.modules["deeparche.product.migrations.session_storage"]
    assert not hasattr(module, "sqlite3"), "迁移工具模块不得持有 sqlite3"
    print("✅ 新格式写入/校验/finalize 全部经平台公开 API（spy；无二次写入）")


def test_finalize_failure_rolls_back_assets_and_staging() -> None:
    sessions = _sessions_dir()
    fixture = _seed_index(sessions, with_uploads=False)
    sid = fixture["sid"]
    original = SqliteSessionStore.finalize_import

    def boom(self, staging_id: str, target_id: str) -> None:
        raise RuntimeError("finalize boom")

    SqliteSessionStore.finalize_import = boom
    try:
        report = migrate_sessions(sessions)
    finally:
        SqliteSessionStore.finalize_import = original
    record = report["sessions"][0]
    assert record["status"] == STATUS_FAILED, record
    assert "finalize boom" in record["error"], record["error"]
    directory = sessions / sid
    assert not (directory / DB_FILENAME).exists(), "失败不得留下 session.db"
    assert not (directory / META_FILENAME).exists(), "失败不得留下 meta"
    assert not (directory / ".state").exists(), "资产安装必须回滚"
    assert fixture["sidecar"].is_dir(), "源 .state 不得被清理"
    assert (directory / "events.jsonl").is_file(), "旧文件不得清理"
    assert not list(sessions.glob(".migration-import-*")), "staging 必须清理"
    assert not (sessions / STAGING_DIRNAME).exists(), "资产 staging 必须清理"
    print("✅ finalize 失败：资产/平台 staging 回滚，旧文件与源资产保留")


def main() -> None:
    failed = 0
    total = 0
    for fn in (test_dry_run_writes_nothing_and_classifies,
               test_migrate_index_session_all_fields,
               test_migrate_events_only_derivations,
               test_output_mode_attachments_sidecar_and_readonly_source,
               test_failure_atomic_and_unknown_fails,
               test_idempotent_keep_old_and_delete_old,
               test_conflict_does_not_overwrite,
               test_zero_compat_runtime_fail_visible_then_migrated,
               test_torn_tail_and_seq_gap_reported,
               test_index_without_events_migrates_as_empty_session,
               test_invalid_index_fails_visible,
               test_cli_json_report_sha256,
               test_filesessionstore_roundtrip_migrates,
               test_events_only_without_epoch_reports_unknown,
               test_repair_meta_cache_after_interrupted_install,
               test_cli_dry_run_then_in_place_migrate,
               test_product_cli_workspace_dry_run_and_migrate,
               test_migration_module_lives_in_product_migrations_only,
               test_registry_metadata_static_and_no_auto_migration,
               test_cli_help_shows_primary_output_dir_only,
               test_cli_workspace_sibling_output_and_path_rejections,
               test_sessions_dir_explicit_uploads_and_not_provided,
               test_uploads_conflict_orphans_and_unsupported_reported,
               test_uploads_missing_metadata_preserved_and_reported,
               test_locks_never_migrated_or_deleted,
               test_already_migrated_relocates_old_assets,
               test_session_migration_module_has_no_raw_storage_dependencies,
               test_import_goes_through_platform_public_api,
               test_finalize_failure_rolls_back_assets_and_staging):
        total += 1
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            failed += 1
            import traceback
            traceback.print_exc()
            print(f"❌ {fn.__name__} 失败: {exc}")
    if failed:
        print(f"\n会话迁移：{total - failed}/{total} 通过")
        sys.exit(1)
    print(f"\n会话迁移全部通过 ✅（{total} 项）")


if __name__ == "__main__":
    main()
