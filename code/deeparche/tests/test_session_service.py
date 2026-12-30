"""SessionService 领域服务测试（T2 / PLAN-000406 §15.4）。

覆盖（非生命周期——目录级会话业务）：

1. list：视图过滤（main/subagent/all）+ limit + ids/tree 只影响渲染；
2. get/show：索引 + checkpoint + 历史 turn；limit 截断；未知/前缀/缺失可见；
3. rename：完整 id 改名；前缀/歧义/未命中拒绝；写失败返回 renamed False；
4. copy/move：目标工作区解析、sidecar 携带、同名拒绝、未登记/目录缺失拒绝、
   缺省源 = 当前会话、前缀候选拒绝；
5. delete：会话及全部产物（events + 旁路 `.state/`）删除；工作区保留；
6. save：委托既有统一落盘入口（`actions/base.save_session`，不复制逻辑）；
7. 边界：open/resume/close/create/fork/revert 不在服务内；
   `/sessions` handler 只调服务，不再直接完成 copy/delete/rename 存储业务。

运行：python tests/test_session_service.py
"""

import os
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.product.orch.paths import sessions_dir
from deeparche.product.orch.session_service import (
    SessionService,
    match_session_ref,
)
from deeparche.product.orch.session_store import make_session_store
from deeparche.tests.support.context_fixture import write_event_session
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: F401


_USER_ENV_KEYS = ("HOME", "USERPROFILE", "APPDATA")


def _user_toml(root: Path) -> Path:
    return root / "user_home" / ".deeparche" / "deeparche.toml"


def _isolated_user(target):
    """用户级配置指向隔离 HOME（不碰真实 `~/.deeparche/deeparche.toml`）。"""
    if isinstance(target, Path):
        home = target.parent.parent
        home.mkdir(parents=True, exist_ok=True)
        saved = {k: os.environ.get(k) for k in _USER_ENV_KEYS}
        for key in saved:
            os.environ[key] = str(home)
        return saved
    for key, value in target.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    return None


def _restore(orig) -> None:
    _isolated_user(orig)


def _store(work: Path):
    return make_session_store(sessions_dir(work))


def _peek(store, sid: str):
    """load_window 后立刻关闭读存档（SQLite 连接不占文件句柄）。"""
    loaded = store.load_window(sid)
    if isinstance(loaded, dict):
        archive = loaded.get("event_archive")
        if archive is not None:
            archive.close()
    return loaded


def _seed(store, sid: str, *, subagent: bool = False, n_pairs: int = 1,
          name: str = ""):
    messages: list[dict] = []
    for i in range(n_pairs):
        messages.append({"role": "user", "content": f"q{i}"})
        messages.append({"role": "assistant", "content": f"a{i}"})
    checkpoint = {"agent": "code"}
    if subagent:
        checkpoint.update({
            "agent_type": "subagent", "parent": "main-1",
            "root": "main-1", "lineage": ["main-1"],
        })
    write_event_session(store, sid, "sys", messages, name=name,
                        checkpoint=checkpoint)


def test_list_views_limit_and_flags():
    """list：默认 main；subagent/all 过滤；limit；ids/tree 只影响渲染。"""
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        store = _store(root)
        _seed(store, "main-1", n_pairs=1)
        _seed(store, "sub-1", subagent=True)
        _seed(store, "sub-2", subagent=True)

        service = SessionService(store, work_dir=str(root))
        page = service.list()
        assert [s.session_id for s in page.sessions] == ["main-1"], page.sessions
        assert page.total_known == 3
        assert page.view == "main"

        sub = service.list(view="subagent")
        assert {s.session_id for s in sub.sessions} == {"sub-1", "sub-2"}

        allp = service.list(view="all", limit=2, ids=True, tree=True)
        assert len(allp.sessions) == 2 and allp.ids_only and allp.tree

        print("✅ service list：视图过滤 + limit + ids/tree 渲染标志")


def test_list_cursor_pagination_tie_break_and_validation():
    """list：稳定 tie-break + keyset 多页无重复漏项 + 追加/非法游标 + limit 边界。"""
    from unittest import mock

    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        other = root / "other"
        other.mkdir()
        store = _store(root)
        with mock.patch("time.time", return_value=1234.0):
            for sid in ("b", "a", "c"):
                _seed(store, sid)
            _seed(store, "z-named", name="命名")
        service = SessionService(store, work_dir=str(root))

        full = service.list(view="all", limit=500)
        assert [m.session_id for m in full.sessions] == [
            "z-named", "a", "b", "c"], "命名优先 + last_active 倒序 + id tie-break"
        assert not full.has_more and full.next_cursor is None

        page1 = service.list(view="all", limit=2)
        assert [m.session_id for m in page1.sessions] == ["z-named", "a"]
        assert page1.has_more and page1.next_cursor
        page2 = service.list(view="all", limit=2, cursor=page1.next_cursor)
        assert [m.session_id for m in page2.sessions] == ["b", "c"]
        assert not page2.has_more and page2.next_cursor is None
        seen = [m.session_id for m in (*page1.sessions, *page2.sessions)]
        assert len(seen) == len(set(seen)) == 4, seen

        # 追加更靠前的会话（同 time/无名称 ⇒ 排到已翻页游标之前）：旧游标页不重复
        with mock.patch("time.time", return_value=1234.0):
            _seed(store, "0")
        after = service.list(view="all", limit=2, cursor=page1.next_cursor)
        assert [m.session_id for m in after.sessions] == ["b", "c"]
        assert after.total_known == 5
        fresh = service.list(view="all", limit=10)
        assert [m.session_id for m in fresh.sessions] == [
            "z-named", "0", "a", "b", "c"]

        for bad in ("not-a-cursor", "", "aaaa"):
            try:
                service.list(view="all", cursor=bad)
                raise AssertionError(f"非法 cursor 必须拒绝: {bad!r}")
            except ValueError:
                pass
        try:
            service.list(view="main", cursor=page1.next_cursor)
            raise AssertionError("跨视图 cursor 必须拒绝")
        except ValueError as exc:
            assert "视图" in str(exc), exc
        cross = SessionService(store, work_dir=str(other))
        try:
            cross.list(view="all", cursor=page1.next_cursor)
            raise AssertionError("跨工作区 cursor 必须拒绝")
        except ValueError as exc:
            assert "工作区" in str(exc), exc
        for bad_limit in (0, -1, 501, True, "2", 1.5, None):
            try:
                service.list(view="all", limit=bad_limit)
                raise AssertionError(f"非法 limit 必须拒绝: {bad_limit!r}")
            except ValueError:
                pass
        try:
            service.list(view="bogus")
            raise AssertionError("非法 view 必须拒绝")
        except ValueError:
            pass

        for sid in ("0", "b", "c"):
            store.delete(sid)
        empty = service.list(view="all", cursor=page1.next_cursor)
        assert empty.sessions == () and not empty.has_more
        assert empty.next_cursor is None
        store.close()
    print("✅ list 分页：tie-break/无重复漏项/追加语义/非法游标/limit 边界")


