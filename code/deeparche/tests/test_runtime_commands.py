#!/usr/bin/env python3
"""`/sandbox` 与 `/cancel` 命令测试（2026-10-02 —— 命令面收尾 · 矩阵补缺）。

覆盖（OUT-000240 三级语义）：
1. `/sandbox` / `/sandbox status` ⇒ requested/effective/来源/写回目标/降级；
2. `/sandbox mode <非法>` ⇒ 可见错误（列出可用）；
3. `/sandbox mode <模式>` 有钩子 ⇒ 配置写回 + 回读 + 钩子被调 + ctx 同步；
4. 配置写失败 ⇒ **不切换**（不假装成功）；
5. 无钩子 ⇒ **可见拒绝**（不写配置、不假装已切换）；
6. 直接 `/sandbox <模式>` 旧路径 ⇒ 可见用法错误（三级结构唯一）；
7. runner 为 None ⇒ 回执含直连告警（诚实边界）；
8. auto 的 requested/effective 区分可见；
9. `/cancel` 有/无 loop；
10. 注册表接线（args_sources/help 含 status/mode/5 模式 + approval presenter）。

运行：python tests/test_runtime_commands.py
"""

import sys
from pathlib import Path
from unittest import mock

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.core.sandbox import SANDBOX_MODES
from deeparche.core.tools import ToolRegistry
from deeparche.product.api.commands import register_commands
from deeparche.product.orch.actions.base import CommandContext
from deeparche.product.orch.actions.runtime import cmd_cancel, cmd_sandbox
from deeparche.product.orch.config_manager import ConfigManager
from deeparche.tests._test_bootstrap import scratch_path, setup_stdout  # noqa: F401

_SENTINEL = object()


class _SubprocessRunner:
    """仅提供 `status` 需要的类型名（不真实执行）。"""


class _DockerRunner:
    """模拟 Docker 不可用：构造成功但内部降级到进程级。"""

    _degraded = True
    _fallback = _SubprocessRunner()


def _work_dir(seed_mode: str | None = "auto") -> str:
    wd = scratch_path("sandbox_cmd_")
    cfg = Path(wd) / ".deeparche"
    cfg.mkdir(parents=True, exist_ok=True)
    body = ("[sandbox]\n" if seed_mode is None
            else f'[sandbox]\nmode = "{seed_mode}"\n')
    (cfg / "deeparche.toml").write_text(body, encoding="utf-8")
    return wd


def _ctx(*, with_rebind=True, with_loop=True, runner_name="SubprocessSandbox",
         runner_obj=_SENTINEL, view=_SENTINEL, seed_mode="auto"):
    out: list[tuple[str, str]] = []
    calls: list[str] = []
    wd = _work_dir(seed_mode)
    ctx = CommandContext(work_dir=wd)
    ctx.emit = lambda text, level="info": out.append((level, text))
    ctx.sandbox_mode = "auto"
    ctx.sandbox_source = "[sandbox].mode"
    ctx.toml_config = {"sandbox": ({"mode": "auto"} if seed_mode is None
                                   else {"mode": seed_mode})}
    if with_rebind:
        def _rebind(mode: str) -> dict:
            calls.append(mode)
            res = {"ok": True, "mode": mode, "runner": runner_name}
            if runner_obj is not _SENTINEL:
                res["runner_object"] = runner_obj
            if view is not _SENTINEL:
                res["view"] = view
            return res
        ctx.rebind_sandbox = _rebind
    if with_loop:
        cancels: list[int] = []

        class _Loop:
            tools = None

            def cancel(self) -> None:
                cancels.append(1)

        ctx.loop = _Loop()
        return ctx, out, calls, cancels, wd
    return ctx, out, calls, [], wd


def _text(out) -> str:
    return "\n".join(t for _, t in out)


def _config_mode(wd: str) -> str:
    return str(ConfigManager(Path(wd) / ".deeparche" / "deeparche.toml")
               .get("sandbox.mode", ""))


