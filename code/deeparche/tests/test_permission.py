#!/usr/bin/env python3
"""权限单一规则模型测试（DEC-000080）。

覆盖：
- Rule/evaluator（资源级：同资源 deny > allow；跨资源 deny > ask > allow）
- [permissions].rules_mode / rules（extend/replace、mode-only）
- 旧 permissions.local 设计不存在（不探测/不提示）
- 命令面 adapter + shell/process/approval 同一 Rule
- fs/net/cmd/tool 同一 evaluator
"""

from __future__ import annotations

import os
import sys
import tempfile
import warnings
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402
from deeparche.tests._config_fixture import write_config  # noqa: E402

from deeparche.core.permission import (
    DEFAULT_PERMISSION_RULES,
    FsPathUnresolved,
    Resource,
    Rule,
    build_resources,
    command_surface_resources,
    evaluate,
    evaluate_command_surface,
    normalize_fs_path,
    is_dangerous_device_path,
)
from deeparche.builtin.command_surface import parse_command_surface
from deeparche.product.orch.approval import build_rules, make_checker


def _perms(work: str, body: str = "") -> dict:
    write_config(work, "permissions.toml",
                 "[approval]\nenabled = true\n\n" + body)
    return build_rules(work, include_user=False)


def test_evaluator_resource_priority_and_resources():
    """同资源 deny > allow；规则顺序不再覆盖拒绝。"""
    rules = (
        Rule("*", Resource("cmd", "rm*"), "deny"),
        Rule("shell_execute", Resource("cmd", "rm -rf /safe*"), "allow"),
    )
    # 同一 cmd 资源上 deny 优先，后置 allow 不得覆盖
    assert evaluate("shell_execute", [Resource("cmd", "rm -rf /safe/x")],
                    rules=rules) == "deny"
    assert evaluate("shell_execute", [Resource("cmd", "rm -rf /other")],
                    rules=rules) == "deny"
    assert evaluate("shell_execute", [Resource("cmd", "echo hi")],
                    rules=rules) is None
    # 无 global_deny 参数/特权层
    assert "global_deny" not in evaluate.__code__.co_varnames
    # 只有 allow 时仍然允许
    assert evaluate("shell_execute", [Resource("cmd", "git status")],
                    rules=(Rule("shell_execute", Resource("cmd", "git status*"), "allow"),)
                    ) == "allow"

    tool = type("T", (), {"name": "file_read",
                          "resource_args": {"path": "fs"}})()
    rs = build_resources(tool, {"path": ["a", "b"]})
    assert Resource("tool", "file_read") in rs
    assert Resource("fs", "a") in rs and Resource("fs", "b") in rs
    assert evaluate("webfetch", [Resource("net", "api.example.com")],
                    rules=(Rule("*", Resource("net", "*.example.com"), "deny"),)) == "deny"
    assert evaluate("mcp_call", [Resource("mcp", "browser:navigate")],
                    rules=(Rule("*", Resource("mcp", "browser:*"), "deny"),)) == "deny"
    print("✅ evaluator 资源优先级 / Resource / build_resources / net/mcp")


