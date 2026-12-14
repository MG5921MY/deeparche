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


def _isolated_user(toml_path: Path):
    """用户级声明指向隔离 toml（不碰真实 `~/.deeparche/deeparche.toml`）。"""
    import deeparche.product.orch.workspaces as ws_mod
    orig = ws_mod.user_toml_path
    ws_mod.user_toml_path = lambda: toml_path
    return orig


def _restore(orig) -> None:
    import deeparche.product.orch.workspaces as ws_mod
    ws_mod.user_toml_path = orig


def _store(work: Path):
    return make_session_store(sessions_dir(work))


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


def test_get_show_history_limit_and_errors():
    """get/show：checkpoint/历史 turn；limit 截断；缺失/前缀可见。"""
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        store = _store(root)
        _seed(store, "main-1", n_pairs=3, name="命名")

        service = SessionService(store, work_dir=str(root))
        view = service.get("main-1")
        assert not view.error and view.session_id == "main-1"
        assert view.checkpoint.get("agent") == "code"
        assert len(view.messages) == 6, view.messages
        assert view.page == view.messages, "limit=0 = 全部"
        assert getattr(view.meta, "name", "") == "命名"

        limited = service.show("main-1", limit=2)
        assert len(limited.messages) == 6 and len(limited.page) == 2
        assert limited.page == limited.messages[-2:]

        missing = service.show("nope")
        assert missing.error == "not_found" and missing.session_id == "nope"

        prefix = service.show("ma")
        assert prefix.error == "incomplete_id"
        assert [m.session_id for m in prefix.resolution.matches] == ["main-1"]
        print("✅ service get/show：历史/limit/缺失/前缀候选")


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
        state = sessions_dir(ws_a) / "s1.state"
        state.mkdir(parents=True)
        (state / "tool.json").write_text("{}", encoding="utf-8")

        orig = _isolated_user(root / "deeparche.toml")
        try:
            from deeparche.product.orch.workspaces import add_workspace
            add_workspace(str(ws_a))
            add_workspace(str(ws_b))
            service = SessionService(store, work_dir=str(ws_a))

            copied = service.copy("s1", "B")
            assert copied.status == "ok", copied
            assert copied.copied > 0 and not copied.moved
            assert store.load_window("s1") is not None, "复制不动源"
            target = _store(ws_b)
            assert target.load_window("s1") is not None
            assert (sessions_dir(ws_b) / "s1.state" / "tool.json").is_file(), \
                "旁路产物随复制携带"

            again = service.copy("s1", "B")
            assert again.status == "exists", again
            assert store.load_window("s1") is not None, "拒绝不丢源"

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
            assert store.load_window("s2") is None, "--move 后源移除"
            assert _store(ws_b).load_window("s2") is not None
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
        orig = _isolated_user(root / "deeparche.toml")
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
        state = sessions_dir(root) / "s1.state"
        state.mkdir(parents=True)
        (state / "tool.json").write_text("{}", encoding="utf-8")

        service = SessionService(store, work_dir=str(root))
        assert service.delete("s1") is True
        assert not (sessions_dir(root) / "s1").exists(), "会话目录应删除"
        assert not state.exists(), "旁路产物应删除（session_entries 单源）"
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


if __name__ == "__main__":
    tests = [
        test_list_views_limit_and_flags,
        test_get_show_history_limit_and_errors,
        test_resolve_exact_only,
        test_rename_exact_prefix_and_write_failure,
        test_copy_sidecar_move_and_target_errors,
        test_copy_target_value_error,
        test_delete_artifacts_and_keeps_workspace,
        test_save_delegates_to_unified_entry,
        test_lifecycle_not_in_service_and_handler_delegates,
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