def test_show_status_and_invalid_mode():
    ctx, out, _, _, _ = _ctx()
    cmd_sandbox(ctx, "")
    text = _text(out)
    for needle in ("requested=auto", "effective=", "模式来源", "配置写回目标",
                   "降级原因"):
        assert needle in text, text
    out.clear()
    cmd_sandbox(ctx, "status")
    assert "requested=auto" in _text(out), out
    out.clear()
    cmd_sandbox(ctx, "nope")
    assert "未知子命令" in _text(out) and "status" in _text(out), out
    out.clear()
    cmd_sandbox(ctx, "mode nope")
    assert "未知沙箱模式" in _text(out), out
    out.clear()
    cmd_sandbox(ctx, "mode")
    assert "用法" in _text(out), out
    print("✅ /sandbox：status 字段完整 + 非法子命令/非法模式/缺参可见错误")


def test_switch_with_hook_writes_config_and_switches():
    runner = _SubprocessRunner()
    ctx, out, calls, _, wd = _ctx(runner_name="SubprocessSandbox",
                                  runner_obj=runner)
    cmd_sandbox(ctx, "mode docker")
    text = _text(out)
    assert calls == ["docker"], calls
    assert ctx.sandbox_mode == "docker", ctx.sandbox_mode
    assert ctx.sandbox_runner is runner, "切换后 ctx.sandbox_runner 未同步"
    assert ctx.sandbox_source.startswith("运行期命令"), ctx.sandbox_source
    assert ctx.toml_config["sandbox"]["mode"] == "docker", ctx.toml_config
    assert _config_mode(wd) == "docker", _config_mode(wd)
    assert "已切换沙箱" in text and "已写回" in text, text
    assert "配置备份" in text, text
    print("✅ /sandbox mode：配置写回/回读 + 备份 + 钩子调用 + ctx 同步")


def test_switch_without_hook_visible_refusal_no_config_write():
    ctx, out, calls, _, wd = _ctx(with_rebind=False)
    cmd_sandbox(ctx, "mode docker")
    text = _text(out)
    assert "不支持运行期切换" in text, text
    assert calls == [], calls
    assert ctx.sandbox_mode == "auto", "无钩子不得假装已切换"
    assert _config_mode(wd) == "auto", "无钩子不得写配置（避免只持久化不生效）"
    print("✅ /sandbox：无钩子可见拒绝（不写配置、不静默 no-op）")


def test_config_write_failure_does_not_switch():
    ctx, out, calls, _, wd = _ctx()
    with mock.patch("deeparche.product.orch.config_manager.ConfigManager.set",
                    side_effect=OSError("disk full")):
        cmd_sandbox(ctx, "mode docker")
    text = _text(out)
    assert "未切换" in text and "配置写入失败" in text, text
    assert calls == [], "配置写失败不得调用切换钩子"
    assert ctx.sandbox_mode == "auto", ctx.sandbox_mode
    assert _config_mode(wd) == "auto", _config_mode(wd)
    print("✅ /sandbox mode：配置写失败 ⇒ 不切换（不假装成功）")


def test_readback_mismatch_rolls_back():
    """S1：set 已写入但 verified=False ⇒ 必须回滚 before，不能留新配置。"""
    ctx, out, calls, _, wd = _ctx()
    real_set = ConfigManager.set
    writes: list[str] = []

    def _fake_set(self, key, value):
        res = real_set(self, key, value)
        writes.append(value)
        if len(writes) == 1:
            return {**res, "verified": False, "readback": "mismatch"}
        return res

    with mock.patch.object(ConfigManager, "set", _fake_set):
        cmd_sandbox(ctx, "mode docker")
    text = _text(out)
    assert writes == ["docker", "auto"], writes
    assert calls == [], "回读不一致不得调用 rebind"
    assert "未切换" in text and "配置已回滚" in text, text
    assert "mismatch" in text, text
    assert ctx.sandbox_mode == "auto", ctx.sandbox_mode
    assert ctx.toml_config["sandbox"]["mode"] == "auto", ctx.toml_config
    assert _config_mode(wd) == "auto", _config_mode(wd)
    print("✅ /sandbox mode：verified=False ⇒ 回滚 before + 不切换")