def test_get_show_history_limit_and_errors():
    """get/show：metadata-only detail；历史记录页/游标；limit/cursor 可见拒绝。"""
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        store = _store(root)
        _seed(store, "main-1", n_pairs=3, name="命名")

        service = SessionService(store, work_dir=str(root))
        view = service.get("main-1")
        assert not view.error and view.session_id == "main-1"
        assert view.checkpoint.get("agent") == "code"
        assert getattr(view.meta, "name", "") == "命名"
        assert not hasattr(view, "messages")
        assert not hasattr(view, "page")
        assert not hasattr(view, "limit")

        page = service.show("main-1", limit=2)
        assert not page.error and page.session_id == "main-1"
        from deeparche.product.orch.transcript_view import display_record
        rows = [display_record(rec) for rec in page.page.records]
        assert rows and all(
            {"event_id", "ts", "kind", "role", "payload", "visible"}
            <= set(row) for row in rows)
        # limit = InteractionUnit 数：2 个完整 unit（每 unit 2 条记录）。
        assert len(page.page.units) == 2
        assert len(rows) == 4
        assert page.page.has_more is True and page.page.before_cursor is not None
        assert page.page.end_seq > 0

        # 小 limit 单页只选一个完整 unit；before 连续、无重复。
        from deeparche.product.orch.transcript_view import TranscriptWindow
        journal = store.open_journal("main-1")
        try:
            window = TranscriptWindow(
                journal, page_events=2, max_cached_pages=2)
            tail = window.tail(1)
            assert tail.has_more and tail.before_cursor is not None
            older = window.before(tail.before_cursor, 1)
            assert older is not None and older.records
            assert not ({r.event_id for r in tail.records}
                        & {r.event_id for r in older.records})
            assert older.end_seq < tail.end_seq
        finally:
            journal.close()

        missing = service.show("nope")
        assert missing.error == "not_found" and missing.session_id == "nope"
        missing_detail = service.get("nope")
        assert missing_detail.error == "not_found"

        prefix = service.show("ma")
        assert prefix.error == "incomplete_id"
        assert [m.session_id for m in prefix.resolution.matches] == ["main-1"]
        for bad in (0, -1, 1001, True, "2", None):
            try:
                service.show("main-1", limit=bad)
            except ValueError:
                pass
            else:
                raise AssertionError(f"非法 limit 未拒绝: {bad!r}")
        for bad_cursor in (-1, True, "x", 1.5):
            try:
                service.show("main-1", cursor=bad_cursor)
            except ValueError:
                pass
            else:
                raise AssertionError(f"非法 cursor 未拒绝: {bad_cursor!r}")
        print("✅ service get/show：metadata-only/记录页/limit/cursor/缺失/前缀")


def test_resolve_exact_only():
    """match_session_ref：完整 id 精确；唯一前缀也不自动选择。"""
    class Meta:
        def __init__(self, sid: str) -> None:
            self.session_id = sid

    sessions = [Meta("abcd1234"), Meta("abcd9999"), Meta("zzz")]
    ok = match_session_ref(sessions, "abcd1234")
    assert ok.session_id == "abcd1234" and not ok.error

    one = match_session_ref(sessions, "zz")
    assert one.error == "incomplete_id" and len(one.matches) == 1
    many = match_session_ref(sessions, "abcd")
    assert many.error == "ambiguous" and len(many.matches) == 2
    none = match_session_ref(sessions, "nope")
    assert none.error == "not_found"
    missing_ok = match_session_ref(sessions, "nope", allow_missing=True)
    assert not missing_ok.error and missing_ok.session_id == "nope"
    print("✅ match_session_ref：完整 id / 前缀 / 歧义 / allow_missing")


def test_rename_exact_prefix_and_write_failure():
    """rename：完整 id 写入；前缀/未命中拒绝；写入失败可见。"""
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        store = _store(root)
        _seed(store, "main-1")
        _seed(store, "main-2")

        service = SessionService(store, work_dir=str(root))
        result = service.rename("main-1", "新名字")
        assert result.renamed and result.session_id == "main-1"
        names = {s.session_id: s.name for s in store.list_sessions()}
        assert names["main-1"] == "新名字"
        assert names["main-2"] == ""

        prefix = service.rename("main", "不允许")
        assert not prefix.renamed and prefix.resolution.error == "ambiguous"

        missing = service.rename("nope", "不允许")
        assert not missing.renamed and missing.resolution.error == "not_found"

        class FailingMgr:
            def list_sessions(self):
                return [type("M", (), {"session_id": "sid"})()]

            def set_name(self, sid, name):
                return False

        failed = SessionService(FailingMgr()).rename("sid", "x")
        assert not failed.renamed and failed.session_id == "sid"
        print("✅ service rename：完整id/前缀/未命中/写失败")


