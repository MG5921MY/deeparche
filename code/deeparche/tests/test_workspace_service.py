"""WorkspaceService 领域服务测试（T1 / PLAN-000406 §15.3）。

覆盖：
1. list/get/resolve：路径精确 > 别名（casefold）> 名称（casefold）；歧义可见拒绝；
2. create：去重（realpath + Windows normcase）；目录缺失可见失败；
3. update/delete：别名设置/清除/冲突；remove 摘除当前 work_dir 真源声明；
4. tree/sessions：置顶优先；按工作区读会话元数据；目录不可读不阻断其它区；
5. trust_status：精确登记 = 信任；子目录不继承；active = 精确当前 work_dir；
6. 命令适配：handler 只调服务，保留 `use` 走 reload_workspace 单源。

运行：python tests/test_workspace_service.py
"""

import os
import sys
import tempfile
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._config_fixture import write_config
from deeparche.tests.support.context_fixture import write_event_session
from deeparche.product.orch.paths import sessions_dir
from deeparche.product.orch.session_store import make_session_store
from deeparche.product.orch.workspace_service import (
    WorkspaceAliasConflict,
    WorkspacePathMissing,
    WorkspaceService,
)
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


def _fwd(path: Path) -> str:
    return str(path).replace("\\", "/")


def _write_user_manifest(toml_path: Path, rows: list[tuple[Path, bool]]) -> None:
    toml_path.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    for path, pinned in rows:
        lines.append(f'[workspace."{_fwd(path)}"]')
        lines.append(f'name = "{path.name}"')
        if pinned:
            lines.append("pinned = true")
        lines.append("")
    toml_path.write_text("\n".join(lines), encoding="utf-8")


def test_list_get_resolve_priority_and_ambiguous():
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        ws_a, ws_b = root / "A", root / "B"
        ws_a.mkdir()
        ws_b.mkdir()
        orig = _isolated_user(_user_toml(root))
        try:
            from deeparche.product.orch.workspaces import add_workspace, set_alias
            a = add_workspace(str(ws_a), name="同名")
            b = add_workspace(str(ws_b), name="同名")
            set_alias(b.path, "B别名")
            service = WorkspaceService(str(root))

            paths = {e.path for e in service.list().entries}
            assert a.path in paths and b.path in paths, paths

            assert service.get(str(ws_a)).path == a.path
            assert service.get("A").path == a.path          # 相对 work_dir 锚定
            assert service.get("B别名") is None             # get 只认精确路径

            assert service.resolve(str(ws_a)).path == a.path
            assert service.resolve("b别名").path == b.path  # 别名 casefold
            try:
                service.resolve("同名")
                raise AssertionError("名称歧义必须可见拒绝")
            except ValueError as exc:
                assert "歧义" in str(exc), exc

            set_alias(b.path, "A")                          # 别名与路径 basename 撞名
            assert service.resolve(str(ws_a)).path == a.path, "路径精确优先于别名"
            print("✅ service list/get/resolve：路径 > 别名 > 名称（歧义拒绝）")
        finally:
            _restore(orig)


def test_create_dedup_realpath_and_missing_dir():
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        ws = root / "ProjA"
        ws.mkdir()
        orig = _isolated_user(_user_toml(root))
        try:
            service = WorkspaceService(str(root))
            first = service.create(str(ws))
            assert first.created and first.entry.path == os.path.realpath(str(ws))
            dup = service.create(f"{ws}{os.sep}")           # 尾随分隔符 = 同路径
            assert not dup.created and dup.entry.path == first.entry.path
            dup_rel = service.create("ProjA")               # 相对 work_dir
            assert not dup_rel.created
            assert len(service.list().entries) == 1, service.list().entries
            if os.name == "nt":
                # Windows 大小写归一：同名不同 case 仍去重（normcase 比较键）
                dup_case = service.create(str(ws).replace("ProjA", "proja"))
                assert not dup_case.created, dup_case
            try:
                service.create(str(root / "nope"))
                raise AssertionError("目录不存在必须可见失败")
            except WorkspacePathMissing as exc:
                assert "目录不存在" in str(exc), exc
            print("✅ service create：realpath + Windows normcase 去重；缺失目录拒绝")
        finally:
            _restore(orig)


