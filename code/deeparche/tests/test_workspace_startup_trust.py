#!/usr/bin/env python3
"""Canonical 启动信任决策测试（PLAN-000477 W1 / OUT-000811 / DEC-000148）。

覆盖：
1. `WorkspaceService.startup_trust` 委托 canonical `require_trusted`（路径锚定）；
2. `y` ⇒ `joined` + 用户级 `[workspace."<absolute>"]` 落盘；再次调用 `trusted`
   且不再询问（幂等）；
3. `n` / 非交互 ⇒ `refused`，不写配置；
4. `allow_flag` ⇒ `allow-flag`，一次性放行、不写配置；
5. 写声明失败 ⇒ fail-visible（不返回 `joined`）；
6. `WorkspaceStartupTrust` 字段完整，Harness 映射无信息丢失；
7. `CliControl.startup_trust` 只转发 Harness，CLI 不 import orch 私有面。

运行：python code/deeparche/tests/test_workspace_startup_trust.py
"""

import ast
import os
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace
code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import (  # noqa: E402
    scoped_user_config, scratch_path, setup_stdout,  # noqa: F401
)

from deeparche.product.harness import (  # noqa: E402
    ConfigPathInfo,
    HarnessError,
    HarnessService,
    WorkspaceInfo,
    WorkspaceStartupTrust,
)
from deeparche.product.orch.workspace_service import WorkspaceService  # noqa: E402


def _user_toml() -> Path:
    """当前隔离 HOME 下的用户级 deeparche.toml（不触真实用户配置）。"""
    return Path.home() / ".deeparche" / "deeparche.toml"


def _workspaces_mod():
    import deeparche.product.orch.workspaces as ws_mod
    return ws_mod


def test_startup_trust_delegates_canonical_require_trusted():
    """服务入口必须委托 `require_trusted`（不复制第二套决策/写逻辑）。"""
    with scoped_user_config(prefix="startup_trust_home_"):
        proj = scratch_path("startup_trust_proj_")
        ws_mod = _workspaces_mod()
        sentinel = object()
        calls: list[tuple] = []

        def fake_require_trusted(path, *, interactive, allow_flag=False,
                                 confirm=None):
            calls.append((path, interactive, allow_flag, confirm))
            return sentinel

        orig = ws_mod.require_trusted
        ws_mod.require_trusted = fake_require_trusted
        try:
            confirm = lambda _prompt: True  # noqa: E731
            got = WorkspaceService(proj).startup_trust(
                proj, interactive=True, allow_flag=True, confirm=confirm)
        finally:
            ws_mod.require_trusted = orig

        assert got is sentinel, "startup_trust 必须返回 canonical 决策结果"
        assert len(calls) == 1, calls
        path, interactive, allow_flag, got_confirm = calls[0]
        assert path == os.path.realpath(proj), (path, proj)
        assert interactive is True and allow_flag is True
        assert got_confirm is confirm
        assert not _user_toml().exists(), "委托测试不得写用户配置"
    print("✅ WorkspaceService.startup_trust 委托 canonical require_trusted")


def test_interactive_confirm_joins_and_is_idempotent():
    """y ⇒ joined 并写目标真源（此处无 local ⇒ user）；再次 trusted 不再询问。"""
    with scoped_user_config(prefix="startup_trust_home_"):
        proj = scratch_path("startup_trust_proj_")
        asked: list[str] = []

        def confirm(prompt: str) -> bool:
            asked.append(prompt)
            return True

        service = WorkspaceService(proj)
        decision = service.startup_trust(
            proj, interactive=True, confirm=confirm)
        assert decision.allowed and decision.mode == "joined", decision
        assert decision.entry is not None
        assert decision.entry.path == os.path.realpath(proj)
        assert len(asked) == 1 and "加入工作区" in asked[0], asked

        user_toml = _user_toml()
        assert user_toml.is_file(), "y 必须落盘用户级 deeparche.toml"
        cfg = tomllib.loads(user_toml.read_text(encoding="utf-8"))
        key = os.path.realpath(proj).replace("\\", "/")
        assert key in (cfg.get("workspace") or {}), cfg

        from deeparche.product.orch.workspaces import is_trusted_workspace
        assert is_trusted_workspace(proj), "落盘后必须精确命中信任"

        before = user_toml.read_bytes()
        asked.clear()
        again = service.startup_trust(
            proj, interactive=True,
            confirm=lambda prompt: asked.append(prompt) or True)
        assert again.allowed and again.mode == "trusted", again
        assert asked == [], "已登记后不得再次询问"
        assert user_toml.read_bytes() == before, "trusted 路径不得改写配置"
    print("✅ y ⇒ joined + 用户级声明落盘；重复调用 trusted 幂等")