def test_copy_sidecar_move_and_target_errors():
    """copy/move：sidecar 携带；同名拒绝；目标未登记/缺失；缺省源。"""
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        ws_a, ws_b = root / "A", root / "B"
        ws_a.mkdir()
        ws_b.mkdir()
        store = _store(ws_a)
        _seed(store, "s1")
        state = sessions_dir(ws_a) / "s1" / ".state"
        state.mkdir(parents=True)
        (state / "tool.json").write_text("{}", encoding="utf-8")
        upload = (sessions_dir(ws_a) / "s1" / "attachments" / "uploads"
                  / "att-1" / "file.bin")
        upload.parent.mkdir(parents=True)
        upload.write_bytes(b"attachment")

        orig = _isolated_user(_user_toml(root))
        try:
            from deeparche.product.orch.workspaces import add_workspace
            add_workspace(str(ws_a))
            add_workspace(str(ws_b))
            service = SessionService(store, work_dir=str(ws_a))

            copied = service.copy("s1", "B")
            assert copied.status == "ok", copied
            assert copied.copied > 0 and not copied.moved
            assert _peek(store, "s1") is not None, "复制不动源"
            target = _store(ws_b)
            assert _peek(target, "s1") is not None
            assert (sessions_dir(ws_b) / "s1" / ".state" / "tool.json").is_file(), \
                "旁路产物随复制携带"
            assert (sessions_dir(ws_b) / "s1" / "attachments" / "uploads"
                    / "att-1" / "file.bin").read_bytes() == b"attachment", \
                "会话本地 attachments/uploads 随复制携带"

            again = service.copy("s1", "B")
            assert again.status == "exists", again
            assert _peek(store, "s1") is not None, "拒绝不丢源"

            missing = service.copy("s1", root / "nope")
            assert missing.status == "target_unregistered", missing
            ws_c = root / "C"
            ws_c.mkdir()
            add_workspace(str(ws_c))
            ws_c.rmdir()
            gone = service.copy("s1", "C")
            assert gone.status == "target_missing", gone

            _seed(store, "s2")
            prefix = service.copy("s", "B")
            assert prefix.status == "ref_error", prefix
            assert prefix.resolution.error == "ambiguous"

            no_current = service.copy("", "B")
            assert no_current.status == "no_current", no_current
            print("✅ service copy：sidecar/同名/未登记/缺失/前缀/缺省源")

            moved = SessionService(store, work_dir=str(ws_a)).move("s2", "B")
            assert moved.status == "ok" and moved.moved, moved
            assert _peek(store, "s2") is None, "--move 后源移除"
            assert _peek(_store(ws_b), "s2") is not None
            print("✅ service move：显式移动（源移除）")
        finally:
            _restore(orig)


def test_copy_target_value_error():
    """copy：目标别名歧义 ⇒ target_invalid（不静默择一）。"""
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        ws_a, ws_b, ws_c = root / "A", root / "B", root / "C"
        for p in (ws_a, ws_b, ws_c):
            p.mkdir()
        store = _store(ws_a)
        _seed(store, "s1")
        orig = _isolated_user(_user_toml(root))
        try:
            from deeparche.product.orch.workspaces import (
                add_workspace, set_alias)
            add_workspace(str(ws_a))
            add_workspace(str(ws_b))
            add_workspace(str(ws_c))
            set_alias(str(ws_b), "重复别名")
            set_alias(str(ws_c), "重复别名")
            result = SessionService(store, work_dir=str(ws_a)).copy(
                "s1", "重复别名")
            assert result.status == "target_invalid", result
            assert "歧义" in result.detail, result.detail
            print("✅ service copy：目标歧义可见拒绝")
        finally:
            _restore(orig)


def test_delete_artifacts_and_keeps_workspace():
    """delete：events + 旁路 `.state/` 全清；工作区目录保留。"""
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        store = _store(root)
        _seed(store, "s1")
        state = sessions_dir(root) / "s1" / ".state"
        state.mkdir(parents=True)
        (state / "tool.json").write_text("{}", encoding="utf-8")
        upload = (sessions_dir(root) / "s1" / "attachments" / "uploads"
                  / "att-1" / "file.bin")
        upload.parent.mkdir(parents=True)
        upload.write_bytes(b"attachment")

        service = SessionService(store, work_dir=str(root))
        assert service.delete("s1") is True
        assert not (sessions_dir(root) / "s1").exists(), "会话目录应删除"
        assert not state.exists(), "旁路产物应删除（session_entries 单源）"
        assert not upload.exists(), "会话本地 uploads 应随会话删除"
        assert root.is_dir(), "不删工作区目录"
        assert service.delete("s1") is False
        print("✅ service delete：全部产物清理 + 工作区保留")


def test_save_delegates_to_unified_entry():
    """save：委托 `actions/base.save_session`（不复制落盘逻辑）。"""
    import deeparche.product.orch.actions.base as base

    seen: list[object] = []
    orig = base.save_session
    base.save_session = lambda ctx: seen.append(ctx)
    try:
        marker = object()
        SessionService(None).save(marker)
        assert seen == [marker], seen
    finally:
        base.save_session = orig
    print("✅ service save：委托统一落盘入口")


def test_lifecycle_not_in_service_and_handler_delegates():
    """边界：生命周期不在服务；/sessions handler 只调服务。"""
    for name in ("open", "resume", "close", "create", "fork", "revert",
                 "branch"):
        assert not hasattr(SessionService, name), f"{name} 属于 T3/T4"

    src = (Path(code_dir) / "deeparche" / "product" / "orch" / "actions"
           / "session.py").read_text(encoding="utf-8")
    assert "SessionService" in src
    for needle in (".list(", ".show(", ".rename(", ".copy(", ".delete(",
                   ".save("):
        assert needle in src, f"handler 未调用服务：{needle}"
    for forbidden in ("copy_to(", "ctx.session_mgr.delete(",
                      "ctx.session_mgr.set_name("):
        assert forbidden not in src, f"handler 仍直接完成业务：{forbidden}"
    print("✅ 边界：无 lifecycle；handler 只调服务")


# ============================================================
# OUT-000707 Phase 0：旧会话列表隔离（mixed workspace）
# ============================================================

LEGACY_ID = "legacy000001"


def _iso_make_legacy(sessions: Path, sid: str = LEGACY_ID) -> Path:
    import json

    directory = sessions / sid
    directory.mkdir(parents=True, exist_ok=True)
    events = [
        {"event_id": "evt-legacy-1", "seq": 1, "kind": "epoch",
         "payload": {"system": "OLD", "tools": []},
         "ts": "2026-12-01T00:00:00Z"},
        {"event_id": "evt-legacy-2", "seq": 2, "kind": "turn",
         "payload": {"turn": {
             "role": "user", "event_id": "u-old",
             "parts": [{"type": "text", "text": "old hi"}]}},
         "ts": "2026-12-01T00:00:01Z"},
    ]
    (directory / "events.jsonl").write_text(
        "\n".join(json.dumps(e, ensure_ascii=False) for e in events) + "\n",
        encoding="utf-8")
    (directory / "session.json").write_text(
        json.dumps({
            "format": "session-index",
            "meta": {
                "session_id": sid, "role": "default",
                "created_at": 100.0, "last_active": 200.0,
                "message_count": 1, "count_is_estimate": False,
                "name": "旧会话",
            },
            "system_prompt": "OLD",
            "system_spec": {"identity": "OLD"},
            "cost_data": {},
            "checkpoint": {},
        }, ensure_ascii=False),
        encoding="utf-8")
    return directory


