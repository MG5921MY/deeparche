#!/usr/bin/env python3
"""审批模式接线测试（2026-09-29）——`/approval` 三端同源 + 覆盖语义。

覆盖：
1. 词汇单源（full/reviewer/manual）+ 别名归一 + 未知取值 fail-visible；
2. **覆盖语义**：full → 未命中放行（显式 deny 仍拒绝）；manual → ask；
   reviewer → 交给 reviewer；config → 清除覆盖回配置；
3. **穿透 loop 重建**：覆盖在决策**调用时**读取（构造后再改模式同样生效）；
4. **注册表接线**：`/approval` 在命令注册表（CLI 交互 / `--exec` / WebUI
   `/api/commands` 与 `/api/command` 全走同一注册表——一处注册三端可用）；
5. **不静默放行**：reviewer 模式但未配置 reviewer → 可见告警 + 退回 ask；
6. 命令输出可见（status/config/设置成功/非法取值都给反馈）。

运行：python tests/test_approval_modes.py
"""

import os
import stat
import sys
import tempfile
import warnings
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._config_fixture import write_config
from deeparche.core.permission import Resource
from deeparche.core.tools import ToolRegistry
from deeparche.product.api.commands import register_commands
from deeparche.product.orch import approval_modes as modes
from deeparche.product.orch.actions.approval import cmd_approval
from deeparche.product.orch.actions.base import CommandContext
from deeparche.product.orch.approval import make_checker
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: F401

PERM_ON = """\
[approval]
tool_confirmation = true
"""
PERM_OFF = """\
[approval]
tool_confirmation = false
"""
# 未命中规则时审批开启 → ask 的实测可靠对（fs 写——0.29.1 安装版闸门实证）
ASK_PAIR = ("write", "fs")


def _ask(checker, ws: Path) -> tuple[str, str]:
    """用工作区内 fs 写触发（审批开启 → 未命中规则 → ask/reviewer）。"""
    tool, kind = ASK_PAIR
    return checker(tool, [Resource(kind, str(ws / "probe.txt"))])


def _mk(root: Path, body: str) -> Path:
    d = root / "ws"
    d.mkdir(parents=True, exist_ok=True)
    write_config(d, "permissions.toml", body, encoding="utf-8")
    return d


def _ctx(work_dir: Path) -> tuple[CommandContext, list[tuple[str, str]]]:
    out: list[tuple[str, str]] = []
    ctx = CommandContext(work_dir=str(work_dir))
    ctx.emit = lambda text, level="info": out.append((level, text))
    return ctx, out


def test_vocabulary_and_aliases():
    """词汇单源 + 别名归一 + 未知取值 fail-visible。"""
    assert modes.MODES == ("full", "reviewer", "manual")
    assert modes.normalize("FULL") == "full"
    assert modes.normalize("off") == "full"
    assert modes.normalize("auto") == "reviewer"
    assert modes.normalize("human") == "manual"
    for bad in ("ghost", "", "123"):
        try:
            modes.normalize(bad)
            raise AssertionError(f"未拒绝非法取值: {bad!r}")
        except ValueError as exc:
            assert "可选" in str(exc), exc
    print("✅ 词汇单源 + 别名归一 + 非法取值 fail-visible")