def test_set_exception_after_write_rolls_back():
    """S1：set 写入后抛错 ⇒ 恢复 before（不能假定"抛错=未写入"）。"""
    ctx, out, calls, _, wd = _ctx()
    real_set = ConfigManager.set
    writes: list[str] = []

    def _fake_set(self, key, value):
        res = real_set(self, key, value)
        writes.append(value)
        if len(writes) == 1:
            raise OSError("after-write boom")
        return res

    with mock.patch.object(ConfigManager, "set", _fake_set):
        cmd_sandbox(ctx, "mode docker")
    text = _text(out)
    assert writes == ["docker", "auto"], writes
    assert calls == [], "写失败不得调用 rebind"
    assert "配置已回滚" in text and "after-write boom" in text, text
    assert ctx.sandbox_mode == "auto", ctx.sandbox_mode
    assert _config_mode(wd) == "auto", _config_mode(wd)
    print("✅ /sandbox mode：set 写入后异常 ⇒ 配置回滚 + 不切换")


def test_set_exception_before_write_rolls_back():
    """S1：set 写入前抛错 ⇒ 仍尝试写回 before（可逆事务统一路径）。"""
    ctx, out, calls, _, wd = _ctx()
    real_set = ConfigManager.set
    writes: list[str] = []

    def _fake_set(self, key, value):
        writes.append(value)
        if len(writes) == 1:
            raise OSError("before-write boom")
        return real_set(self, key, value)

    with mock.patch.object(ConfigManager, "set", _fake_set):
        cmd_sandbox(ctx, "mode docker")
    text = _text(out)
    assert writes == ["docker", "auto"], writes
    assert calls == []
    assert "配置已回滚" in text and "before-write boom" in text, text
    assert _config_mode(wd) == "auto", _config_mode(wd)
    print("✅ /sandbox mode：set 写入前异常 ⇒ 写回 before + 不切换")


def test_readback_mismatch_rollback_failure_is_visible():
    """S1：verified=False 且回滚失败 ⇒ 可见“回读不一致 + 回滚失败”。"""
    ctx, out, calls, _, wd = _ctx()
    real_set = ConfigManager.set
    writes: list[str] = []

    def _fake_set(self, key, value):
        writes.append(value)
        if len(writes) == 1:
            res = real_set(self, key, value)
            return {**res, "verified": False, "readback": "mismatch"}
        raise OSError("rollback boom")

    with mock.patch.object(ConfigManager, "set", _fake_set):
        cmd_sandbox(ctx, "mode docker")
    text = _text(out)
    assert "配置回读不一致" in text and "配置回滚失败" in text, text
    assert "rollback boom" in text and "mismatch" in text, text
    assert calls == []
    assert ctx.sandbox_mode == "auto", ctx.sandbox_mode
    assert _config_mode(wd) == "docker", "回滚失败时文件保留新值（如实暴露）"
    print("✅ /sandbox mode：verified=False + 回滚失败可见（不静默）")


def test_rebind_exception_rolls_back_config():
    """S4：rebind 抛错 ⇒ 配置回滚到 before，运行时与 ctx 保持旧模式。"""
    ctx, out, calls, _, wd = _ctx()

    def _boom(mode: str) -> dict:
        calls.append(mode)
        raise RuntimeError("rebind boom")

    ctx.rebind_sandbox = _boom
    cmd_sandbox(ctx, "mode docker")
    text = _text(out)
    assert calls == ["docker"], calls
    assert "未切换" in text and "配置已回滚" in text, text
    assert "rebind boom" in text, "不得吞掉原始异常"
    assert ctx.sandbox_mode == "auto", ctx.sandbox_mode
    assert ctx.toml_config["sandbox"]["mode"] == "auto", ctx.toml_config
    assert _config_mode(wd) == "auto", _config_mode(wd)
    print("✅ /sandbox mode：rebind 异常 ⇒ 配置回滚 + 运行时未切换")