def test_rules_mode_and_default_pack():
    with tempfile.TemporaryDirectory(prefix="perm_rules_") as d:
        base = _perms(d, "")
        assert base["rules"] == list(DEFAULT_PERMISSION_RULES)
        assert base["require_approval"] is True

        ext = _perms(d, '[permissions]\nrules = [\n'
                        ' { action="*", resource="cmd:rm*", effect="deny" },\n]\n')
        assert list(DEFAULT_PERMISSION_RULES) == ext["rules"][:len(DEFAULT_PERMISSION_RULES)]
        assert any(r.resource.kind == "cmd" for r in ext["rules"])

        write_config(d, "permissions.toml",
                     '[approval]\nenabled = true\n'
                     '[permissions]\nrules_mode = "replace"\n')
        empty = build_rules(d, include_user=False)
        assert empty["rules"] == []

        write_config(d, "permissions.toml",
                     '[approval]\nenabled = true\n'
                     '[permissions]\nrules_mode = "replace"\nrules = [\n'
                     ' { action="*", resource="cmd:rm*", effect="deny" },\n]\n')
        only = build_rules(d, include_user=False)
        assert only["rules"] == [Rule("*", Resource("cmd", "rm*"), "deny")]

        # 同资源 deny > allow：用户 allow 不能覆盖默认设备 deny
        write_config(d, "permissions.toml",
                     '[approval]\nenabled = true\n'
                     '[permissions]\nrules = [\n'
                     ' { action="shell_execute", resource="fs:/dev/sd*", effect="allow" },\n]\n')
        override = build_rules(d, include_user=False)
        assert evaluate("shell_execute", [Resource("fs", "/dev/sda")],
                        rules=tuple(override["rules"])) == "deny"
        # replace 才可显式改变默认 deny 面
        write_config(d, "permissions.toml",
                     '[approval]\nenabled = true\n'
                     '[permissions]\nrules_mode="replace"\nrules = [\n'
                     ' { action="shell_execute", resource="fs:/dev/sd*", effect="allow" },\n]\n')
        replaced = build_rules(d, include_user=False)
        assert evaluate("shell_execute", [Resource("fs", "/dev/sda")],
                        rules=tuple(replaced["rules"])) == "allow"
    print("✅ rules_mode：extend/replace + 空/非空 rules + 同资源 deny 优先")


def test_make_checker_single_evaluator():
    with tempfile.TemporaryDirectory(prefix="perm_check_") as d:
        _perms(d, '[permissions]\nrules = [\n'
                   ' { action="file_*", resource="fs:**", effect="allow" },\n'
                   ' { action="*", resource="tool:todo", effect="deny" },\n'
                   ' { action="*", resource="cmd:rm -rf *", effect="deny" },\n'
                   ' { action="shell_execute", resource="cmd:rm -rf /safe*", effect="allow" },\n'
                   ']\n')
        c = make_checker(d, include_user=False)
        assert c("file_read", [Resource("fs", os.path.join(d, "x"))])[0] == "allow"
        assert c("todo", [Resource("tool", "todo")])[0] == "deny"
        assert c("shell_execute", [Resource("cmd", "rm -rf /tmp/x")])[0] == "deny"
        # 同一 cmd 资源 deny 优先；后置 allow 不覆盖
        assert c("shell_execute", [Resource("cmd", "rm -rf /safe/x")])[0] == "deny"
        assert c("shell_execute", [Resource("cmd", "echo")])[0] == "ask"
    print("✅ make_checker：fs/tool/cmd 同一资源级 evaluator")


def test_command_adapter_and_tools():
    from deeparche.core.tools import ToolRegistry
    from deeparche.builtin.shell_tool import register_shell_tool
    from deeparche.builtin.process_tool import register_process_tools
    rules = (Rule("*", Resource("cmd", "rm*"), "deny"),)
    for cmd in ("sudo rm -rf /tmp/x", "bash -lc 'rm -rf /tmp/x'",
                "env -S'sh -c \"rm -rf /tmp/x\"'",
                "cmd /c rm -rf /tmp/x", "pwsh -Command rm -rf /tmp/x"):
        verdict = evaluate_command_surface(
            "shell_execute", parse_command_surface(cmd), rules)
        assert verdict.effect == "deny", (cmd, verdict)
    # parser 不可完整观察 -> unobservable（不是 ask）
    bad = parse_command_surface("echo '")
    assert evaluate_command_surface("shell_execute", bad, rules).effect == "unobservable"

    with tempfile.TemporaryDirectory(prefix="perm_tools_") as d:
        shell = ToolRegistry()
        register_shell_tool(shell, d, permission_rules=rules)
        proc = ToolRegistry()
        register_process_tools(proc, d, permission_rules=rules)
        assert "拒绝执行危险命令" in str(shell.execute(
            "shell_execute", {"command": "sudo rm -rf /tmp/x"}))
        assert "拒绝执行危险命令" in str(proc.execute(
            "process_start", {"command": "pwsh -Command rm -rf /tmp/x"}))
        # 工具边界不持第二策略：unobservable 不在工具内 fail-closed
        assert "命令无法安全确认" not in str(shell.execute(
            "shell_execute", {"command": "echo '"}))
        assert "命令无法安全确认" not in str(proc.execute(
            "process_start", {"command": "echo '"}))
    print("✅ 命令 adapter + shell/process 同一 Rule（工具边界只执行 visible deny）")


