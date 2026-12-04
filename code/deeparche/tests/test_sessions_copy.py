#!/usr/bin/env python3
"""`/sessions copy` 跨工作区复制测试（2026-10-01 —— 命令面补全批次 · 第 5 步）。

覆盖（定稿 4 验收——机械可验）：
1. 复制：**源文件 sha256 一致** + 目标可 `load`（≡ resume）+ **原会话仍在**；
2. `--move`：显式移动 ⇒ 源文件移除（默认复制不动源）；
3. 目标**已存在同名** ⇒ 拒绝（不覆盖——fail-visible）；
4. 目标**未登记** ⇒ 拒绝（未信任目录不可写入）；
5. 会话缺失 ⇒ 拒绝并提示；
6. 非完整 id 即使唯一也列候选拒绝；`recent:N` 批量复制已移除；
7. 同前缀 id 不串文件（`abc` vs `abc.def`——完整 id 精确匹配）。

运行：python tests/test_sessions_copy.py
"""

import os
import sys
import tempfile
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.orch.session import FileSessionStore
from deeparche.tests.support.context_fixture import write_event_session
from deeparche.product.orch.actions.base import CommandContext
from deeparche.product.orch.actions.session import cmd_sessions
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: F401


def _isolated_user(toml_path: Path):
    import deeparche.product.orch.workspaces as ws_mod
    orig = ws_mod.user_toml_path
    ws_mod.user_toml_path = lambda: toml_path
    return orig


def _ctx(work_dir: Path, store: FileSessionStore, sid: str = ""):
    out: list[tuple[str, str]] = []
    ctx = CommandContext(work_dir=str(work_dir))
    ctx.emit = lambda text, level="info": out.append((level, text))
    ctx.session_mgr = store
    ctx.current_session_id = sid
    return ctx, out


def _text(out) -> str:
    return "\n".join(t for _, t in out)


def _make_session(store: FileSessionStore, sid: str, n_msgs: int = 3):
    msgs = [{"role": "user", "content": f"m{i}"} for i in range(n_msgs)]
    write_event_session(store, sid, "sys", msgs)


def test_copy_keeps_source_and_hash_equal():
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        ws_a, ws_b = root / "A", root / "B"
        (ws_a / ".deeparche").mkdir(parents=True)
        ws_b.mkdir()
        src = FileSessionStore(ws_a / ".deeparche" / "sessions")
        _make_session(src, "s1")
        orig = _isolated_user(root / "deeparche.toml")
        try:
            from deeparche.product.orch.workspaces import add_workspace
            add_workspace(str(ws_a))
            add_workspace(str(ws_b))
            ctx, out = _ctx(ws_a, src, "s1")
            cmd_sessions(ctx, 'copy --to "B"')
            text = _text(out)
            assert "已复制" in text and "sha256 校验一致" in text, text
            dst0 = FileSessionStore(ws_b / ".deeparche" / "sessions")
            src_rels = sorted(e.rel for e in src.session_entries("s1"))
            dst_rels = sorted(e.rel for e in dst0.session_entries("s1"))
            assert dst_rels == src_rels, (dst_rels, src_rels)
            # 哈希一致
            import hashlib
            for rel in src_rels:
                a = (src.sessions_dir / rel).read_bytes()
                b = (dst0.sessions_dir / rel).read_bytes()
                assert hashlib.sha256(a).digest() == hashlib.sha256(b).digest(), rel
            # 原会话仍在 + 目标可 load（≡ resume）
            assert src.load_window("s1") is not None, "原会话保留"
            dst = FileSessionStore(ws_b / ".deeparche" / "sessions")
            assert dst.load_window("s1") is not None, "目标可 resume"
            print("✅ sessions copy：sha256 一致 + 目标可 resume + 原会话保留")
        finally:
            ws_mod = __import__("deeparche.product.orch.workspaces", fromlist=["x"])
            ws_mod.user_toml_path = orig