def test_interactive_refuse_and_noninteractive_do_not_write():
    """n / 非交互 ⇒ refused，不写配置。"""
    with scoped_user_config(prefix="startup_trust_home_"):
        proj = scratch_path("startup_trust_proj_")
        service = WorkspaceService(proj)

        refused = service.startup_trust(
            proj, interactive=True, confirm=lambda _prompt: False)
        assert not refused.allowed and refused.mode == "refused", refused
        assert "/workspace add" in refused.fix_hint, refused.fix_hint
        assert "--allow-workdir" in refused.fix_hint, refused.fix_hint
        assert not _user_toml().exists(), "n 不得写配置"

        noninteractive = service.startup_trust(proj, interactive=False)
        assert not noninteractive.allowed, noninteractive
        assert noninteractive.mode == "refused", noninteractive
        assert not _user_toml().exists(), "非交互拒绝不得写配置"
    print("✅ n / 非交互 ⇒ refused 且不写配置")


def test_allow_flag_is_one_shot_and_does_not_write():
    """--allow-workdir ⇒ allow-flag，一次性放行、不写用户声明。"""
    with scoped_user_config(prefix="startup_trust_home_"):
        proj = scratch_path("startup_trust_proj_")
        asked: list[str] = []

        decision = WorkspaceService(proj).startup_trust(
            proj, interactive=True, allow_flag=True,
            confirm=lambda prompt: asked.append(prompt) or True)
        assert decision.allowed and decision.mode == "allow-flag", decision
        assert decision.granted_path == os.path.realpath(proj)
        assert asked == [], "allow-flag 不得进入交互确认"
        assert not _user_toml().exists(), "allow-flag 不得写声明"

        from deeparche.product.orch.workspaces import is_trusted_workspace
        assert not is_trusted_workspace(proj), "allow-flag 不得变成持久登记"
    print("✅ allow_flag ⇒ allow-flag，一次性放行且不写配置")


def test_write_failure_is_fail_visible():
    """写用户声明失败必须抛出（不得假报 joined）。"""
    with scoped_user_config(prefix="startup_trust_home_"):
        proj = scratch_path("startup_trust_proj_")
        ws_mod = _workspaces_mod()
        orig = ws_mod.add_workspace

        def boom(*_args, **_kwargs):
            raise OSError("模拟写入失败")

        ws_mod.add_workspace = boom
        try:
            try:
                WorkspaceService(proj).startup_trust(
                    proj, interactive=True, confirm=lambda _prompt: True)
            except OSError as exc:
                assert "模拟写入失败" in str(exc), exc
            else:
                raise AssertionError("写入失败必须 fail-visible，不得返回 joined")
        finally:
            ws_mod.add_workspace = orig
        assert not _user_toml().exists(), "失败路径不得留下半写配置"
    print("✅ 写入失败 fail-visible（不返回 joined）")