def test_default_device_pack_and_safe_targets():
    """OUT-000326：危险块设备输出 deny；安全目标不误杀；审批关闭仍 deny。"""
    from deeparche.core.permission import DEFAULT_PERMISSION_RULES
    from deeparche.core.tools import ToolRegistry
    from deeparche.builtin.shell_tool import register_shell_tool
    from deeparche.builtin.process_tool import register_process_tools

    dangerous = ("/dev/sda", "/dev/nvme0n1", "/dev/vda", "/dev/hda",
                 "/dev/xvda", "/dev/mmcblk0", "/dev/disk/by-id/foo")
    safe = ("/dev/null", "/dev/shm/x", "/dev/fd/2",
            "/dev/stdout", "/dev/stderr", "/dev/tty")
    for target in dangerous:
        verdict = evaluate_command_surface(
            "shell_execute", parse_command_surface(f"echo hi > {target}"),
            DEFAULT_PERMISSION_RULES)
        assert verdict.effect == "deny", (target, verdict)
    for target in safe:
        verdict = evaluate_command_surface(
            "shell_execute", parse_command_surface(f"echo hi > {target}"),
            DEFAULT_PERMISSION_RULES)
        assert verdict.effect != "deny", (target, verdict)

    with tempfile.TemporaryDirectory(prefix="perm_devices_") as d:
        rules = build_rules(d, include_user=False)["rules"]
        shell = ToolRegistry()
        register_shell_tool(shell, d, permission_rules=rules)
        proc = ToolRegistry()
        register_process_tools(proc, d, permission_rules=rules)
        # 关闭审批：工具边界仍默认拒绝危险设备
        c = make_checker(d, include_user=False, require_approval=False)
        for target in dangerous:
            cmd = f"echo hi > {target}"
            assert "拒绝执行危险命令" in str(shell.execute(
                "shell_execute", {"command": cmd})), target
            assert "拒绝执行危险命令" in str(proc.execute(
                "process_start", {"command": cmd})), target
            assert c("shell_execute", [Resource("cmd", cmd)])[0] == "deny", target
    print("✅ 默认设备 pack：危险族 deny / 安全目标放行 / 关闭审批仍 deny")


def test_resource_matrix_and_paths():
    """OUT-000329：跨资源 deny、同一资源 deny、全 allow、归一化与安全目标。"""
    cmd_allow = Rule("shell_execute", Resource("cmd", "git status*"), "allow")
    fs_deny_sd = Rule("*", Resource("fs", "/dev/sd*"), "deny")
    fs_deny_nvme = Rule("*", Resource("fs", "/dev/nvme*"), "deny")
    rules = (cmd_allow, fs_deny_sd, fs_deny_nvme)
    for command in ("git status > /dev/sda",
                    "git status; echo > /dev/nvme0n1"):
        surface = parse_command_surface(command)
        assert evaluate_command_surface(
            "shell_execute", surface, rules).effect == "deny", command
        resources = command_surface_resources(surface)
        assert evaluate("shell_execute", resources, rules=rules) == "deny"

    # 同一资源 deny > allow
    assert evaluate("file_read", [Resource("fs", "/tmp/a")],
                    rules=(Rule("*", Resource("fs", "/tmp/*"), "allow"),
                           Rule("*", Resource("fs", "/tmp/*"), "deny"))) == "deny"
    # 全部资源 allow（不同资源各自 allow）
    assert evaluate("file_read", [Resource("fs", "a"), Resource("fs", "b")],
                    rules=(Rule("*", Resource("fs", "*"), "allow"),)) == "allow"
    # 未命中
    assert evaluate("file_read", [Resource("fs", "a")], rules=()) is None

    # 路径归一化：危险设备 deny；安全目标不生成 fs 资源
    for target in ("/dev/md0", "/dev/loop0", "/dev/mapper/vg-root",
                   "/dev/dm-0", "/dev/disk/by-id/x", "/dev/mem",
                   "/dev/kmem", "/dev/kmsg", "/dev/port"):
        assert is_dangerous_device_path(target), target
    for target in ("//dev/sda", "/tmp/../dev/sda", "/dev/shm/../sda",
                   "/dev/fd/../../dev/sda"):
        assert is_dangerous_device_path(target), target
        assert normalize_fs_path(target) == "/dev/sda", target
        surface = parse_command_surface(f"echo hi > {target}")
        assert evaluate_command_surface(
            "shell_execute", surface, DEFAULT_PERMISSION_RULES).effect == "deny", target
    for target in ("/dev/null", "/dev/shm/x", "/dev/fd/2"):
        assert not is_dangerous_device_path(target), target
        surface = parse_command_surface(f"echo hi > {target}")
        assert not any(r.kind == "fs" for r in command_surface_resources(surface))
        assert evaluate_command_surface(
            "shell_execute", surface, DEFAULT_PERMISSION_RULES).effect != "deny", target

    # file_write 的 fs 资源也命中默认 pack（经编排 checker）
    with tempfile.TemporaryDirectory(prefix="perm_file_dev_") as d:
        c = make_checker(d, include_user=False, require_approval=False)
        assert c("file_write", [
            Resource("tool", "file_write"), Resource("fs", "/dev/sda")])[0] == "deny"
        assert c("file_write", [
            Resource("tool", "file_write"), Resource("fs", "/dev/null")])[0] == "allow"
    print("✅ 资源级矩阵 + 路径归一化 + 安全目标 + file_write")