def test_rebind_ok_false_rolls_back_config():
    """S4：ok=False 与异常同路径 ⇒ 配置回滚，不静默保留新值。"""
    ctx, out, calls, _, wd = _ctx()

    def _not_ok(mode: str) -> dict:
        calls.append(mode)
        return {"ok": False, "error": "hook 拒绝"}

    ctx.rebind_sandbox = _not_ok
    cmd_sandbox(ctx, "mode docker")
    text = _text(out)
    assert "配置已回滚" in text and "hook 拒绝" in text, text
    assert ctx.sandbox_mode == "auto", ctx.sandbox_mode
    assert _config_mode(wd) == "auto", _config_mode(wd)
    print("✅ /sandbox mode：ok=False ⇒ 配置回滚（与异常同路径）")


def test_rebind_exception_rolls_back_missing_mode():
    """S4：before 缺失 ⇒ unset（缺失 == 缺失，不留 `mode` 新值）。"""
    ctx, out, _, _, wd = _ctx(seed_mode=None)

    def _boom(mode: str) -> dict:
        raise RuntimeError("boom-missing")

    ctx.rebind_sandbox = _boom
    cmd_sandbox(ctx, "mode docker")
    text = _text(out)
    assert "配置已回滚" in text, text
    assert Path(wd, ".deeparche", "deeparche.toml").read_text(
        encoding="utf-8").strip() == "[sandbox]", "缺失 before 应 unset 回缺失"
    print("✅ /sandbox mode：before 缺失 ⇒ unset 回滚（不是写回 auto）")


def test_rollback_failure_is_visible():
    """S4：回滚本身失败 ⇒ 可见“配置回滚失败”，且不假装运行时已切换。"""
    ctx, out, _, _, _ = _ctx()

    def _boom(mode: str) -> dict:
        raise RuntimeError("rebind boom")

    ctx.rebind_sandbox = _boom
    with mock.patch.object(
            ConfigManager, "set",
            side_effect=[
                {"verified": True, "readback": "docker", "backup": None},
                OSError("rollback disk full"),
            ]):
        cmd_sandbox(ctx, "mode docker")
    text = _text(out)
    assert "配置回滚失败" in text and "rollback disk full" in text, text
    assert "rebind boom" in text, text
    assert ctx.sandbox_mode == "auto", ctx.sandbox_mode
    print("✅ /sandbox mode：配置回滚失败可见（原始异常不丢）")


def test_success_view_is_assigned_to_ctx_and_loop():
    """S3：rebind 返回 view ⇒ ctx.tools 与 loop.tools 指向同一新视图。"""
    view = object()
    ctx, out, _, _, _ = _ctx(view=view)
    old = object()
    ctx.tools = old
    ctx.loop.tools = old
    cmd_sandbox(ctx, "mode docker")
    assert ctx.tools is view, "ctx.tools 未接收新 view（sync 会回退旧视图）"
    assert ctx.loop.tools is view, "loop.tools 未接收新 view"
    print("✅ /sandbox mode：result.view ⇒ ctx.tools / loop.tools 同源")


def test_bare_mode_rejected():
    ctx, out, calls, _, wd = _ctx()
    cmd_sandbox(ctx, "docker")
    text = _text(out)
    assert "未知子命令" in text and "用法" in text, text
    assert calls == [], "旧直接切换路径必须删除"
    assert _config_mode(wd) == "auto", _config_mode(wd)
    print("✅ /sandbox <模式>：旧路径可见拒绝（三级结构唯一）")


def test_switch_none_runner_warns():
    ctx, out, _, _, _ = _ctx(runner_name=None, runner_obj=None)
    cmd_sandbox(ctx, "mode passthrough")
    text = _text(out)
    assert "直连" in text, text
    print("✅ /sandbox：runner 为 None ⇒ 直连告警（诚实边界）")


def test_status_auto_requested_effective_distinction():
    ctx, out, _, _, _ = _ctx()
    ctx.sandbox_runner = _SubprocessRunner()
    cmd_sandbox(ctx, "status")
    text = _text(out)
    assert "requested=auto" in text, text
    assert "effective=_SubprocessRunner" in text, text
    assert "auto 已回落进程级" in text, text
    out.clear()
    cmd_sandbox(ctx, '"status"')
    assert "requested=auto" in _text(out), _text(out)
    print("✅ /sandbox status：auto 的 requested/effective 区分可见；引号统一 tokenizer")


