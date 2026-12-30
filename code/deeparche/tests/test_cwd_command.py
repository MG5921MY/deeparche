#!/usr/bin/env python3
"""`/pwd` 与 `/cd` 命令测试（2026-10-01 建；2026-10-15 适配**工作区切换**新契约）。

契约变化（2026-10-15）：
- 钩子由 `rebind_work_dir`（窄化重绑）升级为 `reload_workspace`
  （**重装配 + 新会话**——语义见 `product/orch/reload.py`）；
- **归一化 / 信任门禁 / 幂等 / 结果契约收敛到序列单源** `orch/reload.py`——
  命令层（`actions/cwd.py::switch_and_report`）**不再自己判门禁**，只做"调钩子 + 展示"。

覆盖（严格信任语义 = 用户裁决："workspace = 该目录允许被 harness 操作"）：
1. `/pwd`：未登记 ⇒ 显示目录 + 未登记提示；已登记 ⇒ 显示工作区名/别名；
2. `/cd` 未登记 ⇒ **拒绝** + 给出 `/workspace add` 指路（work_dir 不得变化）
   ——门禁在**真实** `reload_workspace` 序列内（本用例走真实序列）；
3. `/cd` 已登记 ⇒ 切换 + 回执（新会话提示 + 重建/未重建**诚实边界**）；
4. `/cd` 本面无钩子 ⇒ **可见失败**，绝不假装已切换；
5. `/cd` 目标不存在 ⇒ 可见错误（真实序列的 `not_a_dir` 分支）；
6. 幂等：目标与当前同一 ⇒ `noop`（真实序列）；
7. 命令注册表含 `/pwd` `/cd`；`actions/cwd.py` 不得 import 任何展示层（无层倒置）。

运行：python tests/test_cwd_command.py
"""

import os
import sys
import tempfile
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.core.tools import ToolRegistry
from deeparche.product.api.commands import register_commands
from deeparche.product.orch.actions.base import CommandContext
from deeparche.product.orch.actions.cwd import cmd_cd, cmd_pwd
from deeparche.product.orch.reload import reload_workspace
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: F401


_USER_ENV_KEYS = ("HOME", "USERPROFILE", "APPDATA")


def _isolated_registry(target):
    """用户级配置指向隔离 HOME（不碰真实 `~/.deeparche/deeparche.toml`）。"""
    if isinstance(target, Path):
        home = target.parent / "user_home"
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


def _fake_rebuild(target: str) -> dict:
    """假重建（面自持实现的替身——返回生命周期报告字段）。"""
    return {
        "session_id": "s-new",
        "rebuilt": ["workspace", "session", "commands", "tool_view"],
        "not_rebuilt": [
            {"item": "channel_tools", "reason": "无激活渠道工具绑定"},
            {"item": "hot_reload", "reason": "装配未提供热重载管理器"},
        ],
        "preserved": [{"item": "on_approval", "state": "live"}],
        "queue": "cleared",
        "noop": False,
    }


def _ctx(work_dir: Path, *, hook: str = "none", current: str | None = None):
    """构造命令上下文。

    hook: `none`（无钩子）/ `fake`（假钩子）/ `real`（真实序列 + 假重建）。
    """
    out: list[tuple[str, str]] = []
    ctx = CommandContext(work_dir=str(work_dir))
    ctx.emit = lambda text, level="info": out.append((level, text))
    if hook == "fake":
        ctx.reload_workspace = lambda target: {
            "ok": True, "work_dir": os.path.realpath(str(target)),
            **_fake_rebuild(str(target))}
    elif hook == "real":
        ctx.reload_workspace = lambda target: reload_workspace(
            target=str(target), rebuild=_fake_rebuild,
            current=str(current if current is not None else work_dir))
    return ctx, out


def _text(out) -> str:
    return "\n".join(t for _, t in out)