def test_move_removes_source():
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        ws_a, ws_b = root / "A", root / "B"
        (ws_a / ".deeparche").mkdir(parents=True)
        ws_b.mkdir()
        src = FileSessionStore(ws_a / ".deeparche" / "sessions")
        _make_session(src, "s2")
        orig = _isolated_user(root / "deeparche.toml")
        try:
            from deeparche.product.orch.workspaces import add_workspace
            add_workspace(str(ws_a))
            add_workspace(str(ws_b))
            ctx, out = _ctx(ws_a, src, "s2")
            cmd_sessions(ctx, "copy --to B --move")
            text = _text(out)
            assert "已移动" in text, text
            assert src.session_files("s2") == [], "--move 后源文件移除"
            dst = FileSessionStore(ws_b / ".deeparche" / "sessions")
            assert dst.load_window("s2") is not None, "目标存在"
            print("✅ sessions copy --move：显式移动（源移除）")
        finally:
            ws_mod = __import__("deeparche.product.orch.workspaces", fromlist=["x"])
            ws_mod.user_toml_path = orig


def test_refuse_same_name_and_unregistered():
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        ws_a, ws_b = root / "A", root / "B"
        (ws_a / ".deeparche").mkdir(parents=True)
        ws_b.mkdir()
        src = FileSessionStore(ws_a / ".deeparche" / "sessions")
        _make_session(src, "s3")
        orig = _isolated_user(root / "deeparche.toml")
        try:
            from deeparche.product.orch.workspaces import add_workspace
            add_workspace(str(ws_a))
            add_workspace(str(ws_b))
            # 首次复制成功
            ctx, out = _ctx(ws_a, src, "s3")
            cmd_sessions(ctx, "copy --to B")
            # 同名再复制 ⇒ 拒绝
            ctx2, out2 = _ctx(ws_a, src, "s3")
            cmd_sessions(ctx2, "copy --to B")
            text2 = _text(out2)
            assert "拒绝复制" in text2 and "同名" in text2, text2
            assert src.load_window("s3") is not None, "拒绝不影响源"
            # 未登记目标 ⇒ 拒绝
            ctx3, out3 = _ctx(ws_a, src, "s3")
            cmd_sessions(ctx3, "copy --to 未登记目录名")
            text3 = _text(out3)
            assert "未登记" in text3, text3
            print("✅ sessions copy：同名拒绝（不覆盖）+ 未登记目标拒绝")
        finally:
            ws_mod = __import__("deeparche.product.orch.workspaces", fromlist=["x"])
            ws_mod.user_toml_path = orig


def test_missing_session_refused():
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        ws_a, ws_b = root / "A", root / "B"
        (ws_a / ".deeparche").mkdir(parents=True)
        ws_b.mkdir()
        src = FileSessionStore(ws_a / ".deeparche" / "sessions")
        orig = _isolated_user(root / "deeparche.toml")
        try:
            from deeparche.product.orch.workspaces import add_workspace
            add_workspace(str(ws_a))
            add_workspace(str(ws_b))
            ctx, out = _ctx(ws_a, src)
            cmd_sessions(ctx, "copy no-such-id --to B")
            assert "会话不存在" in _text(out), out
            print("✅ sessions copy：会话缺失 ⇒ 拒绝并提示")
        finally:
            ws_mod = __import__("deeparche.product.orch.workspaces", fromlist=["x"])
            ws_mod.user_toml_path = orig