def test_redirect_target_canonical_contract_across_shells():
    """F4.2：redirect target 唯一 canonical；单/双/无引号跨 shell 同语义。"""
    from deeparche.core.command_surface import Redirect

    for shell in ("posix", "pwsh"):
        for quotes in ("", "'", '"'):
            target = f"{quotes}/dev/sda{quotes}"
            surface = parse_command_surface(f"echo hi > {target}", shell)
            reds = [r.target for seg in surface.segments for r in seg.redirects]
            assert reds == ["/dev/sda"], (shell, target, reds)
            resources = command_surface_resources(surface)
            assert Resource("fs", "/dev/sda") in resources, (shell, target, resources)
            assert evaluate_command_surface(
                "shell_execute", surface, DEFAULT_PERMISSION_RULES).effect == "deny", (
                    shell, target)

            null = f"echo hi > {quotes}/dev/null{quotes}"
            surface_null = parse_command_surface(null, shell)
            null_resources = command_surface_resources(surface_null)
            assert not any(r.kind == "fs" for r in null_resources), (
                shell, quotes, null_resources)
            assert evaluate_command_surface(
                "shell_execute", surface_null,
                DEFAULT_PERMISSION_RULES).effect != "deny"

            spaced_value = "/tmp/my file" if quotes else "/tmp/myfile"
            spaced = f"echo hi > {quotes}{spaced_value}{quotes}"
            surface_space = parse_command_surface(spaced, shell)
            spaced_targets = [r.target for seg in surface_space.segments
                              for r in seg.redirects]
            assert spaced_targets == [spaced_value], (
                shell, quotes, spaced_targets)

    # 契约违反必须 fail-visible，而不是让安全匹配静默变 none。
    try:
        Redirect("'/dev/sda'")
        raise AssertionError("Redirect 外层引号必须拒绝")
    except ValueError as exc:
        assert "必须已去外层引号" in str(exc), exc
    print("✅ redirect target canonical：单/双/无引号跨 shell 一致 + 契约校验")


def test_unmatched_and_unobservable_approval():
    """未命中：approval true ask / false allow；unobservable 默认 continue。"""
    with tempfile.TemporaryDirectory(prefix="perm_unknown_") as d:
        on = make_checker(d, include_user=False, require_approval=True)
        off = make_checker(d, include_user=False, require_approval=False)
        res = [Resource("fs", str(Path(d) / "unknown.txt"))]
        assert on("file_write", res)[0] == "ask"
        assert off("file_write", res)[0] == "allow"
        bad = "echo 'unterminated"
        # 默认 unobservable=continue：不特例 deny，走正常未命中链
        assert on("shell_execute", [Resource("cmd", bad)])[0] == "ask"
        assert off("shell_execute", [Resource("cmd", bad)])[0] == "allow"
        allow = Rule("file_write", Resource("fs", "**"), "allow")
        on2 = make_checker(d, include_user=False, require_approval=True,
                           extra_rules=[allow])
        assert on2("file_write", [Resource("tool", "file_write"), res[0]])[0] == "allow"
    print("✅ 未命中/unobservable continue 的审批矩阵 + tool 资源中性")