def test_pwd_registered_and_untrusted():
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        proj = root / "projA"
        proj.mkdir()
        orig = _isolated_registry(root / "deeparche.toml")
        try:
            ctx, out = _ctx(proj)
            cmd_pwd(ctx, "")
            text = _text(out)
            # `/pwd` 按设计**原样显示生效 work_dir**（不归一化——归一化只用于比较键；
            # 本机 tempdir 为 8.3 短路径 `Windows 8.3 短路径`，故断言用原样值，不用 realpath）
            assert str(proj) in text, text
            assert "未登记为工作区" in text, text
            # 登记后 ⇒ 显示工作区名（默认 = 文件夹名）
            from deeparche.product.orch.actions.workspace import cmd_workspace
            out.clear()
            cmd_workspace(ctx, "add")
            cmd_pwd(ctx, "")
            text = _text(out)
            assert "工作区：projA" in text, text
        finally:
            _isolated_registry(orig)
    print("✅ /pwd：未登记提示 + 登记后显示工作区名")


def test_cd_rejects_untrusted():
    """未登记 ⇒ 真实序列的门禁拒绝（命令层不再自己判——判据单源）。"""
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        outside = root / "outside"
        outside.mkdir()
        orig = _isolated_registry(root / "deeparche.toml")
        try:
            ctx, out = _ctx(root, hook="real", current=str(root))
            cmd_cd(ctx, str(outside))
            text = _text(out)
            assert out[-1][0] == "err", out
            assert "拒绝切换" in text and "/workspace add" in text, text
            assert ctx.work_dir == str(root), "拒绝后 work_dir 不得变化"
        finally:
            _isolated_registry(orig)
    print("✅ /cd 未登记 ⇒ 序列门禁拒绝 + 指路 + work_dir 不变化")


def test_cd_allows_trusted_and_reports_boundary():
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        proj = root / "projA"
        sub = proj / "src" / "deep"
        sub.mkdir(parents=True)
        orig = _isolated_registry(root / "deeparche.toml")
        try:
            from deeparche.product.orch.actions.workspace import cmd_workspace
            seed, _ = _ctx(proj)
            cmd_workspace(seed, "add")             # 只登记父目录
            ctx, out = _ctx(root, hook="real", current=str(root))
            # 子目录不继承父信任 ⇒ 拒绝且不切
            cmd_cd(ctx, str(sub))
            text = _text(out)
            assert out[-1][0] == "err" and "拒绝切换" in text, text
            assert "/workspace add" in text, text
            assert ctx.work_dir == str(root), "子目录拒绝后不得改 work_dir"

            # 精确根 ⇒ 切换 + 新会话
            out.clear()
            cmd_cd(ctx, str(proj))
            text = _text(out)
            assert "已切换到工作区" in text, text
            assert "新会话" in text and "s-new" in text, text     # 重装配 + 新会话可见
            # 新会话 ID 与中文括号之间有一个空格（双击 id 不连带括号）
            assert "新会话：s-new （原会话已收口——" in text, text
            assert ctx.work_dir == os.path.realpath(str(proj)), ctx.work_dir
            assert "已重建" in text and "workspace" in text, text
            assert "未重建" in text and "channel_tools" in text, text
            assert "无激活渠道工具绑定" in text, text          # 未重建原因可见
            assert "保留" in text and "on_approval=live" in text, text
            assert "队列：已清空" in text, text
            # 幂等：目标与当前同一 ⇒ noop（真实序列）
            ctx2, out2 = _ctx(root, hook="real", current=os.path.realpath(str(proj)))
            cmd_cd(ctx2, str(proj))
            assert "已在目标工作区" in _text(out2), out2
        finally:
            _isolated_registry(orig)
    print("✅ /cd 精确根切换 + 子目录拒绝 + 新会话/重建/未重建/noop")


def test_cd_visible_failure_without_hook():
    """无钩子的面 ⇒ 可见失败，绝不假装切换。"""
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        proj = root / "projA"
        proj.mkdir()
        orig = _isolated_registry(root / "deeparche.toml")
        try:
            ctx, out = _ctx(root)                   # 无钩子
            cmd_cd(ctx, str(proj))
            text = _text(out)
            assert out[-1][0] == "err" and "暂不支持运行时切换目录" in text, out
            assert ctx.work_dir == str(root), "未接线时不得改 work_dir（避免显示与实际不一致）"
            # 缺参 ⇒ 用法（可见——不经钩子）
            out.clear()
            cmd_cd(ctx, "")
            assert "用法：/cd" in _text(out), out
        finally:
            _isolated_registry(orig)
    print("✅ /cd 无钩子 ⇒ 可见失败 + 缺参用法")