def test_exact_id_and_prefix_candidates():
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        ws_a, ws_b = root / "A", root / "B"
        (ws_a / ".deeparche").mkdir(parents=True)
        ws_b.mkdir()
        src = FileSessionStore(ws_a / ".deeparche" / "sessions")
        _make_session(src, "abc")
        _make_session(src, "abc.def")          # 同前缀 id（隔离验证）
        _make_session(src, "zzz")
        orig = _isolated_user(root / "deeparche.toml")
        try:
            from deeparche.product.orch.workspaces import add_workspace
            add_workspace(str(ws_a))
            add_workspace(str(ws_b))
            ctx, out = _ctx(ws_a, src)
            cmd_sessions(ctx, "copy abc --to B")
            dst = FileSessionStore(ws_b / ".deeparche" / "sessions")
            copied = {p.name for p in dst.sessions_dir.iterdir()}
            assert "abc" in copied, copied
            assert "abc.def" not in copied, copied
            assert dst.load_window("abc") is not None
            assert dst.load_window("abc.def") is None, "同前缀 id 不串文件"

            # 非完整 id：唯一前缀也不自动选择，只列候选并失败。
            ctx2, out2 = _ctx(ws_a, src)
            result = cmd_sessions(ctx2, "copy zz --to B")
            text2 = _text(out2)
            assert result.ok is False, result
            assert "完整会话 id" in text2 and "zzz" in text2, text2
            assert "abc.def" not in copied, copied

            # 多匹配仍列候选失败。
            ctx3, out3 = _ctx(ws_a, src)
            result3 = cmd_sessions(ctx3, "copy ab --to B")
            text3 = _text(out3)
            assert result3.ok is False, result3
            assert "2 个候选" in text3 and "abc.def" in text3, text3

            # recent:N 批量复制已移除。
            ctx4, out4 = _ctx(ws_a, src)
            result4 = cmd_sessions(ctx4, "copy recent:1 --to B")
            assert result4.ok is False, result4
            assert "批量选择已移除" in _text(out4), _text(out4)
            print("✅ sessions copy：完整 id 精确复制 + 前缀候选拒绝 + recent 移除")
        finally:
            ws_mod = __import__("deeparche.product.orch.workspaces", fromlist=["x"])
            ws_mod.user_toml_path = orig


def test_copy_to_quoted_workspace_with_space():
    """OUT-424：`--to "含空格别名"` 是一个 token，handler 得完整值。"""
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        ws_a, ws_b = root / "A", root / "B space"
        (ws_a / ".deeparche").mkdir(parents=True)
        ws_b.mkdir()
        src = FileSessionStore(ws_a / ".deeparche" / "sessions")
        _make_session(src, "s-space")
        orig = _isolated_user(root / "deeparche.toml")
        try:
            from deeparche.product.orch.workspaces import (
                add_workspace, set_alias,
            )
            add_workspace(str(ws_a))
            add_workspace(str(ws_b))
            set_alias(str(ws_b), "B space")
            ctx, out = _ctx(ws_a, src, "s-space")
            cmd_sessions(ctx, 'copy --to "B space"')
            text = _text(out)
            assert "已复制" in text and "sha256 校验一致" in text, text
            dst = FileSessionStore(ws_b / ".deeparche" / "sessions")
            assert dst.load_window("s-space") is not None
        finally:
            ws_mod = __import__("deeparche.product.orch.workspaces", fromlist=["x"])
            ws_mod.user_toml_path = orig
    print("✅ sessions copy --to 含空格别名（quoted token）")


def test_copy_to_relative_target_uses_ctx_work_dir():
    """F2/C2：`/sessions copy --to B` 的相对目标按 ctx.work_dir 解析。"""
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        ws_a = root / "A"
        target = ws_a / "B"
        target.mkdir(parents=True)
        src = FileSessionStore(ws_a / ".deeparche" / "sessions")
        _make_session(src, "s-rel")
        orig = _isolated_user(root / "deeparche.toml")
        try:
            from deeparche.product.orch.workspaces import add_workspace
            add_workspace(str(ws_a))
            add_workspace(str(target))
            ctx, out = _ctx(ws_a, src, "s-rel")
            cmd_sessions(ctx, "copy --to B")
            assert "已复制" in _text(out), out
            dst = FileSessionStore(target / ".deeparche" / "sessions")
            assert dst.load_window("s-rel") is not None
        finally:
            ws_mod = __import__("deeparche.product.orch.workspaces", fromlist=["x"])
            ws_mod.user_toml_path = orig
    print("✅ sessions copy --to 相对路径按 ctx.work_dir")


if __name__ == "__main__":
    tests = [
        test_copy_keeps_source_and_hash_equal,
        test_move_removes_source,
        test_refuse_same_name_and_unregistered,
        test_missing_session_refused,
        test_exact_id_and_prefix_candidates,
        test_copy_to_relative_target_uses_ctx_work_dir,
        test_copy_to_quoted_workspace_with_space,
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
        print(f"\nsessions copy 测试: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\nsessions copy 测试全部通过 ✅（{len(tests)}/{len(tests)}）")
