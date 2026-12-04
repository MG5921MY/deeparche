#!/usr/bin/env python3
"""F11 命令契约：CommandSpec/Grammar 校验 + CommandResult + --exec 退出码。

覆盖（OUT-000450）：
1. unknown_subcommand / unexpected_argument / missing_value / invalid_choice
   由唯一 grammar 解析产生，不进入 handler；
2. 所有已注册命令都有 grammar（单一规格，不保留第二套 parser）；
3. CommandResult 适配：handler 的 err 输出 = user_error，异常 = internal_error；
4. --exec 批处理（实际 CLI）由 test_cli_config_workspace 覆盖。

运行：python tests/test_command_contract.py
"""

from __future__ import annotations

import os
import sys

code_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, code_dir)
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

from deeparche.core.command_grammar import CommandResult, G  # noqa: E402
from deeparche.core.tools import CommandDef, ToolRegistry  # noqa: E402
from deeparche.product.api.commands import register_commands  # noqa: E402
from deeparche.product.orch.actions.base import CommandContext  # noqa: E402
from deeparche.product.orch.command_audit import run_command  # noqa: E402
from deeparche.product.api.commands import dispatch_command  # noqa: E402


class _AuditSink:
    """最小审计 sink：只证命令分发可落事件，不读盘。"""

    def append_control(self, *_args, **_kwargs) -> None:
        return None


def _ctx(reg: ToolRegistry):
    out: list[tuple[str, str]] = []
    ctx = CommandContext(master_tools=reg, context=_AuditSink())
    ctx.emit = lambda text, level="info": out.append((str(level), str(text)))
    return ctx, out


def _registry() -> ToolRegistry:
    reg = ToolRegistry()
    register_commands(reg)
    return reg


def _run(reg: ToolRegistry, text: str):
    spec = reg.find_command(text)
    assert spec is not None, text
    ctx, out = _ctx(reg)
    result = run_command(ctx, spec, text[len(spec.name):].strip())
    return result, out


def test_grammar_structural_errors_are_typed():
    reg = _registry()
    cases = {
        "/config --file": ("user_error", "missing_value"),
        "/pending --ids extra": ("user_error", "unexpected_argument"),
        "/sessions bogus": ("user_error", "unknown_subcommand"),
        "/approval mode ghost": ("user_error", "invalid_choice"),
    }
    for text, (status, code) in cases.items():
        result, out = _run(reg, text)
        assert (result.status, result.code) == (status, code), (text, result)
        assert any(level in ("err", "error") for level, _text in out), (text, out)
    print("✅ grammar typed errors：missing_value/unexpected_argument/"
          "unknown_subcommand/invalid_choice")


def test_feishu_nested_commands_pass_run_command():
    """P0：/feishu 三级子命令必须经 run_command/grammar 进入 handler。"""
    from deeparche.scripts.check_command_completion import build_command_registry
    from deeparche.tests._test_bootstrap import scratch_path

    wd = scratch_path("f24a_feishu_")
    reg, _notes = build_command_registry(wd)
    spec = reg.find_command("/feishu")
    assert spec is not None

    # 测试只替换真正被 handler 使用的 pack 全局（禁止真实网络）；
    # 不导入/改造 pack 源码，也不改写示例。
    globals_ = spec.handler.__globals__
    old_discover = globals_["_cmd_targets_discover"]
    old_test = globals_["_cmd_targets_test"]
    globals_["_cmd_targets_discover"] = lambda _cfg: "DISCOVER_OK"
    globals_["_cmd_targets_test"] = lambda _cfg, name: f"TEST_OK {name}"
    try:
        cases = {
            "targets list": "enabled target",
            "targets discover": "DISCOVER_OK",
            "targets test team": "TEST_OK team",
            "pair status": "无配对",
            "pair cancel": "无配对",
            "pair team chat --no-default": "配对已开始",
        }
        for arg, needle in cases.items():
            ctx, out = _ctx(reg)
            result = run_command(ctx, spec, arg)
            text = "\n".join(t for _lvl, t in out)
            assert result.ok, (arg, result, text)
            assert needle in text, (arg, result, text)
        # 参数缺失仍在 parse 阶段 typed error，不进入 handler。
        ctx, _out = _ctx(reg)
        bad = run_command(ctx, spec, "pair")
        assert (bad.status, bad.code) == ("user_error", "missing_value"), bad
        print("✅ F24A：/feishu targets list|discover|test + pair status|cancel "
              "经 run_command；缺参仍 typed error")
    finally:
        globals_["_cmd_targets_discover"] = old_discover
        globals_["_cmd_targets_test"] = old_test


