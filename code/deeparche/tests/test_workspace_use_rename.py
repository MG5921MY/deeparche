"""`/workspace use` 与 `rename`（别名）测试（2026-10-01；2026-10-02 存储重设计改写）。

覆盖（`deeparche.toml [workspace]` 键控声明——身份 = **路径 > 别名 > 名称**，
id 已废（D3 定稿）；与 `resolve_model_ref` 同构）：
1. `use <别名|名称|路径>` ⇒ 切 cwd（**与 /cd 共用同一 rebind 单源**）；
2. `use` 未登记 ⇒ 可见拒绝（不静默）；
3. `rename <目标> <别名>` ⇒ 设别名；`use <别名>` 解析（**大小写不敏感**）；
4. 别名**唯一性**：重名 ⇒ **拒绝并列出冲突项**；
5. 别名**允许空格**（引号）：`rename x "我的 项目"`；
6. 列表增强：别名 · 信任=是 · 是否当前；
7. 解析优先级：路径 > 别名 > 名称；名称歧义 ⇒ **可见拒绝**（列候选）。

运行：python tests/test_workspace_use_rename.py
"""

import os
import sys
import tempfile
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.product.orch.actions.base import CommandContext
from deeparche.product.orch.actions.workspace import cmd_workspace
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: F401


_USER_ENV_KEYS = ("HOME", "USERPROFILE", "APPDATA")


def _user_toml(root: Path) -> Path:
    return root / "user_home" / ".deeparche" / "deeparche.toml"


def _isolated_user(target):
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


def _ctx(work_dir: Path, with_rebind: bool = True):
    out: list[tuple[str, str]] = []
    calls: list[str] = []
    ctx = CommandContext(work_dir=str(work_dir))
    ctx.emit = lambda text, level="info": out.append((level, text))
    if with_rebind:
        def _reload(target: str) -> dict:
            calls.append(target)
            return {"ok": True, "work_dir": os.path.realpath(str(target)),
                    "session_id": "s-new", "rebuilt": ["work_dir"],
                    "not_rebuilt": [], "noop": False}
        ctx.reload_workspace = _reload
    return ctx, out, calls


def _text(out) -> str:
    return "\n".join(t for _, t in out)


def _restore(orig):
    _isolated_user(orig)


def test_use_switches_via_shared_rebind():
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        toml_path = _user_toml(root)
        ws_a, ws_b = root / "A", root / "B"
        ws_a.mkdir()
        ws_b.mkdir()
        orig = _isolated_user(toml_path)
        try:
            from deeparche.product.orch.workspaces import add_workspace
            add_workspace(str(ws_a))
            entry_b = add_workspace(str(ws_b))
            ctx, out, calls = _ctx(ws_a)
            cmd_workspace(ctx, f"use {entry_b.path}")
            text = _text(out)
            assert "已切换到工作区" in text, text
            assert calls and os.path.realpath(calls[0]) == os.path.realpath(str(ws_b)), \
                "与 /cd 共用同一 reload 单源（钩子收到归一目标）"
            print("✅ workspace use：切工作区（reload 单源）")
        finally:
            _restore(orig)


def test_use_unregistered_visible_refusal():
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        toml_path = _user_toml(root)
        ws_a = root / "A"
        ws_a.mkdir()
        orig = _isolated_user(toml_path)
        try:
            ctx, out, calls = _ctx(ws_a)
            cmd_workspace(ctx, "use 不存在的名称")
            text = _text(out)
            assert "未登记" in text and "/workspace add" in text, text
            assert calls == [], "未登记 ⇒ 不切换"
            print("✅ workspace use：未登记可见拒绝（不静默）")
        finally:
            _restore(orig)


def test_rename_alias_case_insensitive():
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        toml_path = _user_toml(root)
        ws_a = root / "A"
        ws_a.mkdir()
        orig = _isolated_user(toml_path)
        try:
            from deeparche.product.orch.workspaces import add_workspace
            entry = add_workspace(str(ws_a))
            ctx, out, _ = _ctx(ws_a)
            cmd_workspace(ctx, f"rename {entry.path} 我的项目")
            assert "已设别名" in _text(out), out
            cmd_workspace(ctx, f"rename {entry.path} MyProj")
            ctx2, out2, calls2 = _ctx(ws_a)
            cmd_workspace(ctx2, "use myproj")          # 全小写 ⇒ 命中
            assert "已切换" in _text(out2), out2
            assert calls2, "别名解析（casefold）后触发 rebind"
            print("✅ workspace rename：别名设置 + 大小写不敏感解析")
        finally:
            _restore(orig)