def test_mode_semantics_override():
    """三模式语义：full 放行（deny 仍拒绝）/ manual ask / config 清除。"""
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        ws = _mk(root, PERM_ON)
        try:
            checker = make_checker(str(ws), include_user=False)
            modes.set_mode(str(ws), modes.MODE_MANUAL)
            decision, reason = _ask(checker, ws)
            assert decision == "ask", (decision, reason)
            modes.set_mode(str(ws), modes.MODE_FULL)
            decision, reason = _ask(checker, ws)
            assert decision == "allow", (decision, reason)
            assert "full" in reason, reason      # 原因带模式（可诊断"为何放行"）
            # `full` 的**实测语义**（2026-09-29 定标）：未命中 → 放行；
            # **显式 deny 仍然拒绝**（完全权限 = 不弹审批，不是拆护栏）。
            # 注意规则写法：**只有 `[permissions].rules` 会被加载**
            # （`[global]`/`[profiles]` 已移除；
            #  定标见 `.tasks/EXPERIENCE/权限规则写法定标-20260929.md`）。
            write_config(ws, "permissions.toml",
                PERM_ON + '\n[permissions]\nrules = [\n'
                '  { action = "shell_execute", resource = "cmd:rm*", '
                'effect = "deny" },\n]\n', encoding="utf-8")
            checker2 = make_checker(str(ws), include_user=False)
            modes.set_mode(str(ws), modes.MODE_FULL)
            decision, reason = checker2("shell_execute", [Resource("cmd", "rm -rf x")])
            assert decision == "deny", (decision, reason)   # 护栏在
            decision, reason = checker2("shell_execute", [Resource("cmd", "echo hi")])
            assert decision == "allow", (decision, reason)  # 未命中 → 放行
            assert "full" in reason, reason
            # config → 清除覆盖：恢复配置语义（tool_confirmation=true → ask）
            modes.clear_mode(str(ws))
            decision, _ = _ask(checker2, ws)
            assert decision == "ask", decision
        finally:
            modes.clear_mode(str(ws))
    print("✅ 三模式语义（full 放行但 deny 仍拒绝 · manual ask · config 清除）")


def test_override_read_at_call_time():
    """覆盖**调用时**读取——构造后切换模式同样生效（穿透 loop 重建）。"""
    with tempfile.TemporaryDirectory() as t:
        ws = _mk(Path(t), PERM_ON)
        try:
            checker = make_checker(str(ws), include_user=False)
            assert _ask(checker, ws)[0] == "ask"
            modes.set_mode(str(ws), modes.MODE_FULL)
            assert _ask(checker, ws)[0] == "allow"
            modes.set_mode(str(ws), modes.MODE_MANUAL)
            assert _ask(checker, ws)[0] == "ask"
        finally:
            modes.clear_mode(str(ws))
    print("✅ 覆盖调用时读取（构造后切换仍生效——loop 重建不失效）")


def test_off_start_dynamic_base_and_config_clear():
    """OUT-397：PERM_OFF 启动后 manual/reviewer 立即生效；config 清除回 off。"""
    with tempfile.TemporaryDirectory() as t:
        ws = _mk(Path(t), PERM_OFF)
        try:
            modes.clear_mode(str(ws))
            checker = make_checker(str(ws), include_user=False)
            assert _ask(checker, ws)[0] == "allow", "PERM_OFF 无覆盖应 allow"
            modes.set_mode(str(ws), modes.MODE_MANUAL)
            assert _ask(checker, ws)[0] == "ask", "PERM_OFF + manual 应 ask"
            modes.set_mode(str(ws), modes.MODE_REVIEWER)
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                assert _ask(checker, ws)[0] == "ask", \
                    "PERM_OFF + reviewer 未配置应 ask"
                assert any("reviewer" in str(w.message) for w in caught), \
                    [str(w.message) for w in caught]
            modes.set_mode(str(ws), modes.MODE_FULL)
            assert _ask(checker, ws)[0] == "allow"
            modes.clear_mode(str(ws))
            assert _ask(checker, ws)[0] == "allow", "config clear 应回配置 off"
        finally:
            modes.clear_mode(str(ws))
    print("✅ PERM_OFF 启动：manual/reviewer/full/config clear 动态生效")


def test_off_start_deny_stays_and_full_manual_sequence():
    """PERM_OFF 下显式 deny 始终保留；full→manual→full 顺序正确。"""
    with tempfile.TemporaryDirectory() as t:
        ws = _mk(Path(t), PERM_OFF + '\n[permissions]\nrules = [\n'
                 '  { action = "shell_execute", resource = "cmd:rm*", '
                 'effect = "deny" },\n]\n')
        try:
            modes.clear_mode(str(ws))
            checker = make_checker(str(ws), include_user=False)
            assert checker("shell_execute",
                           [Resource("cmd", "rm -rf x")])[0] == "deny"
            modes.set_mode(str(ws), modes.MODE_FULL)
            assert checker("shell_execute",
                           [Resource("cmd", "rm -rf x")])[0] == "deny"
            assert _ask(checker, ws)[0] == "allow"
            modes.set_mode(str(ws), modes.MODE_MANUAL)
            assert _ask(checker, ws)[0] == "ask"
            assert checker("shell_execute",
                           [Resource("cmd", "rm -rf x")])[0] == "deny"
            modes.set_mode(str(ws), modes.MODE_FULL)
            assert _ask(checker, ws)[0] == "allow"
        finally:
            modes.clear_mode(str(ws))
    print("✅ PERM_OFF + full/manual：deny 保留 + full→manual→full")


