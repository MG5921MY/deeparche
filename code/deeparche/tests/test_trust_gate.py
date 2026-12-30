#!/usr/bin/env python3
"""启动信任门禁测试（2026-10-01；2026-10-02 存储重设计改写）。

覆盖（定稿 3 —— "workspace = 该目录允许被 harness 操作"）：
1. 已登记（精确）⇒ 放行 `trusted` + 展示含工作区名；
2. 子目录**不继承** ⇒ 显式拒绝（仅精确根信任）；
3. 未登记 + 非交互 ⇒ **显式拒绝**（`refused`）+ 修复指引（不静默降级）；
4. 未登记 + `--allow-workdir` ⇒ 放行 `allow-flag`（显式授权口）；
5. 未登记 + 交互确认 ⇒ 登记后放行 `joined`（**用户级声明**出现该目录）；
6. 未登记 + 交互拒绝 ⇒ 拒绝（声明不出现该目录）；
7. 展示面：decision.display 含**将加载的三层配置/权限路径**（授权可见）；
8. **目录自声明**（本地级**绝对路径**条目——N1：键只认绝对）⇒ 命中即信任；
9. 层方向：`workspaces.py` 不 import 任何展示层。

运行：python tests/test_trust_gate.py
"""

import os
import sys
import tempfile
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._config_fixture import write_config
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


def _restore(orig):
    _isolated_user(orig)


def test_trusted_passthrough_and_display():
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        proj = root / "projA"
        proj.mkdir()
        orig = _isolated_user(_user_toml(root))
        try:
            from deeparche.product.orch.workspaces import (
                add_workspace,
                require_trusted,
            )
            entry = add_workspace(str(proj))
            d = require_trusted(str(proj), interactive=False)
            assert d.allowed and d.mode == "trusted", d
            assert d.entry and d.entry.path == entry.path, d.entry
            joined = "\n".join(d.display)
            assert "工作区" in joined, joined
            # D01（2026-10-09）：标题改名以消除与「未生效」的措辞冲突（语义不变）
            assert "信任与授权将考虑的位置" in joined, joined   # 授权可见（知情前提）
            print("✅ 门禁：已登记放行 + 展示（配置来源可见）")
        finally:
            _restore(orig)


def test_subdir_not_trusted():
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        proj = root / "projA"
        sub = proj / "src" / "pkg"
        sub.mkdir(parents=True)
        orig = _isolated_user(_user_toml(root))
        try:
            from deeparche.product.orch.workspaces import (
                add_workspace,
                require_trusted,
            )
            add_workspace(str(proj))
            d = require_trusted(str(sub), interactive=False)
            assert not d.allowed and d.mode == "refused", d
            assert "/workspace add" in d.fix_hint, d.fix_hint
            from deeparche.product.orch.workspaces import is_trusted_workspace
            assert not is_trusted_workspace(sub), "子目录不得继承父工作区信任"
            d2 = require_trusted(str(sub), interactive=False, allow_flag=True)
            assert d2.allowed and d2.mode == "allow-flag", d2
            assert not is_trusted_workspace(sub), "--allow-workdir 不得写配置"
            print("✅ 门禁：子目录不继承；--allow-workdir 一次性放行")
        finally:
            _restore(orig)


def test_noninteractive_refused_with_fix_hint():
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        proj = root / "stranger"
        proj.mkdir()
        orig = _isolated_user(_user_toml(root))
        try:
            from deeparche.product.orch.workspaces import require_trusted
            d = require_trusted(str(proj), interactive=False)
            assert not d.allowed and d.mode == "refused", d
            assert "--allow-workdir" in d.fix_hint, d.fix_hint
            assert "/workspace add" in d.fix_hint, d.fix_hint
            assert any("显式拒绝" in line for line in d.display), d.display
            print("✅ 门禁：非交互显式拒绝 + 可执行修复指引（不静默降级）")
        finally:
            _restore(orig)


def test_allow_flag_authorizes():
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        proj = root / "stranger"
        proj.mkdir()
        orig = _isolated_user(_user_toml(root))
        try:
            from deeparche.product.orch.workspaces import (
                is_trusted_workspace, require_trusted)
            d = require_trusted(str(proj), interactive=False, allow_flag=True)
            assert d.allowed and d.mode == "allow-flag", d
            assert any("allow-workdir" in line for line in d.display), d.display
            assert not is_trusted_workspace(proj), "--allow-workdir 不写配置"
            assert not _user_toml(root).exists(), "--allow-workdir 不得落盘"
            print("✅ 门禁：--allow-workdir 显式授权口生效（一次性）")
        finally:
            _restore(orig)


def test_interactive_confirm_joins_user_declaration():
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        proj = root / "stranger"
        proj.mkdir()
        toml_path = _user_toml(root)
        orig = _isolated_user(toml_path)
        try:
            import tomllib
            from deeparche.product.orch.workspaces import (
                is_trusted_workspace,
                require_trusted,
            )
            d = require_trusted(str(proj), interactive=True, confirm=lambda _p: True)
            assert d.allowed and d.mode == "joined", d
            assert is_trusted_workspace(proj), "确认加入 ⇒ 声明出现该目录（定稿 6 验收）"
            cfg = tomllib.loads(toml_path.read_text(encoding="utf-8"))
            assert cfg.get("workspace"), "写入**用户级** deeparche.toml [workspace]"
            print("✅ 门禁：交互确认 ⇒ 加入用户级声明并放行")
        finally:
            _restore(orig)