def test_unobservable_policy_and_parser_corpus():
    """F19：unobservable 三态；观察状态 + 片段/raw corpus。"""
    with tempfile.TemporaryDirectory(prefix="perm_unobservable_") as d:
        bad = "echo 'unterminated"
        write_config(d, "permissions.toml",
                     '[approval]\nenabled = false\n'
                     '[permissions]\nunobservable = "continue"\n')
        off = make_checker(d, include_user=False, require_approval=False)
        on = make_checker(d, include_user=False, require_approval=True)
        assert off("shell_execute", [Resource("cmd", bad)])[0] == "allow"
        assert on("shell_execute", [Resource("cmd", bad)])[0] == "ask"

        write_config(d, "permissions.toml",
                     '[permissions]\nunobservable = "approval"\n')
        off2 = make_checker(d, include_user=False, require_approval=False)
        on2 = make_checker(d, include_user=False, require_approval=True)
        assert off2("shell_execute", [Resource("cmd", bad)])[0] == "deny"
        assert on2("shell_execute", [Resource("cmd", bad)])[0] == "ask"

        write_config(d, "permissions.toml",
                     '[permissions]\nunobservable = "deny"\n')
        off3 = make_checker(d, include_user=False, require_approval=False)
        on3 = make_checker(d, include_user=False, require_approval=True)
        assert off3("shell_execute", [Resource("cmd", bad)])[0] == "deny"
        assert on3("shell_execute", [Resource("cmd", bad)])[0] == "deny"

        write_config(d, "permissions.toml",
                     '[permissions]\nunobservable = "ask"\n')
        try:
            build_rules(d, include_user=False)
            raise AssertionError("unobservable=ask 必须拒绝")
        except ValueError as exc:
            assert "unobservable" in str(exc), exc

        # visible deny 在 partial 下仍优先
        rules = (Rule("*", Resource("cmd", "rm*"), "deny"),)
        partial = parse_command_surface("rm -rf /tmp/x >")
        assert partial.observation.status == "partial", partial
        assert evaluate_command_surface("shell_execute", partial, rules).effect == "deny"

        # wrapper payload：普通 argv complete；encoded/file opaque；nested 独立观察
        assert parse_command_surface("pwsh --version", "pwsh").observation.status == "complete"
        assert parse_command_surface("pwsh --help", "pwsh").observation.status == "complete"
        assert parse_command_surface("pwsh -NoProfile", "pwsh").observation.status == "complete"
        nested = parse_command_surface('pwsh -Command "rm -rf /tmp/x"', 'pwsh')
        assert nested.observation.status == "complete"
        assert any(seg.nested for seg in nested.segments)
        assert parse_command_surface("pwsh -EncodedCommand x", "pwsh").observation.status == "opaque"
        assert parse_command_surface("pwsh -File a.ps1", "pwsh").observation.status == "opaque"
        assert parse_command_surface("bash -c 'echo hi'").observation.status == "complete"
        assert parse_command_surface("cmd /c echo hi", "cmd").observation.status == "complete"

        # 观察状态：未知 native flag 仍是 complete；wrapper 外层 complete +
        # nested partial -> partial；complete+failed -> mixed
        assert parse_command_surface("pwsh -NoSuchFlag --version", "pwsh").observation.status == "complete"
        nested_partial = parse_command_surface('pwsh -Command "Get-ChildItem |"', "pwsh")
        assert nested_partial.observation.status == "partial", nested_partial
        complete_failed = parse_command_surface("echo hi; pwsh -Command", "pwsh")
        assert complete_failed.observation.status == "mixed", complete_failed

        # 观察状态：failed 无片段；partial 有片段/raw；mixed；dynamic
        failed = parse_command_surface("echo '")
        assert failed.observation.status == "failed" and not failed.fragments
        assert failed.raw == "echo '"
        assert partial.fragments and partial.raw == "rm -rf /tmp/x >"
        mixed = parse_command_surface("echo hi; pwsh -EncodedCommand x", "pwsh")
        assert mixed.observation.status == "mixed" and mixed.opaque_payloads
        dynamic = parse_command_surface('eval "$x"')
        assert dynamic.observation.status == "dynamic"

        # grammar comma corpus：complete
        corpus = ("Get-ChildItem | Select-Object Name,Mode",
                  "Select-Object Name,Mode",
                  "Get-ChildItem | Select-Object -Property Name,Mode")
        for command in corpus:
            assert parse_command_surface(command, "pwsh").observation.status == "complete", command
        assert parse_command_surface("Select-Object 'Name','Mode'", "pwsh").observation.status == "complete"

        # raw 始终参与决策：failed 无片段时仍可按 raw 命中 visible deny
        raw_rules = (Rule("*", Resource("cmd", "echo*"), "deny"),)
        assert evaluate_command_surface(
            "shell_execute", parse_command_surface("echo '"), raw_rules
        ).effect == "deny"
        # raw 与片段去重
        dedup = command_surface_resources(partial)
        assert len(dedup) == len({(r.kind, r.pattern) for r in dedup})

        # parser 不可用 -> unavailable + raw（不偷偷回退 scanner）
        from unittest.mock import patch
        from deeparche.builtin.command_surface import CommandParserUnavailable
        with patch("deeparche.builtin.command_surface._parse",
                   side_effect=CommandParserUnavailable("模拟不可用")):
            unavailable = parse_command_surface("echo hi")
        assert unavailable.observation.status == "unavailable"
        assert unavailable.raw == "echo hi"

        # parser 直接结果只能是 unobservable，不是 ask
        assert evaluate_command_surface(
            "shell_execute", parse_command_surface("echo '"), rules).effect == "unobservable"
    print("✅ unobservable 三态 + corpus/observation/raw/opaque 矩阵")