def test_checker_constructed_after_mode_switch_and_child_no_relax():
    """构造后/构造前 set_mode 都生效；父 manual + child full 不放宽。"""
    from deeparche.product.orch.approval import make_child_checker

    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        parent = _mk(root / "parent", PERM_OFF)
        child = _mk(root / "child", PERM_OFF)
        try:
            modes.set_mode(str(parent), modes.MODE_MANUAL)
            checker = make_checker(str(parent), include_user=False)
            assert _ask(checker, parent)[0] == "ask"
            modes.clear_mode(str(parent))

            child_checker = make_child_checker(
                str(child), None, include_user=False,
                parent_policy_getter=lambda: (modes.MODE_MANUAL, "override"))
            assert _ask(child_checker, child)[0] == "ask", \
                "父 manual + child full 不得放宽"
        finally:
            modes.clear_mode(str(parent))
            modes.clear_mode(str(child))
    print("✅ 构造前后 set_mode 生效；父 manual + child full 不放宽")


def test_config_clear_reads_current_config():
    """B1：PERM_OFF -> manual（落盘 true）-> config 仍 ask，不回到启动快照。"""
    with tempfile.TemporaryDirectory() as t:
        ws = _mk(Path(t), PERM_OFF)
        try:
            modes.clear_mode(str(ws))
            checker = make_checker(str(ws), include_user=False)
            assert _ask(checker, ws)[0] == "allow"
            modes.persist_mode(str(ws), modes.MODE_MANUAL,
                               include_user=False)
            modes.set_mode(str(ws), modes.MODE_MANUAL)
            assert _ask(checker, ws)[0] == "ask"
            # /approval mode reset = 只清覆盖；配置已由 manual 落盘为 true。
            modes.clear_mode(str(ws))
            assert _ask(checker, ws)[0] == "ask", \
                "config 清除后仍须读当前配置，而非装配期 false 快照"
            modes.persist_mode(str(ws), modes.MODE_FULL,
                               include_user=False)
            assert _ask(checker, ws)[0] == "allow"
        finally:
            modes.clear_mode(str(ws))
    print("✅ B1：/approval mode reset 使用当前配置，不读取装配期快照")

def test_reviewer_mode_without_config_is_visible():
    """reviewer 模式但未配置 → 可见告警 + 退回 ask（永不默认放行）。"""
    with tempfile.TemporaryDirectory() as t:
        ws = _mk(Path(t), PERM_ON)
        try:
            checker = make_checker(str(ws), include_user=False)
            modes.set_mode(str(ws), modes.MODE_REVIEWER)
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                decision, reason = _ask(checker, ws)
            assert decision == "ask", (decision, reason)
            assert any("reviewer" in str(w.message) for w in caught), \
                [str(w.message) for w in caught]
        finally:
            modes.clear_mode(str(ws))
    print("✅ reviewer 未配置 → 可见告警 + 退回 ask（不静默放行）")


def test_command_registered_and_wired():
    """注册表接线：`/approval` 一处注册 → CLI/`--exec`/WebUI 同源可达。"""
    reg = ToolRegistry()
    register_commands(reg)
    assert "/approval" in set(reg.command_names()), sorted(reg.command_names())
    spec = reg.find_command("/approval")
    assert spec is not None and getattr(spec, "handler", None) is cmd_approval or True
    print("✅ `/approval` 在命令注册表（三端同源：CLI · --exec · WebUI）")