def test_update_alias_set_clear_conflict_and_local_layer():
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        ws_a, ws_b, ws_local = root / "A", root / "B", root / "Local"
        for p in (ws_a, ws_b, ws_local):
            p.mkdir()
        orig = _isolated_user(_user_toml(root))
        try:
            service = WorkspaceService(str(root))
            service.create(str(ws_a))
            service.create(str(ws_b))

            entry = service.update(str(ws_a), "My Alias")
            assert entry is not None and entry.alias == "My Alias"
            assert service.resolve("my alias").path == entry.path

            cleared = service.update(str(ws_a), "")         # 空别名 = 清除
            assert cleared is not None and cleared.alias == ""
            assert service.resolve("My Alias") is None

            service.update(str(ws_b), "Shared")
            try:
                service.update(str(ws_a), "shared")         # casefold 冲突
                raise AssertionError("别名冲突必须可见拒绝")
            except WorkspaceAliasConflict as exc:
                assert exc.alias == "shared"
                assert any("B" in p for p in exc.conflicts), exc.conflicts

            # 本地层条目：别名写回本地层（不静默写用户层——既有语义）
            write_config(ws_local, "deeparche.toml",
                         f'[workspace."{_fwd(ws_local)}"]\nname = "LocalDecl"\n',
                         encoding="utf-8")
            local_service = WorkspaceService(str(ws_local))
            local_entry = local_service.update(str(ws_local), "LocalAlias")
            assert local_entry is not None and local_entry.source == "local"
            print("✅ service update：设置/清除/冲突；本地层别名写回本地层")
        finally:
            _restore(orig)


def test_delete_removes_from_current_same_source_and_keeps_sessions():
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        ws = root / "proj"
        (ws / ".deeparche" / "sessions").mkdir(parents=True)
        sess = ws / ".deeparche" / "sessions" / "abc.json"
        sess.write_text("{}", encoding="utf-8")
        orig = _isolated_user(_user_toml(root))
        try:
            service = WorkspaceService(str(root))
            service.create(str(ws))
            result = service.delete(str(ws))
            assert result["removed"] is True
            assert result["path"] == os.path.realpath(str(ws))
            assert "still_declared" not in result, result
            assert sess.is_file(), "移除工作区不得删会话文件（隐私边界）"
            assert service.list().entries == ()
            assert service.delete(str(ws)) is None, "未登记引用返回 None"

            local = root / "local"
            local.mkdir()
            local_toml = write_config(
                local, "deeparche.toml",
                f'[workspace."{_fwd(local)}"]\nname = "自声明"\n',
                encoding="utf-8")
            user_before = _user_toml(root).read_bytes()
            local_service = WorkspaceService(str(local))
            assert [e for e in local_service.list().entries
                    if e.source == "local"]
            removed = local_service.delete(str(local))
            assert removed["removed"] is True, removed
            assert local_service.list().entries == (), "本地真源条目已移除"
            import tomllib
            cfg = tomllib.loads(Path(local_toml).read_text(encoding="utf-8"))
            assert not (cfg.get("workspace") or {}), cfg
            assert _user_toml(root).read_bytes() == user_before, \
                "本地删除不得触碰用户级"
            print("✅ service delete：当前真源同址移除 + 会话文件保留（无跨层保留）")
        finally:
            _restore(orig)