def test_interactive_refuse_not_registered():
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        proj = root / "stranger"
        proj.mkdir()
        orig = _isolated_user(_user_toml(root))
        try:
            from deeparche.product.orch.workspaces import (
                is_trusted_workspace,
                require_trusted,
            )
            d = require_trusted(str(proj), interactive=True, confirm=lambda _p: False)
            assert not d.allowed and d.mode == "refused", d
            assert not is_trusted_workspace(proj), "拒绝 ⇒ 不进入且不登记"
            print("✅ 门禁：交互拒绝 ⇒ 不进入（声明无该目录）")
        finally:
            _restore(orig)


def test_repo_self_declaration_trusted():
    """目录自声明（本地级**绝对路径**条目）⇒ 命中即信任（定稿 3·终·3）。

    N1 定案（2026-10-02）：信任路径**只认绝对**——自声明也写绝对键
    （相对键 fail-closed 跳过——见 test_permission 相对键用例）。
    """
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        proj = root / "projA"
        proj.mkdir()
        proj_fwd = str(proj).replace("\\", "/")
        write_config(proj, "deeparche.toml",
            f'[workspace."{proj_fwd}"]\nname = "自声明仓库"\n', encoding="utf-8")
        orig = _isolated_user(_user_toml(root))
        try:
            from deeparche.product.orch.workspaces import require_trusted
            d = require_trusted(str(proj), interactive=False)
            assert d.allowed and d.mode == "trusted", d
            joined = "\n".join(d.display)
            assert "自声明仓库" in joined, joined
            print("✅ 门禁：目录自声明（本地级）⇒ 命中即信任")
        finally:
            _restore(orig)


def test_display_two_densities_and_style_injection():
    """展示**两档密度** + 样式注入 + 工作区两行（2026-10-11 用户裁定）。

    - 精简档（启动默认）：每层一行（层名 + 类型状态标记）——长路径不进屏；
    - 明细档（`[display].verbose` / `/verbose` / 交互确认提示）：层头（层名 + 目录）+ 文件名单行；
    - 纯文本档（缺省 style）**无转义码**——display 与 `input()` 提示走这档；
    - 样式由展示层注入（前后缀原样进入输出）——编排层不认识 ANSI（分层守卫在案）。
    """
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        proj = root / "projA"
        proj.mkdir()
        orig = _isolated_user(_user_toml(root))
        try:
            from deeparche.product.orch.workspaces import (
                add_workspace,
                render_trust_display,
                require_trusted,
            )
            add_workspace(str(proj))
            d = require_trusted(str(proj), interactive=False)
            # 数据面：**本地级在前**（与来源优先级一致），三类各一组
            tiers = [cp.tier for cp in d.paths]
            assert tiers[:3] == ["本地级"] * 3 and tiers[3:] == ["用户级"] * 3, tiers
            assert [cp.label for cp in d.paths[:3]] == ["配置", "权限", ".env"], tiers
            # 明细档要的**文件名**恒有（与存在与否无关）——不靠 label 顶替
            assert [cp.name for cp in d.paths[:3]] == \
                ["deeparche.toml", "permissions.toml", ".env"], tiers
            # 层归属正确（**曾把两级权限映射写反**）：本地级三个位置都在
            # `<work_dir>/<本地级目录>` 下，用户级的不在那里
            from deeparche.product.orch.config import local_config_dir_name
            local_root = Path(str(proj)) / local_config_dir_name()
            for cp in d.paths[:3]:
                assert cp.root == local_root, cp
                assert cp.path is None or cp.path.parent == local_root, cp
            for cp in d.paths[3:]:
                assert cp.root != local_root, cp

            compact = render_trust_display(d, detail=False)
            detail = render_trust_display(d, detail=True)
            assert any("信任与授权将考虑的位置" in ln for ln in compact)
            # 精简档：不出目录长路径（层名 + 标记就是全部内容）
            assert not any(".deeparche" in ln for ln in compact), compact
            # 明细档：层头带目录 + 文件名单行 ⇒ 行数与信息量都更多
            assert any("deeparche.toml" in ln for ln in detail), detail
            assert len(detail) > len(compact), (len(detail), len(compact))
            # 纯文本档（display）：零转义码
            assert not any("\033" in ln for ln in d.display), d.display
            # 样式注入：前后缀进入输出（仅注入档）
            styled = render_trust_display(d, detail=False,
                                          style={"tier": ("<T>", "</T>")})
            assert any("<T>本地级</T>" in ln for ln in styled), styled
            # 工作区**两行**（名 / 路径）
            assert any(ln.strip().startswith("工作区") for ln in compact), compact
            assert any(ln.strip().startswith("路径") and "projA" in ln
                       for ln in compact), compact
            print("✅ 展示两档密度（精简/明细）+ 样式注入 + 工作区两行")
        finally:
            _restore(orig)


def test_layer_direction_no_face_import():
    src = (code_dir / "deeparche" / "product" / "orch" / "workspaces.py"
           ).read_text(encoding="utf-8")
    for face in ("cli", "webui", "desktop", "dsh"):
        needle = "import product." + face
        assert needle not in src, face
    print("✅ 门禁单源无层倒置（workspaces.py 不 import 任何展示层）")


if __name__ == "__main__":
    tests = [
        test_trusted_passthrough_and_display,
        test_subdir_not_trusted,
        test_noninteractive_refused_with_fix_hint,
        test_allow_flag_authorizes,
        test_interactive_confirm_joins_user_declaration,
        test_interactive_refuse_not_registered,
        test_repo_self_declaration_trusted,
        test_display_two_densities_and_style_injection,
        test_layer_direction_no_face_import,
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
        print(f"\n信任门禁测试: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\n信任门禁测试全部通过 ✅（{len(tests)}/{len(tests)}）")