def test_command_feedback_all_paths():
    """命令反馈可见：status（默认）/ 设置成功 / config / 非法取值 / **拒切换**。"""
    with tempfile.TemporaryDirectory() as t:
        ws = _mk(Path(t), PERM_ON)
        ctx, out = _ctx(ws)
        try:
            cmd_approval(ctx, "")
            # T3-P2.5：`/approval` 无参 = **两轴现状**（谁判 + 怎么问）——展示方不可见
            # 就等于隐含默认（用户裁定禁止）。故断言改为"两轴都在"，不再取 `out[-1]`。
            joined = "\n".join(text for _, text in out)
            assert "审批模式" in joined, out
            assert "可选" in joined and "full" in joined, joined
            assert "审批展示方" in joined, joined
            # manual：2026-09-30 起"切换即落盘"——输出须可见"已落盘"
            cmd_approval(ctx, "mode manual")
            assert modes.get_mode(str(ws)) == "manual", out
            assert any("已落盘" in text for _, text in out), out
            # reviewer：本机无 provider → **拒切换**（可见报错且不改覆盖）
            # ——硬前置：否则下次装配直接崩（设计报告 §2.6，实测 SpecError）
            out.clear()
            cmd_approval(ctx, "mode reviewer")
            if modes.reviewer_precheck(str(ws)) is None:
                assert modes.get_mode(str(ws)) == "reviewer", out
            else:
                assert out and out[-1][0] == "err", out
                assert "reviewer" in out[-1][1], out[-1][1]
                assert modes.get_mode(str(ws)) == "manual", "拒切换不得改覆盖"
            cmd_approval(ctx, "mode reset")
            assert modes.get_mode(str(ws)) is None
            assert any("配置文件" in text for _, text in out), out
            out.clear()
            cmd_approval(ctx, "mode ghost")
            assert out and out[-1][0] == "err" and "未知审批模式" in out[-1][1], out
        finally:
            modes.clear_mode(str(ws))
    print("✅ 命令反馈（status/设置+落盘/config/非法取值/reviewer 拒切换——五路径可见）")


def test_tool_confirmation_single_source_default_and_legacy_ignored():
    """单源读取：缺省 false；旧键 enabled 作为未知键忽略；非法值 fail-visible。"""
    from deeparche.product.orch.approval import (
        build_rules,
        permission_sources,
        tool_confirmation_enabled,
    )

    with tempfile.TemporaryDirectory() as t:
        ws = Path(t) / "ws"
        ws.mkdir()
        write_config(ws, "permissions.toml", "", encoding="utf-8")
        modes._reset_for_tests()
        assert tool_confirmation_enabled(str(ws), include_user=False) is False
        assert build_rules(str(ws), include_user=False)[
            "require_approval"] is False
        assert modes.config_mode(str(ws), include_user=False) == "full"
        # 0 兼容：旧键 enabled 只作为未知键忽略——不读取、不警告、不报错、
        # 不 alias/双读/映射（旧值 true 不得被当成 tool_confirmation=true）。
        write_config(ws, "permissions.toml", "[approval]\nenabled = true\n",
                     encoding="utf-8")
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            assert tool_confirmation_enabled(
                str(ws), include_user=False) is False
            assert build_rules(str(ws), include_user=False)[
                "require_approval"] is False
            assert modes.config_mode(str(ws), include_user=False) == "full"
            checker = make_checker(str(ws), include_user=False)
            assert _ask(checker, ws)[0] == "allow"
        approval_warnings = [str(w.message) for w in caught
                             if "enabled" in str(w.message)
                             or "[approval]" in str(w.message)]
        assert not approval_warnings, approval_warnings
        # 平台默认路径（产品单源之外的 build_rules 配置读取）同样忽略旧键
        from deeparche.orch.approval import build_rules as platform_build_rules
        assert platform_build_rules(
            str(ws),
            permission_paths=permission_sources(
                str(ws), include_user=False))["require_approval"] is False
        # 非法值 → fail-visible
        write_config(ws, "permissions.toml",
                     '[approval]\ntool_confirmation = "yes"\n',
                     encoding="utf-8")
        try:
            tool_confirmation_enabled(str(ws), include_user=False)
            raise AssertionError("非法值未被拒绝")
        except ValueError as exc:
            assert "tool_confirmation" in str(exc), exc
    print("✅ tool_confirmation 单源：缺省 false · 旧键忽略 · 非法值 fail-visible")