def test_all_registered_commands_have_one_grammar():
    reg = _registry()
    missing = [name for name in reg.command_names()
               if reg.find_command(name) is None
               or reg.find_command(name).grammar is None]
    assert not missing, f"命令缺少唯一 grammar：{missing}"
    # 空参数是否合法由命令语义决定；这里只锁“规格存在且可解析”。
    for name in reg.command_names():
        spec = reg.find_command(name)
        assert spec.grammar is not None
    print(f"✅ 全部 {len(reg.command_names())} 个命令名共用 grammar，无第二套解析")


def test_handler_errors_adapt_to_result_without_string_prefix():
    reg = ToolRegistry()

    def _emit_error(ctx, _arg):
        ctx.emit("语义错误", "err")
        return CommandResult.user_error("semantic", "语义错误")

    def _emit_but_ok(ctx, _arg):
        ctx.emit("只是警告", "err")
        return CommandResult.ok_result()

    def _silent_user_error(_ctx, _arg):
        return CommandResult.user_error("silent", "")

    def _none_result(ctx, _arg):
        ctx.emit("看起来像错误", "err")
        return None

    def _boom(_ctx, _arg):
        raise RuntimeError("boom")

    reg.add_command(CommandDef("/emit-error", "测试：handler 自身报错",
                               _emit_error, grammar=G()))
    reg.add_command(CommandDef("/emit-ok", "测试：err 展示但业务成功",
                               _emit_but_ok, grammar=G()))
    reg.add_command(CommandDef("/silent-error", "测试：无 err 的用户错误",
                               _silent_user_error, grammar=G()))
    reg.add_command(CommandDef("/none-result", "测试：未返回 Result",
                               _none_result, grammar=G()))
    reg.add_command(CommandDef("/boom", "测试：异常", _boom, grammar=G()))

    result, _out = _run(reg, "/emit-error")
    assert (result.status, result.exit_code) == ("user_error", 2), result
    result_ok, _out_ok = _run(reg, "/emit-ok")
    assert (result_ok.status, result_ok.exit_code) == ("ok", 0), result_ok
    result_silent, _out_silent = _run(reg, "/silent-error")
    assert (result_silent.status, result_silent.exit_code) == ("user_error", 2),         result_silent
    result_none, _out_none = _run(reg, "/none-result")
    assert result_none.status == "internal_error", result_none
    result2, out2 = _run(reg, "/boom")
    assert result2.status == "internal_error", result2
    assert result2.exit_code == 1, result2
    assert any("命令执行失败" in text for _level, text in out2), out2
    print("✅ handler Result 是唯一状态；None 不再按 emit 推断；emit err + ok 仍 ok")


def test_mcp_grammar_rejects_extra_and_missing_restart_name():
    from deeparche.builtin.mcp import register_mcp_tools

    class FakeMgr:
        def list_servers(self):
            return [{"name": "playwright", "tools": 1,
                     "tool_names": ["navigate"]}]

        def restart(self, name):
            return []

    reg = ToolRegistry()
    register_mcp_tools(reg, FakeMgr())
    for text, code in (("/mcp list extra", "unexpected_argument"),
                       ("/mcp restart", "missing_value")):
        result, _out = _run(reg, text)
        assert (result.status, result.code) == ("user_error", code), (text, result)
    print("✅ mcp list extra / restart 缺名称由 grammar 拦截")