def test_tool_boundary_has_no_unobservable_policy():
    """F19：shell/process 不再持第二份 unobservable 策略，只执行 visible deny。"""
    from types import SimpleNamespace
    from unittest.mock import patch
    from deeparche.core.tools import ToolRegistry
    from deeparche.builtin.shell_tool import register_shell_tool
    from deeparche.builtin.process_tool import register_process_tools

    fake_result = SimpleNamespace(
        cancelled=False, output_exceeded=False, timed_out=False,
        exit_code=0, stdout="ok", stderr="", encoding_fallback=False,
        descendants_terminated=0, ownership=None)
    class FakeBg:
        def snapshot(self):
            return {"id": "p", "status": "running", "pid": 1,
                    "duration_s": 0, "log_path": "log"}
    class FakeProcRegistry:
        def start(self, args, **kwargs):
            return FakeBg()

    with tempfile.TemporaryDirectory(prefix="perm_tool_policy_") as d:
        shell = ToolRegistry()
        register_shell_tool(shell, d, permission_rules=())
        with patch("deeparche.builtin.shell_tool.shell_command_args",
                   return_value=["fake-shell"]),              patch("deeparche.core.process.ProcessSupervisor.run_foreground",
                   return_value=fake_result):
            normal_out = str(shell.execute("shell_execute",
                                           {"command": "echo 'unterminated"}))
        assert "命令无法安全确认" not in normal_out
        assert "拒绝执行危险命令" not in normal_out, normal_out

        proc = ToolRegistry()
        register_process_tools(proc, d, permission_rules=())
        with patch("deeparche.builtin.process_tool.shell_command_args",
                   return_value=["fake-proc"]),              patch("deeparche.builtin.process_tool.get_process_registry",
                   return_value=FakeProcRegistry()):
            proc_out = str(proc.execute("process_start",
                                        {"command": "echo 'unterminated"}))
        assert "命令无法安全确认" not in proc_out
        assert "拒绝执行危险命令" not in proc_out, proc_out
    print("✅ 工具边界不持 unobservable 第二策略（visible deny 仍由规则执行）")