def test_rename_duplicate_rejected_with_conflicts():
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        toml_path = _user_toml(root)
        ws_a, ws_b = root / "A", root / "B"
        ws_a.mkdir()
        ws_b.mkdir()
        orig = _isolated_user(toml_path)
        try:
            from deeparche.product.orch.workspaces import add_workspace, set_alias
            a = add_workspace(str(ws_a))
            b = add_workspace(str(ws_b))
            set_alias(a.path, "Shared")
            ctx, out, _ = _ctx(ws_a)
            cmd_workspace(ctx, f"rename {b.path} shared")   # 大小写变体重名
            text = _text(out)
            assert "重名被拒" in text and a.path in text, (text, "须列出冲突项")
            assert "已被占用" in text, text
            print("✅ workspace rename：重名拒绝 + 冲突项可见")
        finally:
            _restore(orig)


def test_rename_alias_with_spaces():
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        toml_path = _user_toml(root)
        ws_a = root / "A"
        ws_a.mkdir()
        orig = _isolated_user(toml_path)
        try:
            from deeparche.product.orch.workspaces import add_workspace, entries_for
            entry = add_workspace(str(ws_a))
            ctx, out, _ = _ctx(ws_a)
            cmd_workspace(ctx, f'rename {entry.path} "我的 项目"')
            assert "已设别名" in _text(out), out
            # 命令侧写盘后回读（fresh 读取——无陈旧快照问题）
            got = [e for e in entries_for(str(ws_a)) if e.alias == "我的 项目"]
            assert got and got[0].path == os.path.realpath(str(ws_a)), got
            print("✅ workspace rename：别名允许空格（引号）")
        finally:
            _restore(orig)


def test_list_shows_alias_trust_current():
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        toml_path = _user_toml(root)
        ws_a = root / "A"
        ws_a.mkdir()
        orig = _isolated_user(toml_path)
        try:
            from deeparche.product.orch.workspaces import add_workspace, set_alias
            entry = add_workspace(str(ws_a))
            set_alias(entry.path, "别名X")
            ctx, out, _ = _ctx(ws_a)
            cmd_workspace(ctx, "")
            text = _text(out)
            assert "别名X" in text, text
            assert "信任=是" in text, text
            assert "← 当前" in text, text
            print("✅ workspace list：别名 · 信任 · 是否当前")
        finally:
            _restore(orig)


def test_resolve_priority_and_ambiguous_name():
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        toml_path = _user_toml(root)
        ws_a, ws_b = root / "A", root / "B"
        ws_a.mkdir()
        ws_b.mkdir()
        orig = _isolated_user(toml_path)
        try:
            from deeparche.tests._test_bootstrap import assert_raises
            from deeparche.product.orch.workspaces import (
                add_workspace,
                entries_for,
                resolve_workspace,
                set_alias,
            )
            a = add_workspace(str(ws_a), name="同名")
            b = add_workspace(str(ws_b), name="同名")   # 名称重复（可撞）
            entries = entries_for(str(ws_a))
            # 路径精确 > 别名 > 名称
            assert resolve_workspace(a.path, entries).path == a.path
            set_alias(b.path, "B别名")
            entries = entries_for(str(ws_a))
            assert resolve_workspace("B别名", entries).path == b.path  # 别名优先
            with assert_raises(ValueError):
                resolve_workspace("同名", entries)      # 名称歧义 ⇒ 可见拒绝
            assert resolve_workspace(str(ws_a), entries).path == a.path
            print("✅ resolve 优先级：路径 > 别名 > 名称（歧义拒绝）")
        finally:
            _restore(orig)


if __name__ == "__main__":
    tests = [
        test_use_switches_via_shared_rebind,
        test_use_unregistered_visible_refusal,
        test_rename_alias_case_insensitive,
        test_rename_duplicate_rejected_with_conflicts,
        test_rename_alias_with_spaces,
        test_list_shows_alias_trust_current,
        test_resolve_priority_and_ambiguous_name,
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
        print(f"\nworkspace use/rename 测试: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\nworkspace use/rename 测试全部通过 ✅（{len(tests)}/{len(tests)}）")