def test_harness_startup_trust_dto_mapping():
    """Harness 把 TrustDecision 完整映射为公共 WorkspaceStartupTrust。"""
    with scoped_user_config(prefix="startup_trust_home_"):
        root = scratch_path("startup_trust_root_")
        service = HarnessService(root)

        refused = service.workspace.startup_trust(root, interactive=False)
        assert isinstance(refused, WorkspaceStartupTrust), refused
        assert refused.allowed is False and refused.mode == "refused"
        assert refused.path == os.path.realpath(root)
        assert refused.entry is None
        assert "/workspace add" in refused.fix_hint, refused.fix_hint
        assert isinstance(refused.paths, tuple) and len(refused.paths) == 6
        assert all(isinstance(row, ConfigPathInfo) for row in refused.paths)
        assert [row.tier for row in refused.paths[:3]] == ["本地级"] * 3
        assert [row.tier for row in refused.paths[3:]] == ["用户级"] * 3
        assert not _user_toml().exists(), "refused 不得写配置"

        allow = service.workspace.startup_trust(
            root, interactive=False, allow_flag=True)
        assert allow.allowed and allow.mode == "allow-flag", allow
        assert allow.entry is None and allow.fix_hint == ""
        assert not _user_toml().exists(), "allow-flag 不得写配置"

        joined = service.workspace.startup_trust(
            root, interactive=True, confirm=lambda _prompt: True)
        assert joined.allowed and joined.mode == "joined", joined
        assert isinstance(joined.entry, WorkspaceInfo), joined.entry
        assert joined.entry.root == joined.path
        assert joined.entry.trusted and joined.entry.active
        assert joined.entry.session_count is None
        assert joined.entry.session_count_state == "not_requested"
        assert joined.fix_hint == ""
        assert _user_toml().is_file(), "joined 必须落盘用户级声明"

        # 写入失败用**未登记的新目录**（已登记路径会直接 trusted、不触发写盘）。
        unregistered = scratch_path("startup_trust_unregistered_")
        ws_mod = _workspaces_mod()
        orig = ws_mod.add_workspace

        def boom(*_args, **_kwargs):
            raise OSError("模拟写入失败")

        ws_mod.add_workspace = boom
        try:
            try:
                service.workspace.startup_trust(
                    unregistered, interactive=True,
                    confirm=lambda _prompt: True)
            except HarnessError as exc:
                assert exc.code == "internal_error", exc.code
                assert "模拟写入失败" in exc.message, exc.message
            else:
                raise AssertionError("Harness 写入失败必须 fail-visible")
        finally:
            ws_mod.add_workspace = orig
        cfg = tomllib.loads(_user_toml().read_text(encoding="utf-8"))
        fail_key = os.path.realpath(unregistered).replace("\\", "/")
        assert fail_key not in (cfg.get("workspace") or {})
    print("✅ WorkspaceStartupTrust 字段完整；Harness 映射无信息丢失")


def test_cli_control_forwards_to_harness_only():
    """CliControl 只转发 Harness `workspace.startup_trust`（无私有面依赖）。"""
    from deeparche.product.cli.control import CliControl

    calls: list[tuple] = []
    sentinel = object()

    class _FakeWorkspace:
        def startup_trust(self, path=None, *, interactive,
                          allow_flag=False, confirm=None):
            calls.append((path, interactive, allow_flag, confirm))
            return sentinel

    control = object.__new__(CliControl)
    control.service = SimpleNamespace(workspace=_FakeWorkspace())

    def confirm(_prompt: str) -> bool:
        return True

    got = control.startup_trust(
        "/tmp/startup-target", interactive=True,
        allow_flag=True, confirm=confirm)
    assert got is sentinel, got
    assert calls == [("/tmp/startup-target", True, True, confirm)], calls

    src = (Path(code_dir) / "deeparche" / "product" / "cli"
           / "control.py").read_text(encoding="utf-8")
    assert "self.service.workspace.startup_trust(" in src
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            assert not module.startswith("deeparche.product.orch"), module
            assert "workspaces" not in {a.name for a in node.names}
            assert "TrustDecision" not in {a.name for a in node.names}
        elif isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("deeparche.product.orch")
    print("✅ CliControl.startup_trust 仅转发 Harness（无 orch 私有面）")


if __name__ == "__main__":
    tests = [
        test_startup_trust_delegates_canonical_require_trusted,
        test_interactive_confirm_joins_and_is_idempotent,
        test_interactive_refuse_and_noninteractive_do_not_write,
        test_allow_flag_is_one_shot_and_does_not_write,
        test_write_failure_is_fail_visible,
        test_harness_startup_trust_dto_mapping,
        test_cli_control_forwards_to_harness_only,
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
        print(f"\n启动信任决策测试: {len(tests) - failed}/{len(tests)} 通过，"
              f"{failed} 失败")
        sys.exit(1)
    print(f"\n启动信任决策测试全部通过 ✅（{len(tests)}/{len(tests)}）")