def test_original_command_not_rewritten():
    """授权只分析副本；shell 执行入口收到原始 command。"""
    from types import SimpleNamespace
    from unittest.mock import patch
    from deeparche.core.tools import ToolRegistry
    from deeparche.builtin.shell_tool import register_shell_tool

    from deeparche.builtin import process_tool

    marker = "echo   MARKER  \"  spaces  \""
    captured: list[str] = []
    fake_result = SimpleNamespace(
        cancelled=False, output_exceeded=False, timed_out=False,
        exit_code=0, stdout="ok", stderr="", encoding_fallback=False,
        descendants_terminated=0, ownership=None)
    class FakeBg:
        def snapshot(self):
            return {"id": "p", "status": "running", "pid": 1,
                    "duration_s": 0, "log_path": "log"}
    class FakeProcRegistry:
        def start(self, args, **kwargs):
            captured.append(args)
            return FakeBg()
    with tempfile.TemporaryDirectory(prefix="perm_marker_") as d:
        reg = ToolRegistry()
        register_shell_tool(reg, d, permission_rules=())
        with patch("deeparche.builtin.shell_tool.shell_command_args",
                   side_effect=lambda command, *a, **k: (
                       captured.append(command) or ["fake-shell"])), \
             patch("deeparche.core.process.ProcessSupervisor.run_foreground",
                   return_value=fake_result):
            out = reg.execute("shell_execute", {"command": marker})
        assert captured[0] == marker, captured
        assert "ok" in str(out), out
        captured.clear()
        from deeparche.builtin.process_tool import register_process_tools
        proc = ToolRegistry()
        register_process_tools(proc, d, permission_rules=())
        with patch("deeparche.builtin.process_tool.shell_command_args",
                   side_effect=lambda command, *a, **k: (
                       captured.append(command) or ["fake-proc"])), \
             patch("deeparche.builtin.process_tool.get_process_registry",
                   return_value=FakeProcRegistry()):
            out2 = proc.execute("process_start", {"command": marker})
    assert captured[0] == marker and captured[1] == ["fake-proc"], captured
    assert "process started" in str(out2), out2
    print("✅ 原始 command 未被授权分析改写（shell/process）")


def test_relative_device_paths_by_workdir():
    """OUT-000332：相对 redirect 按 work_dir 归一；无 base fail-visible。"""
    base = "/tmp"
    rel_danger = ("../../dev/sda", "../dev/sda",
                  "a/../../dev/sda", "./../../dev/sda")
    for target in rel_danger:
        surface = parse_command_surface(f"echo hi > {target}")
        assert normalize_fs_path(target, base_dir=base) == "/dev/sda", target
        resources = command_surface_resources(surface, base_dir=base)
        assert Resource("fs", "/dev/sda") in resources, (target, resources)
        assert evaluate_command_surface(
            "shell_execute", surface, DEFAULT_PERMISSION_RULES,
            base_dir=base).effect == "deny", target

    # 安全目标仍不生成 fs resource
    safe_surface = parse_command_surface("echo hi > /dev/null")
    assert not any(r.kind == "fs" for r in
                   command_surface_resources(safe_surface, base_dir=base))
    assert evaluate_command_surface(
        "shell_execute", safe_surface, DEFAULT_PERMISSION_RULES,
        base_dir=base).effect != "deny"

    # 无 base 的相对路径必须 ask，不得静默 allow
    rel_surface = parse_command_surface("echo hi > ../../dev/sda")
    try:
        command_surface_resources(rel_surface)
        raise AssertionError("无 base 的相对路径应抛出 FsPathUnresolved")
    except FsPathUnresolved:
        pass
    try:
        normalize_fs_path("../../dev/sda")
        raise AssertionError("无 base 的相对路径应抛出 FsPathUnresolved")
    except FsPathUnresolved:
        pass
    assert evaluate_command_surface(
        "shell_execute", rel_surface, DEFAULT_PERMISSION_RULES).effect == "unobservable"

    # Windows base：绝对 /dev 保留；相对路径保留盘符且不丢父级语义
    assert normalize_fs_path("/dev/sda", base_dir="C:\\work") == "/dev/sda"
    assert is_dangerous_device_path("/dev/sda", base_dir="C:\\work")
    assert normalize_fs_path("../../dev/sda", base_dir="E:/tmp") == "E:/dev/sda"

    # file_write 的相对 fs 也按 work_dir 归一
    c = make_checker(base, include_user=False, require_approval=False)
    assert c("file_write", [Resource("fs", "../../dev/sda")])[0] == "deny"

    # shell/process/approval 使用同一 base_dir
    from deeparche.core.tools import ToolRegistry
    from deeparche.builtin.shell_tool import register_shell_tool
    from deeparche.builtin.process_tool import register_process_tools
    shell = ToolRegistry()
    register_shell_tool(shell, base, permission_rules=DEFAULT_PERMISSION_RULES)
    # process 的授权基准是解析后的实际 cwd；Windows 上 /tmp 会落到盘符路径，
    # 用 fake evaluator 直接断言传入的 base_dir（再由 test_process_tools 验证
    # target 与 Registry.start 的同一性）。
    from types import SimpleNamespace
    from unittest.mock import patch
    target = str(Path(base).resolve())
    seen_bases: list[str | None] = []
    def fake_process_eval(action, command, shell, rules, *, base_dir=None):
        seen_bases.append(base_dir)
        return SimpleNamespace(effect="deny", reason="target base")
    proc = ToolRegistry()
    register_process_tools(proc, base, permission_rules=())
    cmd = "echo hi > ../../dev/sda"
    assert "拒绝执行危险命令" in str(shell.execute(
        "shell_execute", {"command": cmd}))
    with patch("deeparche.builtin.process_tool.evaluate_command_surface",
               side_effect=fake_process_eval):
        assert "拒绝执行危险命令" in str(proc.execute(
            "process_start", {"command": cmd}))
    assert seen_bases == [target], seen_bases
    assert c("shell_execute", [Resource("cmd", cmd)])[0] == "deny"
    assert c("process_start", [Resource("cmd", cmd)])[0] == "deny"
    print("✅ 相对设备路径：work_dir 归一 / 无 base ask / 四面一致")


