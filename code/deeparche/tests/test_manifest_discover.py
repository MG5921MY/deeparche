"""统一清单包发现测试（批 C2——2026-09-22）。

覆盖：
1. 扫描根优先级/覆盖：project > declared > user > builtin（同名首个胜出）
2. 去重：同一包目录出现在多个根 → 只出现一次（不误告警覆盖）
3. enabled=false → 跳过（stderr 可见）
4. fail-visible：on_error="raise" 上抛 / "warn" 可见跳过
5. 仅清单包（REJECT 边界）：目录内 .py/.md 但无 <kind>.toml → 不发现
6. 顺序确定：同根多包 sorted；跨根高优先在前
7. warn_shadowed：覆盖告警（可选）
8. agents 迁移等价：discover_presets 优先级/容错/enabled 与统一发现一致

运行：python tests/test_manifest_discover.py
"""

import io
import sys
import tempfile
import contextlib
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

from deeparche.product.manifest import (  # noqa: E402
    ScanRoot,
    discover_manifests,
)


def _agent_pkg(root: Path, dirname: str, *, name: str | None = None,
               enabled: bool | None = None, extra: str = "") -> Path:
    """构造 agent 清单包（root/dirname/agent.toml）。"""
    d = root / dirname
    d.mkdir(parents=True, exist_ok=True)
    lines = ["[agent]"]
    if name is not None:
        lines.append(f'name = "{name}"')
    if enabled is not None:
        lines.append(f"enabled = {str(enabled).lower()}")
    lines.append(extra)
    (d / "agent.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return d


def _tool_pkg(root: Path, dirname: str, *, enabled: bool = False) -> Path:
    """构造最小 tool 清单包（disabled 不要求 entry 文件存在）。"""
    d = root / dirname
    d.mkdir(parents=True, exist_ok=True)
    (d / "tool.toml").write_text(
        f'[tool]\nname = "{dirname}"\nenabled = {str(enabled).lower()}\n'
        'tools = []\ncommands = []\nentry = "entry.py:register"\n',
        encoding="utf-8")
    return d


def _channel_pkg(root: Path, dirname: str, *, enabled: bool = False) -> Path:
    d = root / dirname
    d.mkdir(parents=True, exist_ok=True)
    (d / "channel.toml").write_text(
        f'[channel]\nname = "{dirname}"\nenabled = {str(enabled).lower()}\n',
        encoding="utf-8")
    return d


def test_priority_and_override():
    """优先级：project > declared > user > builtin；同名首个胜出。"""
    with tempfile.TemporaryDirectory() as tmp:
        t = Path(tmp)
        p_dir, d_dir, u_dir, b_dir = (t / n for n in ("proj", "decl", "user", "built"))
        for d in (p_dir, d_dir, u_dir, b_dir):
            d.mkdir()
        # 同名 "code" 在四个根——project 应胜出
        for d, desc in ((b_dir, "builtin"), (u_dir, "user"),
                        (d_dir, "declared"), (p_dir, "project")):
            _agent_pkg(d, "code", name="code", extra=f'description = "{desc}"')
        roots = [ScanRoot(p_dir, "project"), ScanRoot(d_dir, "declared"),
                 ScanRoot(u_dir, "user"), ScanRoot(b_dir, "builtin")]
        packs = discover_manifests("agent", roots)
        assert [p.name for p in packs] == ["code"], [p.name for p in packs]
        assert packs[0].description == "project", packs[0].description
        # 缺 project → declared 胜出
        packs2 = discover_manifests("agent", roots[1:])
        assert packs2[0].description == "declared", packs2[0].description
        # 独有名字全部保留
        _agent_pkg(u_dir, "solo", name="solo")
        packs3 = discover_manifests("agent", roots)
        assert sorted(p.name for p in packs3) == ["code", "solo"]
    print("✅ 优先级/覆盖（project>declared>user>builtin——首个胜出）")


def test_dedup_and_sorted():
    """去重（同目录多根）+ 顺序确定（同根 sorted——高优先在前）。"""
    with tempfile.TemporaryDirectory() as tmp:
        t = Path(tmp)
        a, b = t / "a", t / "b"
        a.mkdir(); b.mkdir()
        shared = _agent_pkg(t / "shared", "shared", name="shared")
        _agent_pkg(a, "zeta", name="zeta")
        _agent_pkg(a, "alpha", name="alpha")
        # shared 目录被两个根指向（模拟锚定+声明重合）
        roots = [ScanRoot(a, "project"), ScanRoot(shared.parent, "declared"),
                 ScanRoot(b, "user")]
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            packs = discover_manifests("agent", roots)
        names = [p.name for p in packs]
        assert names.count("shared") == 1, names
        assert names == ["alpha", "zeta", "shared"], names  # 同根 sorted + 高优先在前
        assert err.getvalue() == "", f"去重不应告警: {err.getvalue()!r}"
    print("✅ 去重 + 顺序（同根 sorted——高优先根在前）")


def test_enabled_and_fail_visible():
    """enabled=false 跳过（可见）；on_error 两态。"""
    with tempfile.TemporaryDirectory() as tmp:
        t = Path(tmp)
        root = t / "root"
        root.mkdir()
        _agent_pkg(root, "on", name="on")
        _agent_pkg(root, "off", name="off", enabled=False)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            packs = discover_manifests("agent", [ScanRoot(root, "user")])
        assert [p.name for p in packs] == ["on"], [p.name for p in packs]
        assert "enabled=false" in err.getvalue(), err.getvalue()

        # 坏清单：warn 可见跳过 / raise 上抛
        bad = root / "broken"
        bad.mkdir()
        (bad / "agent.toml").write_text("not [valid", encoding="utf-8")
        err2 = io.StringIO()
        with contextlib.redirect_stderr(err2):
            packs2 = discover_manifests("agent", [ScanRoot(root, "user")])
        assert [p.name for p in packs2] == ["on"], [p.name for p in packs2]
        assert "清单包跳过" in err2.getvalue(), err2.getvalue()
        from deeparche.product.manifest import ManifestError
        try:
            discover_manifests("agent", [ScanRoot(root, "user")], on_error="raise")
            assert False, "on_error=raise 应上抛"
        except ManifestError as exc:
            assert "清单解析失败" in str(exc), exc
    print("✅ enabled=false 跳过（可见）+ on_error 两态（warn/raise）")


def test_tool_disabled_is_silent_and_channel_visible():
    """tool disabled 无 stdout/stderr；channel disabled 仍可见。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "root"
        root.mkdir()
        _tool_pkg(root, "off_tool", enabled=False)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            packs = discover_manifests("tool", [ScanRoot(root, "user")])
        assert packs == [], packs
        assert out.getvalue() == "", f"tool disabled 不得写 stdout: {out.getvalue()!r}"
        assert err.getvalue() == "", f"tool disabled 不得写 stderr: {err.getvalue()!r}"

        _channel_pkg(root, "off_channel", enabled=False)
        err2 = io.StringIO()
        with contextlib.redirect_stderr(err2):
            channels = discover_manifests("channel", [ScanRoot(root, "user")])
        assert channels == [], channels
        assert "enabled=false" in err2.getvalue(), err2.getvalue()
    print("✅ tool disabled 静默 / channel disabled 可见提示")


def test_check_command_completion_disabled_pack_safe():
    """enabled=false 的 pack 不能让 check_command_completion 调 None。"""
    from unittest import mock
    from deeparche.scripts import check_command_completion as check_mod
    from deeparche.product.manifest import load_manifest

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        pkg = _tool_pkg(root / "packs", "probe_off", enabled=False)
        pack = load_manifest(pkg / "tool.toml")
        with mock.patch(
                "deeparche.product.manifest.discover_manifests",
                return_value=[pack]):
            _reg, notes = check_mod.build_command_registry(str(root))
    assert not any("装载失败" in n for n in notes), notes
    print("✅ check_command_completion 跳过 disabled pack（不调用 None）")


def test_manifest_only_boundary():
    """REJECT 边界：无 <kind>.toml 的目录（裸 .py/.md）不发现。"""
    with tempfile.TemporaryDirectory() as tmp:
        t = Path(tmp)
        root = t / "root"
        root.mkdir()
        _agent_pkg(root, "real", name="real")
        # 裸代码目录（有 .py/.md——无清单）——不得被发现
        bare = root / "bare_code"
        bare.mkdir()
        (bare / "agent.py").write_text("print('never auto-loaded')\n", encoding="utf-8")
        (bare / "README.md").write_text("# 裸目录\n", encoding="utf-8")
        # 顶层裸文件也不认
        (root / "loose.toml").write_text("[agent]\n", encoding="utf-8")
        packs = discover_manifests("agent", [ScanRoot(root, "project")])
        assert [p.name for p in packs] == ["real"], [p.name for p in packs]
    print("✅ 仅清单包（裸 .py/.md/顶层散文件不扫——REJECT 边界）")


def test_warn_shadowed():
    """覆盖告警（可选——默认静默）。"""
    with tempfile.TemporaryDirectory() as tmp:
        t = Path(tmp)
        hi, lo = t / "hi", t / "lo"
        hi.mkdir(); lo.mkdir()
        _agent_pkg(hi, "x", name="x", extra='description = "高"')
        _agent_pkg(lo, "x", name="x", extra='description = "低"')
        roots = [ScanRoot(hi, "project"), ScanRoot(lo, "user")]
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            packs = discover_manifests("agent", roots)
        assert err.getvalue() == "", f"默认静默: {err.getvalue()!r}"
        assert packs[0].description == "高"
        err2 = io.StringIO()
        with contextlib.redirect_stderr(err2):
            discover_manifests("agent", roots, warn_shadowed=True)
        assert "同名覆盖" in err2.getvalue(), err2.getvalue()
    print("✅ warn_shadowed（默认静默——可开）")


def test_agents_discovery_equivalence():
    """agents 迁移等价：discover_presets 走统一发现（优先级/容错/enabled）。"""
    import os
    from deeparche.product.orch.agents import discover_presets

    saved_home = os.environ.get("HOME", "")
    saved_profile = os.environ.get("USERPROFILE", "")
    try:
        with tempfile.TemporaryDirectory() as fake_home, \
                tempfile.TemporaryDirectory() as proj:
            os.environ["USERPROFILE"] = fake_home
            os.environ["HOME"] = fake_home
            # 用户级：code-agent（全局）+ disabled 预设
            u = Path(fake_home) / ".deeparche" / "agents"
            _agent_pkg(u, "code-agent", name="code-agent",
                       extra='description = "用户级"')
            _agent_pkg(u, "off-agent", name="off-agent", enabled=False)
            # 项目级：同名 code-agent（应胜出）+ 坏清单（容错跳过）
            p = Path(proj) / ".deeparche" / "agents"
            _agent_pkg(p, "code-agent", name="code-agent",
                       extra='description = "项目级"')
            bad = p / "broken"
            bad.mkdir()
            (bad / "agent.toml").write_text("not [valid", encoding="utf-8")
            # 声明目录：declared
            declared = Path(proj) / "custom"
            _agent_pkg(declared, "declared", name="declared")

            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                presets = discover_presets(proj, extra_dirs=["custom"])
            assert presets["code-agent"].description == "项目级", \
                presets["code-agent"].description
            assert "declared" in presets and "broken" not in presets
            assert "off-agent" not in presets, "enabled=false 预设应跳过"
            assert "enabled=false" in err.getvalue(), err.getvalue()
            # 内置预设仍在（plan——最低优先级）
            assert "plan" in presets, list(presets)
    finally:
        if saved_home:
            os.environ["HOME"] = saved_home
        else:
            os.environ.pop("HOME", None)
        if saved_profile:
            os.environ["USERPROFILE"] = saved_profile
        else:
            os.environ.pop("USERPROFILE", None)
    print("✅ agents 迁移等价（优先级/声明/容错/enabled/内置）")


if __name__ == "__main__":
    tests = [
        test_priority_and_override,
        test_dedup_and_sorted,
        test_enabled_and_fail_visible,
        test_tool_disabled_is_silent_and_channel_visible,
        test_check_command_completion_disabled_pack_safe,
        test_manifest_only_boundary,
        test_warn_shadowed,
        test_agents_discovery_equivalence,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    if failed:
        print(f"\n清单包发现测试: {len(tests) - failed}/{len(tests)} 通过")
        sys.exit(1)
    print(f"\n清单包发现测试全部通过 ✅（{len(tests)} 项）")