def _iso_snapshot(directory: Path) -> dict[str, bytes]:
    return {
        p.relative_to(directory).as_posix(): p.read_bytes()
        for p in sorted(directory.rglob("*")) if p.is_file()
    }


def _iso_assert_legacy_untouched(directory: Path,
                                 before: dict[str, bytes]) -> None:
    from deeparche.orch.sqlite_session import DB_FILENAME, META_FILENAME

    assert _iso_snapshot(directory) == before, "legacy 目录不得被修改"
    assert not (directory / DB_FILENAME).exists(), "不得为 legacy 新建 session.db"
    assert not (directory / META_FILENAME).exists(), "不得为 legacy 写 meta"


def _iso_minimal_ctx(work: Path, store, *, current_session_id: str = ""):
    from deeparche.product.orch.actions.base import CommandContext

    ctx = CommandContext(work_dir=str(work), session_mgr=store,
                         current_session_id=current_session_id,
                         writer_owner="test-root-owner")
    lines: list[str] = []
    ctx.emit = lambda text, level="info": lines.append(str(text))
    ctx._confirm_impl = lambda prompt, command, args: True
    return ctx, lines


def _iso_expect_harness_migration(call) -> None:
    from deeparche.product.harness import HarnessError

    try:
        call()
    except HarnessError as exc:
        assert exc.code == "migration_required", (exc.code, exc.message)
        assert "deeparche-migrate-sessions" in exc.message, exc.message
        return
    raise AssertionError("预期 HarnessError migration_required")


def _iso_close_context_journal(ctx) -> None:
    context = getattr(ctx, "context", None)
    journal = getattr(context, "event_journal", None)
    if journal is not None:
        try:
            journal.close()
        except Exception:  # noqa: BLE001
            pass


def test_mixed_workspace_service_ops_and_legacy_by_id():
    """mixed workspace：新 id 全操作可用；旧 id migration_required；legacy 未改。"""
    from deeparche.orch.session import SessionIndexUnsupported

    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        ws_a, ws_b = root / "A", root / "B"
        ws_a.mkdir()
        ws_b.mkdir()
        store = _store(ws_a)
        target = None
        orig = _isolated_user(_user_toml(root))
        try:
            from deeparche.product.orch.workspaces import add_workspace
            add_workspace(str(ws_a))
            add_workspace(str(ws_b))
            _seed(store, "new-1", name="新1")
            _seed(store, "new-2")
            legacy = _iso_make_legacy(sessions_dir(ws_a))
            before = _iso_snapshot(legacy)
            service = SessionService(store, work_dir=str(ws_a))

            page = service.list(view="all")
            assert {m.session_id for m in page.sessions} == {"new-1", "new-2"}
            assert page.total_known == 2
            assert page.legacy_ids == (LEGACY_ID,), page.legacy_ids
            assert page.skipped_count >= 1
            assert any(getattr(item, "reason", "") == "legacy"
                       for item in page.skipped), page.skipped

            assert service.resolve("new-1").session_id == "new-1"
            assert service.get("new-1").error == ""
            shown = service.show("new-1", limit=1)
            from deeparche.product.orch.transcript_view import display_record
            rows = [display_record(rec) for rec in shown.page.records]
            assert shown.error == "" and len(rows) == 2
            assert all(isinstance(row, dict) for row in rows)
            assert not hasattr(shown, "messages")
            renamed = service.rename("new-1", "改名")
            assert renamed.renamed and renamed.name == "改名"
            assert {m.session_id: m.name
                    for m in store.list_sessions()}["new-1"] == "改名"
            copied = service.copy("new-1", "B")
            assert copied.status == "ok", copied
            target = _store(ws_b)
            assert {m.session_id for m in target.list_sessions()} == {"new-1"}
            assert service.delete("new-2") is True
            assert {m.session_id
                    for m in service.list(view="all").sessions} == {"new-1"}

            resolution = service.resolve(LEGACY_ID)
            assert resolution.error == "migration_required", resolution
            assert "0.50.10" in resolution.detail
            assert "deeparche-migrate-sessions" in resolution.detail
            assert LEGACY_ID in resolution.detail
            old_view = service.show(LEGACY_ID)
            assert old_view.error == "migration_required", old_view
            assert "deeparche-migrate-sessions" in old_view.detail
            old_rename = service.rename(LEGACY_ID, "不应写入")
            assert not old_rename.renamed
            assert old_rename.resolution.error == "migration_required"
            old_copy = service.copy(LEGACY_ID, "B")
            assert old_copy.status == "ref_error"
            assert old_copy.resolution.error == "migration_required"
            try:
                service.delete(LEGACY_ID)
            except SessionIndexUnsupported as exc:
                text = str(exc)
                assert "迁移" in text and "deeparche-migrate-sessions" in text
            else:
                raise AssertionError("旧 id delete 必须 fail-visible")
            _iso_assert_legacy_untouched(legacy, before)
            print("✅ mixed service：新 id list/get/show/rename/copy/delete OK；"
                  "旧 id migration_required + legacy 未改")
        finally:
            if target is not None:
                target.close()
            _restore(orig)
            store.close()