def test_four_faces_same_rules():
    from deeparche.core.tools import ToolRegistry
    from deeparche.builtin.shell_tool import register_shell_tool
    from deeparche.builtin.process_tool import register_process_tools
    with tempfile.TemporaryDirectory(prefix="perm_faces_") as d:
        # 默认 pack：dangerous device redirect；用户规则：rm
        _perms(d, '[permissions]\nrules = [\n'
                   ' { action="*", resource="cmd:rm*", effect="deny" },\n'
                   ' { action="shell_execute", resource="cmd:git status*", effect="allow" },\n]\n')
        rules = build_rules(d, include_user=False)["rules"]
        c = make_checker(d, include_user=False)
        for cmd in ("git status > /dev/sda",
                    "git status; echo > /dev/nvme0n1",
                    "echo hi | cat > /dev/sda",
                    "sudo --user root rm -rf /tmp/x"):
            surface = parse_command_surface(cmd)
            assert evaluate_command_surface("shell_execute", surface, rules).effect == "deny"
            assert c("shell_execute", [Resource("cmd", cmd)])[0] == "deny"
            assert c("process_start", [Resource("cmd", cmd)])[0] == "deny"
            shell = ToolRegistry(); register_shell_tool(shell, d, permission_rules=rules)
            proc = ToolRegistry(); register_process_tools(proc, d, permission_rules=rules)
            assert "拒绝执行危险命令" in str(shell.execute("shell_execute", {"command": cmd}))
            assert "拒绝执行危险命令" in str(proc.execute("process_start", {"command": cmd}))
    print("✅ 四面一致：policy / shell / process / approval")


if __name__ == "__main__":
    tests = [
        test_evaluator_resource_priority_and_resources,
        test_rules_mode_and_default_pack,
        test_make_checker_single_evaluator,
        test_command_adapter_and_tools,
        test_default_device_pack_and_safe_targets,
        test_resource_matrix_and_paths,
        test_redirect_target_canonical_contract_across_shells,
        test_unmatched_and_unobservable_approval,
        test_unobservable_policy_and_parser_corpus,
        test_tool_boundary_has_no_unobservable_policy,
        test_original_command_not_rewritten,
        test_relative_device_paths_by_workdir,
        test_four_faces_same_rules,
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
        print(f"\n权限测试: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print("\n权限单一规则模型测试全部通过 ✅")