def test_cd_missing_dir_visible_error():
    """不存在目录 ⇒ 真实序列的 `not_a_dir` 分支可见错误。"""
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        orig = _isolated_registry(root / "deeparche.toml")
        try:
            ctx, out = _ctx(root, hook="real", current=str(root))
            cmd_cd(ctx, str(root / "nope"))
            text = _text(out)
            assert out[-1][0] == "err" and "目录不存在" in text, out
            assert ctx.work_dir == str(root), ctx.work_dir
        finally:
            _isolated_registry(orig)
    print("✅ /cd 不存在目录 ⇒ 可见错误（序列 not_a_dir）")


def test_cd_path_rest_and_quoting():
    """OUT-424：`/cd` 单路径 rest（未加引号空格）与 quoted 路径都到同一值。"""
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        target = root / "A B"
        target.mkdir()
        ctx, out = _ctx(root, hook="fake")
        cmd_cd(ctx, f'"{target}"')
        assert "已切换到工作区" in _text(out), out
        assert ctx.work_dir == os.path.realpath(str(target)), ctx.work_dir
        out.clear()
        cmd_cd(ctx, str(target))          # 未加引号：path_rest 仍为完整路径
        assert "已切换到工作区" in _text(out), out
        out.clear()
        cmd_cd(ctx, f'"{target}')        # 未闭引号：可见错误
        assert "引号未闭合" in _text(out), out
    print("✅ /cd path_rest（引号/未引号空格）+ 未闭合引号可见报错")


def test_workspace_use_shares_switch_implementation():
    """`/workspace use` 与 `/cd` **同一实现**（`switch_and_report`）。"""
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        proj = root / "projA"
        proj.mkdir()
        orig = _isolated_registry(root / "deeparche.toml")
        try:
            from deeparche.product.orch.actions.workspace import cmd_workspace
            seed, _ = _ctx(proj)
            cmd_workspace(seed, "add")
            ctx, out = _ctx(root, hook="real", current=str(root))
            cmd_workspace(ctx, f"use projA")
            text = _text(out)
            assert "已切换到工作区" in text, text
            assert ctx.work_dir == os.path.realpath(str(proj)), ctx.work_dir
        finally:
            _isolated_registry(orig)
    print("✅ /workspace use 与 /cd 共用 switch_and_report")


def test_commands_registered_and_no_face_import():
    reg = ToolRegistry()
    register_commands(reg)
    names = set(reg.command_names())
    assert "/pwd" in names and "/cd" in names, sorted(names)
    for name in ("/pwd", "/cd"):
        spec = reg.find_command(name)
        assert spec is not None and getattr(spec, "help", ""), name
    src = (Path(code_dir) / "deeparche" / "product" / "orch" / "actions"
           / "cwd.py").read_text(encoding="utf-8")
    for face in ("cli", "webui", "desktop", "dsh"):
        assert f"product.{face}" not in src, f"命令层不得 import 展示层 {face}（层倒置）"
    print("✅ `/pwd` `/cd` 在命令注册表 + 命令层不 import 任何展示层")


if __name__ == "__main__":
    setup_stdout()
    tests = [
        test_pwd_registered_and_untrusted,
        test_cd_rejects_untrusted,
        test_cd_allows_trusted_and_reports_boundary,
        test_cd_visible_failure_without_hook,
        test_cd_missing_dir_visible_error,
        test_cd_path_rest_and_quoting,
        test_workspace_use_shares_switch_implementation,
        test_commands_registered_and_no_face_import,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001 —— 运行器须跑完全部用例
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    if failed:
        print(f"\n/pwd /cd 命令测试: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\n/pwd /cd 命令测试全部通过 ✅（{len(tests)} 项）")