def test_mixed_workspace_commands_list_and_by_id():
    """/sessions 混合列表+提示、新 id 全操作；旧 id 精确操作提示迁移。"""
    from deeparche.product.orch.actions.session import cmd_sessions

    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        ws_a, ws_b = root / "A", root / "B"
        ws_a.mkdir()
        ws_b.mkdir()
        store = _store(ws_a)
        target = None
        orig = _isolated_user(_user_toml(root))
        try:
            from deeparche.product.orch.workspaces import add_workspace
            add_workspace(str(ws_a))
            add_workspace(str(ws_b))
            _seed(store, "new-1", name="新1")
            _seed(store, "new-2")
            legacy = _iso_make_legacy(sessions_dir(ws_a))
            before = _iso_snapshot(legacy)
            ctx, lines = _iso_minimal_ctx(
                ws_a, store, current_session_id="new-1")

            result = cmd_sessions(ctx, "list --ids")
            assert result.ok, result
            ids = [line.strip() for line in lines
                   if line.strip() and "已跳过" not in line]
            assert set(ids) == {"new-1", "new-2"}, lines
            assert LEGACY_ID not in "\n".join(lines), lines
            hint = "\n".join(lines)
            assert "已跳过 1 个旧格式会话；运行 " in hint, lines
            assert "deeparche-migrate-sessions --workspace" in hint, lines
            assert str(ws_a) in hint, lines

            lines.clear()
            result = cmd_sessions(ctx, "show new-1 --limit 1")
            assert result.ok, (result, lines)
            assert any("会话: new-1" in line for line in lines), lines

            lines.clear()
            result = cmd_sessions(ctx, "rename new-1 命令改名")
            assert result.ok, (result, lines)
            assert {m.session_id: m.name
                    for m in store.list_sessions()}["new-1"] == "命令改名"

            lines.clear()
            result = cmd_sessions(ctx, "copy new-1 --to B")
            assert result.ok, (result, lines)
            target = _store(ws_b)
            assert {m.session_id for m in target.list_sessions()} == {"new-1"}

            lines.clear()
            result = cmd_sessions(ctx, "delete new-2")
            assert result.ok, (result, lines)
            assert {m.session_id for m in store.list_sessions()} == {"new-1"}

            for arg in (f"show {LEGACY_ID}", f"rename {LEGACY_ID} x",
                        f"copy {LEGACY_ID} --to B", f"delete {LEGACY_ID}",
                        f"resume main {LEGACY_ID}"):
                lines.clear()
                result = cmd_sessions(ctx, arg)
                assert result.ok is False and \
                    result.code == "migration_required", (arg, result, lines)
                text = "\n".join(lines)
                assert "deeparche-migrate-sessions" in text, (arg, lines)
                assert "0.50.10" in text or "旧格式" in text, (arg, lines)
            _iso_assert_legacy_untouched(legacy, before)
            print("✅ mixed /sessions：列表+提示、新 id show/rename/copy/delete OK；"
                  "旧 id 精确操作提示迁移")
        finally:
            if target is not None:
                target.close()
            _restore(orig)
            store.close()


def test_mixed_workspace_save_then_ids_visible():
    """mixed workspace：/save 后 /sessions --ids 可见当前 id + 旧格式提示。"""
    from types import SimpleNamespace
    from deeparche.core.context import ContextManager, SystemPromptSpec
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry
    from deeparche.llm.pricing import CostTracker
    from deeparche.product.orch.actions.base import CommandContext
    from deeparche.product.orch.actions.session import (
        cmd_new, cmd_save, cmd_sessions)

    with tempfile.TemporaryDirectory() as t:
        work = Path(t)
        store = _store(work)
        ctx = None
        try:
            legacy = _iso_make_legacy(sessions_dir(work))
            before = _iso_snapshot(legacy)
            spec = SystemPromptSpec.from_sections({"identity": "SYS"})
            system = spec.render()
            ctx = CommandContext(work_dir=str(work), session_mgr=store,
                                 writer_owner="test-root-owner")
            ctx.current_session_id = ""
            ctx.messages_log = []
            ctx.session = SimpleNamespace(
                system_message=system, system_spec=spec,
                checkpoint={"baseline": "b"})
            ctx.context = ContextManager(system, spec=spec)
            ctx.loop = AgentLoop(llm=None, context=ctx.context,
                                 tools=ToolRegistry())
            ctx.tools = ctx.loop.tools
            ctx.cost_tracker = CostTracker(pricing=None)
            lines: list[str] = []
            ctx.emit = lambda text, level="info": lines.append(str(text))
            ctx._confirm_impl = lambda prompt, command, args: True

            assert cmd_new(ctx, "").ok
            new_sid = ctx.current_session_id
            assert new_sid and ctx.pending_session is True
            assert cmd_save(ctx, "").ok
            assert ctx.pending_session is False
            lines.clear()
            result = cmd_sessions(ctx, "list --ids")
            assert result.ok, (result, lines)
            output = [line.strip() for line in lines if line.strip()]
            assert new_sid in output, lines
            assert LEGACY_ID not in output, lines
            text = "\n".join(lines)
            assert "已跳过 1 个旧格式会话" in text, lines
            assert "deeparche-migrate-sessions" in text, lines
            _iso_assert_legacy_untouched(legacy, before)
            print("✅ mixed /save 后 /sessions --ids 可见当前 id + 旧格式跳过提示")
        finally:
            if ctx is not None:
                _iso_close_context_journal(ctx)
            store.close()


def test_mixed_workspace_resume_valid_and_legacy():
    """/sessions resume：mixed workspace 新 id 恢复成功；旧 id 提示迁移不切换。"""
    from deeparche.llm.pricing import CostTracker
    from deeparche.product.orch.actions.session import cmd_sessions
    from deeparche.tests.test_commands_side_effects import make_ctx

    with tempfile.TemporaryDirectory() as t:
        work = Path(t)
        store = _store(work)
        ctx = None
        try:
            messages = [
                {"role": "user", "content": "hi-new-resume"},
                {"role": "assistant", "content": "ok-new-resume"},
            ]
            write_event_session(
                store, "new-resume", "SYS", messages, name="可恢复",
                checkpoint={"revert_stack": [], "name": None})
            legacy = _iso_make_legacy(sessions_dir(work))
            before = _iso_snapshot(legacy)
            ctx = make_ctx(str(work))
            ctx.work_dir = str(work)
            ctx.session_mgr = store
            ctx.cost_tracker = CostTracker(pricing=None)
            lines: list[str] = []
            ctx.emit = lambda text, level="info": lines.append(str(text))

            result = cmd_sessions(ctx, "resume main new-resume")
            assert result.ok, (result, lines)
            assert ctx.current_session_id == "new-resume"
            assert len(ctx.context.turns) == 2, ctx.context.turns
            assert any("恢复会话" in line for line in lines), lines

            lines.clear()
            result = cmd_sessions(ctx, f"resume main {LEGACY_ID}")
            assert result.ok is False and \
                result.code == "migration_required", (result, lines)
            text = "\n".join(lines)
            assert "deeparche-migrate-sessions" in text, lines
            assert ctx.current_session_id == "new-resume", \
                "旧 id 失败不得切换会话"
            _iso_assert_legacy_untouched(legacy, before)
            print("✅ mixed /sessions resume：新 id 恢复成功；旧 id 提示迁移且不切换")
        finally:
            if ctx is not None:
                _iso_close_context_journal(ctx)
            store.close()