def test_switch_docker_degraded_receipt_uses_effective_runner():
    ctx, out, _, _, _ = _ctx(runner_name="DockerSandbox",
                             runner_obj=_DockerRunner())
    cmd_sandbox(ctx, "mode docker")
    text = _text(out)
    assert "Docker 降级" in text, text
    assert "_SubprocessRunner" in text, text
    assert "Docker 降级" in ctx.sandbox_effective, ctx.sandbox_effective
    print("✅ /sandbox mode：Docker 降级回执报实际执行器（不掩盖降级）")


def test_cancel_maps_to_loop_cancel():
    ctx, out, _, cancels, _ = _ctx()
    cmd_cancel(ctx, "")
    assert cancels == [1], "必须映射既有 loop.cancel()（与 Ctrl+C 同源）"
    assert "中断" in _text(out), out
    print("✅ /cancel：映射既有取消通道（不新造机制）")


def test_cancel_without_loop_visible_error():
    ctx, out, _, _, _ = _ctx(with_loop=False)
    cmd_cancel(ctx, "")
    assert "无进行中" in _text(out) or "未接运行环" in _text(out), out
    print("✅ /cancel：无运行环 ⇒ 可见错误（不静默）")


def test_registry_wiring_and_layer_direction():
    reg = ToolRegistry()
    register_commands(reg)
    spec = reg.find_command("/sandbox")
    assert spec is not None and spec.grammar is not None
    assert spec.grammar.label_source == "sandbox_args", spec.grammar
    assert set(spec.grammar.subcommands) == {"status", "mode"}, spec.grammar
    assert spec.grammar.subcommands["mode"].positionals[0].source == "sandbox_modes"
    for token in ("status", "mode", *SANDBOX_MODES):
        assert token in spec.help, f"/sandbox help 缺 {token!r}: {spec.help}"
    approval = reg.find_command("/approval")
    assert approval is not None and approval.grammar is not None
    assert set(approval.grammar.subcommands) == {
        "status", "mode", "presenter"}, approval.grammar
    assert approval.grammar.subcommands["mode"].positionals[0].source == \
        "approval_mode_args"
    assert approval.grammar.subcommands["presenter"].positionals[0].source == \
        "approval_presenter_args"
    for token in ("mode", "presenter", "auto", "local", "bus", "status", "reset"):
        assert token in approval.help, \
            f"/approval help 缺 {token!r}: {approval.help}"
    src = (code_dir / "deeparche" / "product" / "orch" / "actions"
           / "runtime.py").read_text(encoding="utf-8")
    for face in ("cli", "webui", "desktop", "dsh", "feishu"):
        assert "import product." + face not in src, face
    print("✅ 注册表接线（sandbox 三级 + approval presenter）+ 层方向无倒置")


if __name__ == "__main__":
    setup_stdout()
    tests = [
        test_show_status_and_invalid_mode,
        test_switch_with_hook_writes_config_and_switches,
        test_switch_without_hook_visible_refusal_no_config_write,
        test_config_write_failure_does_not_switch,
        test_readback_mismatch_rolls_back,
        test_set_exception_after_write_rolls_back,
        test_set_exception_before_write_rolls_back,
        test_readback_mismatch_rollback_failure_is_visible,
        test_rebind_exception_rolls_back_config,
        test_rebind_ok_false_rolls_back_config,
        test_rebind_exception_rolls_back_missing_mode,
        test_rollback_failure_is_visible,
        test_success_view_is_assigned_to_ctx_and_loop,
        test_bare_mode_rejected,
        test_switch_none_runner_warns,
        test_status_auto_requested_effective_distinction,
        test_switch_docker_degraded_receipt_uses_effective_runner,
        test_cancel_maps_to_loop_cancel,
        test_cancel_without_loop_visible_error,
        test_registry_wiring_and_layer_direction,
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
        print(f"\n运行控制命令测试: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\n运行控制命令测试全部通过 ✅（{len(tests)}/{len(tests)}）")