def test_leading_whitespace_and_help_scopes():
    """F17A-06/09：前导空白切片保持参数；/help 详情标明子命令归属。"""
    from deeparche.product.orch.actions.base import cmd_help
    from deeparche.product.cli.commands import LOCAL_COMMANDS

    reg = _registry()
    ctx, out = _ctx(reg)
    ctx.local_commands = LOCAL_COMMANDS
    spec = reg.find_command("/help")
    result = dispatch_command(ctx, spec, "   /help")
    assert result.ok, result
    assert any("命令" in text for _lvl, text in out), out

    ctx, out = _ctx(reg)
    ctx.local_commands = LOCAL_COMMANDS
    result = cmd_help(ctx, "/config")
    text = "\n".join(t for _lvl, t in out)
    assert result.ok and "backups · --ids" in text, text
    assert "list ·" in text and "show ·" in text, text
    print("✅ F17A-06/09：前导空白 dispatch + help 子命令归属")


def test_reload_single_source_contract():
    """F17A-03：/reload 当前单源；多源在 grammar/handler 都拒绝。"""
    from deeparche.scripts.check_command_completion import build_command_registry
    from deeparche.tests._test_bootstrap import scratch_path

    reg, _notes = build_command_registry(scratch_path("f24c_reload_"))
    spec = reg.find_command("/reload")
    assert spec is not None

    class _Report:
        def __init__(self, names):
            self.names = names

        def summary(self):
            return f"names={self.names}"

    class _Mgr:
        def reload(self, names):
            return _Report(names)

    ctx, out = _ctx(reg)
    ctx.components = type("C", (), {"hot_reload_manager": _Mgr()})()
    result = run_command(ctx, spec, "tools")
    assert result.ok and any("names=['tools']" in t for _l, t in out), out
    ctx, _out = _ctx(reg)
    result = run_command(ctx, spec, "tools mcp")
    assert (result.status, result.code) == (
        "user_error", "unexpected_argument"), result
    # 旧 source 名 fail-visible（grammar typed error——不静默交给 manager 跳过）
    ctx, _out = _ctx(reg)
    result = run_command(ctx, spec, "skills")
    assert (result.status, result.code) == (
        "user_error", "invalid_choice"), result
    print("✅ F17A-03：/reload 单源；多源/旧 source 名 visible reject")


def test_architecture_local_commands_match_local_specs():
    """F26C：ARCHITECTURE 本地命令清单与 LOCAL_SPECS 单源一致。"""
    from pathlib import Path
    from deeparche.product.cli.commands import LOCAL_SPECS
    arch = (Path(code_dir) / "deeparche" / "ARCHITECTURE.md").read_text(
        encoding="utf-8")
    expected = "展示本地命令（cli）：" + " ".join(sorted(LOCAL_SPECS))
    assert expected in arch, expected
    print("✅ F26C：ARCHITECTURE 本地命令 = LOCAL_SPECS 单源")


def test_result_shape():
    assert CommandResult.ok_result().exit_code == 0
    assert CommandResult.user_error("x", "x").exit_code == 2
    assert CommandResult.unknown_command("x").exit_code == 2
    assert CommandResult.internal_error("x", "x").exit_code == 1


def main() -> int:
    tests = [
        test_grammar_structural_errors_are_typed,
        test_all_registered_commands_have_one_grammar,
        test_handler_errors_adapt_to_result_without_string_prefix,
        test_mcp_grammar_rejects_extra_and_missing_restart_name,
        test_feishu_nested_commands_pass_run_command,
        test_leading_whitespace_and_help_scopes,
        test_reload_single_source_contract,
        test_architecture_local_commands_match_local_specs,
        test_result_shape,
    ]
    for test in tests:
        test()
    print(f"✅ test_command_contract: {len(tests)}/{len(tests)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