def test_session_state_durable_fields_both_backends():
    """state：latest_seq/compaction/view_epoch/count_state/时间戳（File/SQLite）。"""
    from deeparche.core.context import ConversationEvent
    from deeparche.orch.session import FileSessionStore

    for label in ("sqlite", "file"):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t) / label
            root.mkdir()
            store = (_store(root) if label == "sqlite"
                     else FileSessionStore(sessions_dir(root)))
            try:
                _seed(store, "main-1", n_pairs=2, name="命名")
                service = SessionService(store, work_dir=str(root))
                ro = store.open_journal("main-1", read_only=True)
                try:
                    events = list(ro.iter_events())
                finally:
                    ro.close()
                state = service.state("main-1")
                assert not state.error, state
                assert state.session_id == "main-1"
                assert getattr(state.meta, "name", "") == "命名"
                assert state.latest_seq == int(events[-1]["seq"])
                assert state.latest_compaction_seq is None
                assert state.view_epoch == 0
                assert state.count_state == "known"
                assert state.count_is_estimate is False
                assert state.count_stale is False
                assert state.last_event_at == events[-1]["ts"]
                assert state.updated_at == float(
                    getattr(state.meta, "last_active", 0.0))

                base_seq = int(events[-1]["seq"])
                journal = store.open_journal("main-1")
                try:
                    journal.append_many([
                        ConversationEvent.from_dict({
                            "event_id": "e-comp-1", "seq": base_seq + 1,
                            "kind": "sys_compaction",
                            "payload": {"index": 1, "summary": "s1"},
                            "ts": "2026-12-15T00:00:01Z"}),
                        ConversationEvent.from_dict({
                            "event_id": "e-comp-2", "seq": base_seq + 2,
                            "kind": "sys_compaction",
                            "payload": {"index": 2, "summary": "s2"},
                            "ts": "2026-12-15T00:00:02Z"}),
                    ])
                finally:
                    journal.close()
                state2 = service.state("main-1")
                assert state2.latest_seq == base_seq + 2
                assert state2.latest_compaction_seq == base_seq + 2
                assert state2.last_event_at == "2026-12-15T00:00:02Z"

                journal = store.open_journal("main-1")
                try:
                    journal.append(ConversationEvent.from_dict({
                        "event_id": "e-reset", "seq": base_seq + 3,
                        "kind": "sys_reset", "payload": {},
                        "ts": "2026-12-15T00:00:03Z"}))
                finally:
                    journal.close()
                state3 = service.state("main-1")
                page = service.show("main-1", limit=20)
                assert state3.latest_seq == base_seq + 3
                assert state3.view_epoch == page.page.view_epoch
                assert state3.view_epoch >= 1

                class _MetaWrap:
                    def __init__(self, inner, **changes):
                        self._inner = inner
                        self._changes = changes

                    def __getattr__(self, name):
                        return getattr(self._inner, name)

                    def load_detail(self, sid):
                        data = self._inner.load_detail(sid)
                        if data:
                            data = dict(data)
                            data["meta"] = replace(
                                data["meta"], **self._changes)
                        return data

                base = SessionService(
                    _MetaWrap(store), work_dir=str(root)).state("main-1")
                assert base.count_state == "known"
                est = SessionService(_MetaWrap(
                    store, message_count=10, count_is_estimate=True,
                    count_stale=False), work_dir=str(root)).state("main-1")
                assert est.count_state == "estimate"
                assert est.count_is_estimate is True
                unk = SessionService(_MetaWrap(
                    store, message_count=-1, count_is_estimate=True,
                    count_stale=False), work_dir=str(root)).state("main-1")
                assert unk.count_state == "unknown"
                stale = SessionService(_MetaWrap(
                    store, message_count=10, count_is_estimate=False,
                    count_stale=True), work_dir=str(root)).state("main-1")
                assert stale.count_state == "unknown"
                assert stale.count_stale is True
            finally:
                store.close()

    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        store = _store(root)
        try:
            store.save_index(
                "empty-1", checkpoint={"agent": "code"},
                message_count=0, count_is_estimate=False)
            service = SessionService(store, work_dir=str(root))
            state = service.state("empty-1")
            assert not state.error and state.latest_seq == 0
            assert state.latest_compaction_seq is None
            assert state.view_epoch == 0
            assert state.count_state == "known"
            assert state.last_event_at is None
            assert state.updated_at is not None
            page = service.show("empty-1")
            assert page.page.end_seq == 0 and not page.page.records
            assert page.page.has_more is False and page.page.view_epoch == 0
            detail = service.get("empty-1")
            assert not detail.error
            assert getattr(detail.meta, "message_count", -1) == 0
        finally:
            store.close()
    print("✅ state：latest_seq/compaction/view_epoch/count_state/空会话（File+SQLite）")


def test_get_does_not_read_history():
    """get 只走 load_detail：大历史会话不调用 open_journal/load_window。"""
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        store = _store(root)
        try:
            _seed(store, "big-1", n_pairs=120)
            calls = {"open": 0, "window": 0, "detail": 0}

            class _SpyStore:
                def __getattr__(self, name):
                    return getattr(store, name)

                def load_detail(self, sid):
                    calls["detail"] += 1
                    return store.load_detail(sid)

                def open_journal(self, *a, **k):
                    calls["open"] += 1
                    raise AssertionError("get 不得打开事件日志")

                def load_window(self, sid):
                    calls["window"] += 1
                    raise AssertionError("get 不得 load_window")

                def load_window_at(self, sid, target_seq):
                    calls["window"] += 1
                    raise AssertionError("get 不得 load_window_at")

            detail = SessionService(_SpyStore(), work_dir=str(root)).get("big-1")
            assert not detail.error
            assert calls == {"open": 0, "window": 0, "detail": 1}, calls
            assert getattr(detail.meta, "message_count", 0) == 240
            assert detail.checkpoint.get("agent") == "code"
        finally:
            store.close()
    print("✅ get：仅 load_detail，不读事件全量（调用 spy）")