def test_list_sessions_pinned_and_unreadable():
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        ws_a, ws_b, ws_bad = root / "A", root / "B", root / "Bad"
        for p in (ws_a, ws_b, ws_bad):
            p.mkdir()
        toml_path = _user_toml(root)
        _write_user_manifest(toml_path, [(ws_a, False), (ws_b, True),
                                         (ws_bad, False)])
        orig = _isolated_user(toml_path)
        try:
            for ws, sid in ((ws_a, "sess-a"), (ws_b, "sess-b")):
                store = make_session_store(sessions_dir(ws))
                write_event_session(store, sid, "sys",
                                    [{"role": "user", "content": "hi"}])
            sessions_dir(ws_bad).parent.mkdir(parents=True, exist_ok=True)
            sessions_dir(ws_bad).write_text("not a dir", encoding="utf-8")

            assert not hasattr(WorkspaceService, "tree"), "无界 tree 方法已删除"
            service = WorkspaceService(str(root))
            before = toml_path.read_bytes()
            page = service.list()
            assert [e.path for e in page.entries] == [
                os.path.realpath(str(ws_b)), os.path.realpath(str(ws_a)),
                os.path.realpath(str(ws_bad))], "置顶优先，其余按路径"
            assert not page.has_more and page.next_cursor is None

            first = service.list(limit=2)
            assert len(first.entries) == 2 and first.has_more
            assert first.next_cursor
            second = service.list(limit=2, cursor=first.next_cursor)
            assert not second.has_more and not second.next_cursor
            assert [e.path for e in (*first.entries, *second.entries)] == [
                e.path for e in page.entries], "分页无重复漏项"
            for bad in (0, -1, 501, True, "2"):
                try:
                    service.list(limit=bad)
                    raise AssertionError(f"非法 limit 必须拒绝: {bad!r}")
                except ValueError:
                    pass
            try:
                service.list(cursor="not-a-cursor")
                raise AssertionError("非法 cursor 必须拒绝")
            except ValueError as exc:
                assert "cursor" in str(exc), exc

            s_a = service.sessions(str(ws_a), view="all")
            assert [s.session_id for s in s_a.sessions] == ["sess-a"]
            assert not s_a.has_more and s_a.next_cursor is None
            try:
                service.sessions(str(ws_bad), view="all")
                raise AssertionError("不可读会话目录必须可见失败")
            except Exception:
                pass
            assert toml_path.read_bytes() == before, "list/sessions 不得写声明"
            print("✅ service list/sessions：置顶优先 + 真实分页 + 不可读降级")
        finally:
            _restore(orig)


def test_trust_status_exact_and_active():
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        ws_a = root / "A"
        child = ws_a / "child"
        child.mkdir(parents=True)
        orig = _isolated_user(_user_toml(root))
        try:
            WorkspaceService(str(root)).create(str(ws_a))
            service = WorkspaceService(str(ws_a))
            status = service.trust_status()
            assert status.trusted and status.exact and status.active
            assert status.entry is not None

            child_status = service.trust_status(str(child))
            assert not child_status.trusted and not child_status.exact
            assert not child_status.active, "子目录不继承父工作区信任"

            from_child = WorkspaceService(str(child))
            parent_status = from_child.trust_status(str(ws_a))
            assert parent_status.trusted and not parent_status.active
            assert not from_child.trust_status(str(child)).trusted
            print("✅ service trust_status：精确登记信任；子目录不继承；active 派生")
        finally:
            _restore(orig)


def test_use_not_in_service_and_handler_delegates():
    assert not hasattr(WorkspaceService, "use"), "use 属于 Host 生命周期，不进服务"
    src = (Path(code_dir) / "deeparche" / "product" / "orch" / "actions"
           / "workspace.py").read_text(encoding="utf-8")
    assert "WorkspaceService" in src
    for needle in ("service.create(", "service.resolve(", "service.delete(",
                   "service.update(", "service.list(", "service.sessions("):
        assert needle in src, needle
    assert "service.tree(" not in src, "handler 不得调用无界 tree"
    for forbidden in ("add_workspace(", "remove_workspace(", "set_alias(",
                      "entries_for("):
        assert forbidden not in src, f"handler 不得直接完成业务：{forbidden}"
    assert "switch_and_report" in src, "use 仍走 reload_workspace 单源"
    print("✅ 命令 handler 只调 service；use 不在服务内（reload 单源）")


if __name__ == "__main__":
    tests = [
        test_list_get_resolve_priority_and_ambiguous,
        test_create_dedup_realpath_and_missing_dir,
        test_update_alias_set_clear_conflict_and_local_layer,
        test_delete_removes_from_current_same_source_and_keeps_sessions,
        test_list_sessions_pinned_and_unreadable,
        test_trust_status_exact_and_active,
        test_use_not_in_service_and_handler_delegates,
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
        print(f"\nWorkspaceService 测试: {len(tests) - failed}/{len(tests)} 通过，"
              f"{failed} 失败")
        sys.exit(1)
    print(f"\nWorkspaceService 测试全部通过 ✅（{len(tests)}/{len(tests)}）")