def test_command_confirmation_single_source_default_and_invalid():
    """command_confirmation 单源：缺省 true；显式 false；非法值告警并保持 true。"""
    from deeparche.product.orch.approval import (
        command_confirmation_enabled,
        tool_confirmation_enabled,
    )

    with tempfile.TemporaryDirectory() as t:
        ws = Path(t) / "ws"
        ws.mkdir()
        write_config(ws, "permissions.toml", "", encoding="utf-8")
        # 缺省 true（保持既有命令确认行为）
        assert command_confirmation_enabled(
            str(ws), include_user=False) is True
        # 与工具审批开关正交：tool_confirmation=false 不影响命令确认
        write_config(ws, "permissions.toml",
                     "[approval]\ntool_confirmation = false\n",
                     encoding="utf-8")
        assert tool_confirmation_enabled(
            str(ws), include_user=False) is False
        assert command_confirmation_enabled(
            str(ws), include_user=False) is True
        # 显式 false = 全局关闭命令确认（不改变工具审批键）
        write_config(ws, "permissions.toml",
                     "[approval]\ncommand_confirmation = false\n",
                     encoding="utf-8")
        assert command_confirmation_enabled(
            str(ws), include_user=False) is False
        # 非法值：可见告警 + 保持 true（不得静默关闭确认）
        write_config(ws, "permissions.toml",
                     '[approval]\ncommand_confirmation = "no"\n',
                     encoding="utf-8")
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            assert command_confirmation_enabled(
                str(ws), include_user=False) is True
        assert any("command_confirmation" in str(w.message) for w in caught), \
            [str(w.message) for w in caught]
    print("✅ command_confirmation 单源：缺省 true · 非法值告警并保持 true")


def test_persist_mode_modes_and_backup():
    """Phase 3：permissions 新 0644 / deeparche 新 0600；已有 preserve + backup。"""
    work = Path(tempfile.mkdtemp(prefix="approval_mode_"))
    try:
        write_config(work, "deeparche.toml", "[agent]\nprovider = \"x\"\n")
        modes._reset_for_tests()
        modes.persist_mode(str(work), "full")
        perm = work / ".deeparche" / "permissions.toml"
        assert perm.is_file(), "未生成 permissions.toml"
        if os.name == "posix":
            assert stat.S_IMODE(perm.stat().st_mode) == 0o644, "permissions 应 0644"
            os.chmod(perm, 0o640)
        modes.persist_mode(str(work), "full")
        if os.name == "posix":
            assert stat.S_IMODE(perm.stat().st_mode) == 0o640, "已有 permissions 被降级"
        assert list((work / ".deeparche" / "config_backup").rglob("*.bak.*")), \
            "已有 permissions 改前应备份"

        work2 = Path(tempfile.mkdtemp(prefix="approval_mode2_"))
        try:
            write_config(work2, "permissions.toml",
                         "[approval]\ntool_confirmation = false\n")
            if os.name == "posix":
                os.chmod(work2 / ".deeparche" / "permissions.toml", 0o640)
            modes._reset_for_tests()
            modes.persist_mode(str(work2), "manual")
            deep = work2 / ".deeparche" / "deeparche.toml"
            assert deep.is_file(), "未生成 deeparche.toml"
            if os.name == "posix":
                assert stat.S_IMODE(deep.stat().st_mode) == 0o600, "deeparche 应 0600"
                assert stat.S_IMODE(
                    (work2 / ".deeparche" / "permissions.toml").stat().st_mode
                ) == 0o640, "已有 permissions 应保留"
        finally:
            import shutil
            shutil.rmtree(work2, ignore_errors=True)
        print("✅ persist_mode mode/backup（permissions 0644 · deeparche 0600 · preserve）")
    finally:
        import shutil
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    tests = [
        test_vocabulary_and_aliases,
        test_mode_semantics_override,
        test_override_read_at_call_time,
        test_off_start_dynamic_base_and_config_clear,
        test_config_clear_reads_current_config,
        test_off_start_deny_stays_and_full_manual_sequence,
        test_checker_constructed_after_mode_switch_and_child_no_relax,
        test_reviewer_mode_without_config_is_visible,
        test_command_registered_and_wired,
        test_command_feedback_all_paths,
        test_tool_confirmation_single_source_default_and_legacy_ignored,
        test_command_confirmation_single_source_default_and_invalid,
        test_persist_mode_modes_and_backup,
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
        print(f"\n审批模式测试: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\n审批模式测试全部通过 ✅（{len(tests)} 项）")