def test_show_respects_display_command_visibility():
    """关闭会话 show 使用与 runtime 同源的 [display.commands] 过滤策略。"""
    from deeparche.core.context import ConversationEvent

    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        (root / ".deeparche").mkdir(parents=True, exist_ok=True)
        (root / ".deeparche" / "deeparche.toml").write_text(
            '[display.commands.overrides]\n"/diff" = "none"\n',
            encoding="utf-8")
        store = _store(root)
        try:
            journal = store.open_journal("cmd-1")
            try:
                journal.append_many([
                    ConversationEvent.from_dict({
                        "event_id": "c1", "seq": 1, "kind": "epoch",
                        "payload": {"system": "SYS"}, "ts": "t1"}),
                    ConversationEvent.from_dict({
                        "event_id": "c2", "seq": 2, "kind": "turn",
                        "payload": {"turn": {
                            "role": "user", "event_id": "c2",
                            "parts": [{"type": "text", "text": "u"}]}},
                        "ts": "t2"}),
                    ConversationEvent.from_dict({
                        "event_id": "c3", "seq": 3, "kind": "sys_command",
                        "payload": {"direction": "input",
                                    "command": "/diff",
                                    "text": "/diff", "call_id": "k1"},
                        "ts": "t3"}),
                    ConversationEvent.from_dict({
                        "event_id": "c4", "seq": 4, "kind": "sys_command",
                        "payload": {"direction": "output",
                                    "command": "/diff",
                                    "text": "diff", "call_id": "k1"},
                        "ts": "t4"}),
                ])
            finally:
                journal.close()
            store.save_index(
                "cmd-1", system_prompt="SYS", message_count=1,
                count_is_estimate=False)
            page = SessionService(store, work_dir=str(root)).show(
                "cmd-1", limit=20)
            assert not page.error
            from deeparche.product.orch.transcript_view import display_record
            rows = [display_record(rec) for rec in page.page.records]
            assert not any(r.get("kind") == "sys_command"
                           for r in rows), rows
            assert [r["event_id"] for r in rows] == ["c2"]
        finally:
            store.close()
    print("✅ show：复用 [display.commands] 可见性过滤单源")


def test_mixed_workspace_harness_diagnostics_and_legacy_errors():
    """Harness：session.list 携带 diagnostics；新 id 操作 OK；旧 id migration_required。"""
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        work, ws_b = root / "A", root / "B"
        work.mkdir()
        ws_b.mkdir()
        store = _store(work)
        orig = _isolated_user(_user_toml(root))
        try:
            _seed(store, "new-1", name="新1")
            _seed(store, "new-2")
            legacy = _iso_make_legacy(sessions_dir(work))
            before = _iso_snapshot(legacy)
            from deeparche.product.harness import HarnessService, SessionRef
            service = HarnessService(str(work))
            service.workspace.create(str(work))
            service.workspace.create(str(ws_b))

            page = service.session.list(str(work), view="all")
            assert {info.session_id for info in page.items} == {
                "new-1", "new-2"}
            assert page.page.legacy_ids == (LEGACY_ID,), page.page.legacy_ids
            assert any(skip.session_id == LEGACY_ID
                       and skip.reason == "legacy"
                       for skip in page.page.skipped), page.page.skipped
            assert page.page.errors == ()
            assert not page.page.has_more and page.page.next_cursor is None

            ws_page = service.workspace.sessions(str(work), view="all")
            assert {info.session_id for info in ws_page.items} == {
                "new-1", "new-2"}
            assert ws_page.page.legacy_ids == (LEGACY_ID,), \
                ws_page.page.legacy_ids
            assert any(skip.session_id == LEGACY_ID
                       and skip.reason == "legacy"
                       for skip in ws_page.page.skipped), ws_page.page.skipped
            assert ws_page.page.errors == ()
            ws1 = service.workspace.sessions(
                str(work), view="all", limit=1)
            assert len(ws1.items) == 1 and ws1.page.has_more
            ws2 = service.workspace.sessions(
                str(work), view="all", limit=1,
                cursor=ws1.page.next_cursor.value)
            assert len(ws2.items) == 1 and not ws2.page.has_more
            assert {ws1.items[0].session_id,
                    ws2.items[0].session_id} == {"new-1", "new-2"}
            for bad_call in (
                lambda: service.session.list(str(work), view="all", limit=0),
                lambda: service.session.list(
                    str(work), view="all", cursor="bad-cursor"),
                lambda: service.workspace.sessions(
                    str(work), view="all", limit=0),
                lambda: service.workspace.sessions(
                    str(work), view="all", cursor="bad-cursor"),
            ):
                try:
                    bad_call()
                    raise AssertionError("非法 limit/cursor 必须 fail-visible")
                except Exception as exc:  # noqa: BLE001
                    assert getattr(exc, "code", "") == "invalid_argument", exc

            new_ref = SessionRef(str(work), "new-1", 0)
            assert service.session.get(new_ref).info is not None
            shown = service.session.show(new_ref)
            assert shown.items and shown.items[0].records
            renamed = service.session.rename(new_ref, "Harness改名")
            assert renamed.name == "Harness改名", renamed
            copied = service.session.copy(new_ref, str(ws_b))
            assert copied.session_id == "new-1", copied
            deleted = service.session.delete(
                SessionRef(str(work), "new-2", 0))
            assert deleted.deleted is True, deleted

            old_ref = SessionRef(str(work), LEGACY_ID, 0)
            _iso_expect_harness_migration(lambda: service.session.get(old_ref))
            _iso_expect_harness_migration(
                lambda: service.session.show(old_ref))
            _iso_expect_harness_migration(
                lambda: service.session.state(old_ref))
            _iso_expect_harness_migration(
                lambda: service.session.rename(old_ref, "x"))
            _iso_expect_harness_migration(
                lambda: service.session.copy(old_ref, str(ws_b)))
            _iso_expect_harness_migration(
                lambda: service.session.delete(old_ref))
            _iso_expect_harness_migration(
                lambda: service.session.open(old_ref))
            _iso_expect_harness_migration(
                lambda: service.session.resume(old_ref))
            _iso_assert_legacy_untouched(legacy, before)
            print("✅ mixed Harness：session.list diagnostics；新 id 操作 OK；"
                  "旧 id migration_required")
        finally:
            _restore(orig)
            store.close()


def test_show_complete_projection_both_backends():
    """session.show（File/SQLite）共用完整投影；存储不变；无裁切标记。"""
    import hashlib
    from deeparche.orch.session import FileSessionStore
    from deeparche.tests._test_bootstrap import scoped_user_config
    from deeparche.tests.support.context_fixture import (
        write_large_payload_session)

    for label in ("sqlite", "file"):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            store = (_store(root) if label == "sqlite"
                     else FileSessionStore(sessions_dir(root)))
            try:
                info = write_large_payload_session(store, "big-1")
                raw = info["raw"]
                event_ids = info["event_ids"]
                sdir = sessions_dir(root) / "big-1"

                def _digest() -> dict[str, str]:
                    out = {}
                    for path in sorted(sdir.rglob("*")):
                        if path.is_file():
                            rel = str(path.relative_to(sdir)).replace(
                                "\\", "/")
                            out[rel] = hashlib.sha256(
                                path.read_bytes()).hexdigest()
                    return out

                ro = store.open_journal("big-1", read_only=True)
                try:
                    events_before = list(ro.iter_events())
                finally:
                    ro.close()
                before = _digest()
                with scoped_user_config(prefix=f"svc_bounded_{label}_"):
                    service = SessionService(store, work_dir=str(root))
                    page = service.show("big-1", limit=50)
                    again = service.show("big-1", limit=50)
                assert not page.error, page
                from deeparche.product.orch.transcript_view import (
                    display_record)
                rows = [display_record(rec) for rec in page.page.records]
                again_rows = [
                    display_record(rec) for rec in again.page.records]
                assert rows == again_rows
                assert len(rows) == 7, rows
                by_id = {r["event_id"]: r for r in rows}
                small = by_id[event_ids["small_user"]]
                assert "truncated" not in small
                assert small["payload"]["turn"]["parts"][0]["text"] == (
                    "small-user-text")
                for rec in rows:
                    assert "truncated" not in rec, (label, rec["event_id"])
                    assert "truncated_fields" not in rec, (
                        label, rec["event_id"])
                call_parts = by_id[event_ids["tool_call"]]["payload"]["turn"][
                    "parts"]
                call_args = call_parts[1]["tool_arguments"]
                assert call_parts[0]["text"] == raw["big_reason"]
                assert call_parts[2]["text"] == raw["big_text"]
                assert call_args["content"] == raw["big_arg"]
                assert call_args["diff"] == raw["big_arg"]
                assert call_args["nested"]["files"][0]["patch"] == (
                    raw["big_arg"])
                assert call_args["path"] == "src/small.py"
                assert call_args["command"] == "echo small"
                assert call_args["nested"]["files"][0]["before"] == (
                    "small-before")
                assert by_id[event_ids["tool_result"]]["payload"]["turn"][
                    "parts"][0]["tool_result"] == raw["big_result"]
                assert by_id[event_ids["command"]]["payload"]["text"] == (
                    raw["big_cmd"])
                assert by_id[event_ids["notice"]]["payload"]["text"] == (
                    raw["big_notice"])
                compact = by_id[event_ids["compaction"]]
                assert compact["payload"]["compaction"]["summary"] == (
                    raw["big_summary"])
                assert compact["payload"]["turn"]["parts"][0]["text"] == (
                    raw["big_summary"])
                media = by_id[event_ids["media"]]["payload"]["turn"][
                    "parts"][0]
                assert "media_base64" not in media
                assert media["media_ref"]["event_id"] == event_ids["media"]
                assert media["media_ref"]["retrieval"] == "event.detail"
                # 存储层字节哈希/事件内容/数量不变。
                assert _digest() == before, label
                ro = store.open_journal("big-1", read_only=True)
                try:
                    events_after = list(ro.iter_events())
                finally:
                    ro.close()
                assert events_after == events_before, label
                # CLI /sessions show 不再提示裁切（记录完整）。
                if label == "sqlite":
                    from deeparche.product.orch.actions.session import (
                        cmd_sessions)
                    from deeparche.tests.test_commands_side_effects import (
                        make_ctx)
                    with scoped_user_config(prefix="svc_cli_bounded_"):
                        ctx = make_ctx(str(root))
                        ctx.work_dir = str(root)
                        ctx.session_mgr = store
                        lines: list[str] = []
                        ctx.emit = lambda text, level="": lines.append(
                            str(text))
                        try:
                            result = cmd_sessions(
                                ctx, "show big-1 --limit 50")
                        finally:
                            _iso_close_context_journal(ctx)
                    assert result.ok, (result, lines)
                    out = "\n".join(lines)
                    assert "记录已裁剪" not in out, lines
                    assert "[assistant]" in out, lines
            finally:
                store.close()
    print("✅ session.show 完整投影（File/SQLite）；CLI 无裁切标记")


def test_clone_storage_service_proxy():
    """SessionService.clone_session_storage：公开代理 head/prefix，不暴露 store。"""
    from types import SimpleNamespace
    from deeparche.orch.session import SessionIndexUnsupported

    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        store = _store(root)
        try:
            _seed(store, "src", n_pairs=2)
            service = SessionService(store, work_dir=str(root))
            head = service.clone_session_storage("src", "dst-head")
            assert head.target_id == "dst-head" and head.through_seq is None
            assert head.events_copied >= 4
            loaded = _peek(store, "dst-head")
            assert loaded is not None
            assert "dst-head" in {
                s.session_id for s in service.list(view="all").sessions}
            pref = service.clone_session_storage(
                "src", "dst-pref", through_seq=2)
            assert pref.through_seq == 2 and pref.events_copied == 2
            assert pref.source_head == head.source_head
            fake = SessionService(
                SimpleNamespace(scan_sessions=lambda: store.scan_sessions()),
                work_dir=str(root))
            try:
                fake.clone_session_storage("src", "dst-fake")
            except SessionIndexUnsupported as exc:
                assert "clone_session_storage" in str(exc), exc
            else:
                raise AssertionError("存储缺 clone 必须 fail-visible")
        finally:
            store.close()
    print("✅ SessionService clone_session_storage 公开代理（head/prefix/fail-visible）")


if __name__ == "__main__":
    tests = [
        test_list_views_limit_and_flags,
        test_list_cursor_pagination_tie_break_and_validation,
        test_get_show_history_limit_and_errors,
        test_session_state_durable_fields_both_backends,
        test_get_does_not_read_history,
        test_show_respects_display_command_visibility,
        test_resolve_exact_only,
        test_rename_exact_prefix_and_write_failure,
        test_copy_sidecar_move_and_target_errors,
        test_copy_target_value_error,
        test_delete_artifacts_and_keeps_workspace,
        test_save_delegates_to_unified_entry,
        test_lifecycle_not_in_service_and_handler_delegates,
        test_mixed_workspace_service_ops_and_legacy_by_id,
        test_mixed_workspace_commands_list_and_by_id,
        test_mixed_workspace_save_then_ids_visible,
        test_mixed_workspace_resume_valid_and_legacy,
        test_mixed_workspace_harness_diagnostics_and_legacy_errors,
        test_show_complete_projection_both_backends,
        test_clone_storage_service_proxy,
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
    if failed:
        print(f"\nSessionService 测试: {len(tests) - failed}/{len(tests)} 通过，"
              f"{failed} 失败")
        sys.exit(1)
    print(f"\nSessionService 测试全部通过 ✅（{len(tests)}/{len(tests)}）")
