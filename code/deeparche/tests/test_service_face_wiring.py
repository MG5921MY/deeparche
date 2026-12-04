#!/usr/bin/env python3
"""服务面装配接线的**行为**守卫（2026-10-20 审计：D / A 从结构锁升级）。

## 为什么这次能行为化

D（`command_context` 配置面）与 A（`rebind_sandbox` 重注册）此前只有源码结构锁，
因为担心要起真实 `ProductRuntime`。实际只需**纯 mock**：

- D：`command_context` 在函数内 `from ...commands import command_context_from`
  ⇒ patch 该模块属性即可截获 overrides，断言三项配置面**取自 self.***（而不是读仓库）；
- A：`rebind_sandbox` 在函数内 import `build_sandbox` / `default_tool_registrars`
  ⇒ patch 它们返回替身，断言「新注册器被真正应用回活注册表」+「子实例装配器跟随」。

**纪律（用户裁定）**：测试数据全部 mock/夹具，**绝不读仓库或项目根配置**
（`scripts/check_tests_hermetic.py` 拦这类写法）。本文件不触碰文件系统与网络。
"""

import sys
from pathlib import Path
from types import SimpleNamespace

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from unittest.mock import patch  # noqa: E402

from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402
from deeparche.tests.support.subagent_fixture import with_assembler
from deeparche.core.tools import ToolRegistry  # noqa: E402


def _fake_runtime(**attrs):
    """裸 runtime 对象（`object.__new__`）——只为测**方法逻辑**，不跑装配。"""
    import deeparche.product.api.runtime as rt_mod

    rt = object.__new__(rt_mod.ProductRuntime)
    defaults = {
        "_messages": ["m1"],
        "args": SimpleNamespace(),
        "_providers": {"p": object()},
        "_active_provider": "p",
        "_active_model": "m1",
        "session_mgr": object(),
        "assembly": SimpleNamespace(),
        # 渠道工具账本 + 组合投影（Phase 5）：`rebind_sandbox` 经
        # `_rebuild_tool_view_from_master` 重建视图，私有方法经 `__getattr__`
        # 在 services 中查找——裸替身也必须提供最小服务集。
        "_channel_tools": {},
    }
    defaults.update(attrs)
    for key, value in defaults.items():
        setattr(rt, key, value)
    setattr(rt, "_services", (rt_mod.WorkspaceAssembler(rt),))
    return rt


def test_command_context_injects_config_face_from_self():
    """D：配置面（toml_config / cost_presets / media_exts）必须从 `self.*` 注入。"""
    import deeparche.product.api.commands as cmd_mod
    import deeparche.product.api.runtime as rt_mod

    toml = {"models": {"m1": {"max_output_tokens": 4321}}}
    presets = {"my-preset": 1}
    exts = frozenset({".png", ".jpg"})
    rt = _fake_runtime(_toml_config=toml, _cost_presets=presets, _media_exts=exts)
    rt.reload_workspace = lambda target: {"ok": True}
    rt.rebind_sandbox = lambda mode: {"ok": True}

    captured = {}

    def _fake_from(assembly, **kwargs):
        captured.update(kwargs)
        return "CTX"

    with patch.object(cmd_mod, "command_context_from", _fake_from):
        assert rt_mod.ProductRuntime.command_context(rt) == "CTX"

    # 配置面：**取自 self.***（服务面此前缺这三项 ⇒ /model 读到空 [models.*]）
    assert captured.get("toml_config") is toml, "D 未注入 toml_config"
    assert captured.get("cost_presets") is presets, "D 未注入 cost_presets"
    assert captured.get("media_exts") is exts, "D 未注入 media_exts"
    # 供应商/模型面（既有）
    assert captured.get("provider") == "p"
    assert captured.get("model") == "m1"
    assert "active_spec" in captured and "providers" in captured
    # 钩子（既有）
    assert callable(captured.get("reload_workspace"))
    assert callable(captured.get("rebind_sandbox"))
    print("✅ D 行为验证：服务面命令上下文注入完整配置面（取自 self）")


def test_rebind_sandbox_applies_registrar_and_child_assembler():
    """A：`/sandbox` 必须把新注册器**应用回活注册表**，并让子实例装配器跟随。"""
    import deeparche.product.orch.sandbox_policy as sb_mod

    calls = {"register": [], "build": []}
    new_sandbox = object()

    def _fake_build_sandbox(**kwargs):
        calls["build"].append(kwargs)
        return new_sandbox

    live_tools = ToolRegistry()
    loop = SimpleNamespace(tools=live_tools)
    components = SimpleNamespace(tools=live_tools, loop=loop)
    child_assembler = object()
    # 真实 `SubAgentDeps`（frozen dataclass）——`rebind_sandbox` 用 `replace()` 派生
    from deeparche.orch.subagent import SubAgentDeps

    deps = with_assembler(child_tools_assembler=object())
    mgr = SimpleNamespace(_deps=deps)

    rt = _fake_runtime(
        components=components, sandbox=object(),
        sandbox_mode="auto", work_dir="W", trust_policy=None,
        _sandbox_cfg={}, _sandbox_failure=None,
        _sandbox_source="[sandbox].mode",
        _custom_register_tools=None,
        _register_tools=lambda reg: calls["register"].append(reg),
        _subagent_child_tools=child_assembler,
        _tools_cfg={}, _media_exts=frozenset(),
    )
    rt.assembly = SimpleNamespace(subagent_mgr=mgr, tools=live_tools)
    rt._active_decider = None

    def _fake_registrars(work_dir, tools_cfg, media_exts, sandbox, **kwargs):
        calls["build"].append({"sandbox_is_new": sandbox is new_sandbox})
        return (lambda reg: calls["register"].append(reg), child_assembler)

    with patch.object(sb_mod, "build_sandbox", _fake_build_sandbox), \
            patch("deeparche.product.api.runtime.default_tool_registrars",
                  _fake_registrars):
        out = rt.rebind_sandbox("docker")

    assert out["ok"] is True and out["runner"] == "object", out
    assert rt.sandbox is new_sandbox, "A 未重建沙箱"
    # 关键：新注册器**真的被调用**并作用在活注册表上（此前只赋值不调用）
    assert calls["register"] and calls["register"][-1] is live_tools, \
        "A 未把新注册器应用回活注册表（shell 闭包仍抓旧沙箱）"
    assert mgr._deps.child_tools_assembler is child_assembler, \
        "A 子实例装配器未跟随新沙箱"
    # OUT-000241 S1/S2：source / runner_object / view 契约与三处视图同源
    assert out["runner_object"] is new_sandbox, out
    view = out["view"]
    assert view is components.tools is components.loop.tools is rt.assembly.tools, \
        "components/loop/assembly 必须指向同一新视图"
    assert rt._sandbox_source == "运行期命令（已写回 [sandbox].mode）", \
        rt._sandbox_source
    print("✅ A 行为验证：/sandbox 真正重注册 + 子实例装配器 + source/view 契约")


def test_rebind_sandbox_updates_source_and_view():
    """S1：rebind 成功 ⇒ _sandbox_source 运行期值 + runner_object + view；
    command_context 下一次读取新 source（不再显示启动来源）。"""
    import deeparche.product.api.commands as cmd_mod
    import deeparche.product.api.runtime as rt_mod
    import deeparche.product.orch.sandbox_policy as sb_mod

    new_sandbox = object()
    live_tools = ToolRegistry()
    loop = SimpleNamespace(tools=live_tools)
    components = SimpleNamespace(tools=live_tools, loop=loop)
    mgr = SimpleNamespace(_deps=with_assembler(child_tools_assembler=object()))
    rt = _fake_runtime(
        components=components, sandbox=object(), sandbox_mode="auto",
        _sandbox_source="[sandbox].mode", work_dir="W",
        _sandbox_cfg={}, _sandbox_failure=None,
        _custom_register_tools=None, _register_tools=lambda reg: None,
        _subagent_child_tools=object(), _tools_cfg={},
        _media_exts=frozenset(), _toml_config={}, _cost_presets=None,
        _runtime=None, _generation=0,
    )
    rt.assembly = SimpleNamespace(subagent_mgr=mgr, tools=live_tools)

    with patch.object(sb_mod, "build_sandbox", return_value=new_sandbox), \
            patch("deeparche.product.api.runtime.default_tool_registrars",
                  lambda *a, **k: (lambda reg: None, object())):
        out = rt.rebind_sandbox("docker")

    view = out["view"]
    assert out["runner_object"] is new_sandbox, out
    assert view is components.tools is loop.tools, "视图未从 master 重建"
    assert rt._sandbox_source == "运行期命令（已写回 [sandbox].mode）"

    captured = {}

    def _fake_from(assembly, **kwargs):
        captured.update(kwargs)
        return "CTX"

    with patch.object(cmd_mod, "command_context_from", _fake_from):
        assert rt_mod.CommandRuntime.command_context(rt) == "CTX"
    assert captured["sandbox_source"] == rt._sandbox_source, captured
    assert captured["sandbox_runner"] is new_sandbox, captured
    assert captured["sandbox_mode"] == "docker", captured
    print("✅ S1：source/runner_object/view 返回 + command_context 读取新 source")


def test_rebind_sandbox_failure_does_not_publish_state():
    """S4：build / 注册 / 视图重建失败 ⇒ self.* 保持旧值，异常上抛。"""
    import deeparche.product.api.runtime as rt_mod
    import deeparche.product.orch.sandbox_policy as sb_mod

    old_sandbox = object()
    old_registrar = lambda reg: None  # noqa: E731
    old_child = object()
    live_tools = ToolRegistry()

    @live_tools.register(name="shell_execute", description="old shell",
                         parameters={})
    def _old_shell():
        return "old"

    old_shell = live_tools.get("shell_execute")
    old_snapshot = live_tools.snapshot()
    components = SimpleNamespace(tools=live_tools,
                                 loop=SimpleNamespace(tools=live_tools))
    rt = _fake_runtime(
        components=components, sandbox=old_sandbox, sandbox_mode="auto",
        _sandbox_source="[sandbox].mode", work_dir="W",
        _sandbox_cfg={}, _sandbox_failure=None,
        _custom_register_tools=None, _register_tools=old_registrar,
        _subagent_child_tools=old_child, _tools_cfg={},
        _media_exts=frozenset(), _runtime=None, _generation=0,
    )
    rt.assembly = SimpleNamespace(
        subagent_mgr=SimpleNamespace(_deps=with_assembler(
            child_tools_assembler=object())),
        tools=live_tools)

    with patch.object(sb_mod, "build_sandbox",
                      side_effect=RuntimeError("build boom")):
        try:
            rt.rebind_sandbox("docker")
        except RuntimeError as exc:
            assert "build boom" in str(exc)
        else:
            raise AssertionError("build 失败必须上抛")
    assert rt.sandbox_mode == "auto", "失败后不得发布新 mode"
    assert rt.sandbox is old_sandbox, "失败后不得发布新 sandbox"
    assert rt._register_tools is old_registrar, "失败后不得发布新注册器"
    assert rt._subagent_child_tools is old_child, "失败后不得发布新子装配器"
    assert rt._sandbox_source == "[sandbox].mode", "失败后不得发布新来源"

    calls = []

    def _overwrite_shell(reg):
        @reg.register(name="shell_execute", description="new shell",
                      parameters={})
        def _new_shell():
            return "new"

        calls.append(reg)

    def _view_boom(self):
        raise RuntimeError("view boom")

    with patch.object(sb_mod, "build_sandbox", return_value=object()), \
            patch("deeparche.product.api.runtime.default_tool_registrars",
                  lambda *a, **k: (_overwrite_shell, object())), \
            patch.object(rt_mod.WorkspaceAssembler,
                         "_rebuild_tool_view_from_master", _view_boom):
        try:
            rt.rebind_sandbox("docker")
        except RuntimeError as exc:
            assert "view boom" in str(exc)
        else:
            raise AssertionError("view 失败必须上抛")
    assert calls, "注册器应已作用于 master（随后必须回退）"
    assert live_tools.get("shell_execute") is old_shell, \
        "view 失败后 master 必须恢复旧 shell 闭包"
    assert live_tools.snapshot() == old_snapshot, \
        "master 快照必须恢复到失败前"
    assert rt.sandbox_mode == "auto", "view 失败后不得发布新 mode"
    assert rt.sandbox is old_sandbox, "view 失败后不得发布新 sandbox"
    assert rt._register_tools is old_registrar
    assert rt._sandbox_source == "[sandbox].mode"
    print("✅ S4：build/view 失败不发布状态 + master 恢复旧闭包")


def test_rebind_sandbox_registrar_partial_failure_restores_master():
    """S2：注册器覆盖 master 后抛错 ⇒ 快照回退（不留半新半旧）。"""
    import deeparche.product.orch.sandbox_policy as sb_mod

    old_sandbox = object()
    old_registrar = lambda reg: None  # noqa: E731
    old_child = object()
    live_tools = ToolRegistry()

    @live_tools.register(name="shell_execute", description="old shell",
                         parameters={})
    def _old_shell():
        return "old"

    old_shell = live_tools.get("shell_execute")
    old_snapshot = live_tools.snapshot()
    components = SimpleNamespace(tools=live_tools,
                                 loop=SimpleNamespace(tools=live_tools))
    rt = _fake_runtime(
        components=components, sandbox=old_sandbox, sandbox_mode="auto",
        _sandbox_source="[sandbox].mode", work_dir="W",
        _sandbox_cfg={}, _sandbox_failure=None,
        _custom_register_tools=None, _register_tools=old_registrar,
        _subagent_child_tools=old_child, _tools_cfg={},
        _media_exts=frozenset(), _runtime=None, _generation=0,
    )
    rt.assembly = SimpleNamespace(
        subagent_mgr=SimpleNamespace(_deps=with_assembler(
            child_tools_assembler=object())),
        tools=live_tools)

    def _partial(reg):
        @reg.register(name="shell_execute", description="new shell",
                      parameters={})
        def _new_shell():
            return "new"

        raise RuntimeError("registrar boom")

    with patch.object(sb_mod, "build_sandbox", return_value=object()), \
            patch("deeparche.product.api.runtime.default_tool_registrars",
                  lambda *a, **k: (_partial, object())):
        try:
            rt.rebind_sandbox("docker")
        except RuntimeError as exc:
            assert "registrar boom" in str(exc)
        else:
            raise AssertionError("registrar 失败必须上抛")

    assert live_tools.get("shell_execute") is old_shell, \
        "注册器部分失败后 master 必须恢复旧定义"
    assert live_tools.snapshot() == old_snapshot, "master 快照必须恢复"
    assert rt.sandbox_mode == "auto", "失败后不得发布新 mode"
    assert rt.sandbox is old_sandbox, "失败后不得发布新 sandbox"
    assert rt._register_tools is old_registrar
    assert rt._subagent_child_tools is old_child
    assert rt._sandbox_source == "[sandbox].mode"
    print("✅ S2：注册器部分失败 ⇒ master 恢复旧定义 + 状态不发布")


def test_service_sandbox_command_keeps_new_view():
    """S3：服务面 `/sandbox mode` 后 ctx.tools 跟随新 view；
    `sync_from_context` 不再用旧 ctx.tools 覆盖 components.tools。"""
    import deeparche.product.api.runtime as rt_mod
    import deeparche.product.orch.sandbox_policy as sb_mod
    from deeparche.product.orch.actions.runtime import cmd_sandbox

    class _FakeConfigManager:
        def __init__(self, path):
            self.path = path
            self.store = {"sandbox.mode": "auto"}

        def get(self, key, default=None):
            return self.store.get(key, default)

        def set(self, key, value):
            self.store[key] = value
            return {"verified": True, "readback": value, "backup": None}

        def unset(self, key):
            self.store.pop(key, None)
            return {"removed": True}

    new_sandbox = object()
    live_tools = ToolRegistry()
    loop = SimpleNamespace(tools=live_tools)
    components = SimpleNamespace(tools=live_tools, loop=loop)
    rt = _fake_runtime(
        components=components, sandbox=object(), sandbox_mode="auto",
        _sandbox_source="[sandbox].mode", work_dir="W",
        _sandbox_cfg={}, _sandbox_failure=None,
        _custom_register_tools=None, _register_tools=lambda reg: None,
        _subagent_child_tools=object(), _tools_cfg={},
        _media_exts=frozenset(), _runtime=None, _generation=0,
        _messages=[], _channel_tools={},
    )
    rt.assembly = SimpleNamespace(
        subagent_mgr=SimpleNamespace(_deps=with_assembler(
            child_tools_assembler=object())),
        tools=live_tools)

    out: list[str] = []
    ctx = SimpleNamespace(
        work_dir="W", toml_config={"sandbox": {"mode": "auto"}},
        sandbox_mode="auto", sandbox_runner=rt.sandbox,
        sandbox_effective="object", sandbox_source="[sandbox].mode",
        tools=live_tools, loop=loop,
        emit=lambda text, level="info": out.append(text),
    )
    ctx.rebind_sandbox = rt.rebind_sandbox

    with patch.object(sb_mod, "build_sandbox", return_value=new_sandbox), \
            patch("deeparche.product.api.runtime.default_tool_registrars",
                  lambda *a, **k: (lambda reg: None, object())), \
            patch("deeparche.product.orch.config_manager.ConfigManager",
                  _FakeConfigManager):
        cmd_sandbox(ctx, "mode docker")

    view = components.tools
    assert view is ctx.tools, "cmd_sandbox 未把 result.view 写回 ctx.tools"
    assert loop.tools is view, "ctx.loop.tools 未跟随同一视图"
    assert ctx.sandbox_source.startswith("运行期命令"), ctx.sandbox_source
    assert ctx.toml_config["sandbox"]["mode"] == "docker", ctx.toml_config

    # 命令结束后服务面同步：ctx.tools 已是新 view ⇒ components 不回退
    rt_mod.SessionRuntime(rt).sync_from_context(ctx)
    assert components.tools is view, \
        "sync_from_context 用旧视图覆盖了 components.tools"
    assert components.loop.tools is view, "loop.tools 在 sync 后丢失新视图"
    print("✅ S3：服务面命令后 ctx/components/loop 同一新视图（sync 不回退）")


def test_rebind_sandbox_admission_failure_does_not_publish():
    """B2：真实 product admission 的 registrar 失败必须阻止 /sandbox 发布。"""
    import tempfile
    import deeparche.product.api.runtime as rt_mod
    import deeparche.product.tools.registry as reg_mod

    wd = tempfile.mkdtemp(prefix="strict_sandbox_")
    live = ToolRegistry()
    live.add(name="shell_execute", description="old shell",
             parameters={"type": "object", "properties": {}},
             fn=lambda: "old")
    old_shell = live.get("shell_execute")
    loop = SimpleNamespace(tools=live)
    comps = SimpleNamespace(tools=live, loop=loop, context=None)
    rt = _fake_runtime(
        components=comps, sandbox=object(), sandbox_mode="auto", work_dir=wd,
        _sandbox_cfg={}, _sandbox_failure=None, _tools_cfg={},
        _media_exts=frozenset(), _custom_register_tools=None,
        _register_tools=lambda reg: None, _subagent_child_tools=object(),
        _sandbox_source="[sandbox].mode")
    rt.assembly = SimpleNamespace(
        subagent_mgr=SimpleNamespace(_deps=with_assembler(
            child_tools_assembler=object())), tools=live)

    real = reg_mod._builtin_package_registrar

    def _fake(name, context):
        if name == "file":
            def _boom(*a, **k):
                raise RuntimeError("admission file boom")
            return _boom
        return real(name, context)

    with patch.object(reg_mod, "_builtin_package_registrar", _fake):
        try:
            rt.rebind_sandbox("subprocess")
        except RuntimeError as exc:
            assert "admission file boom" in str(exc), exc
        else:
            raise AssertionError("admission registrar 失败必须上抛")
    assert live.get("shell_execute") is old_shell, "失败后 master 必须恢复"
    assert rt.sandbox_mode == "auto", "失败后不得发布新 mode"
    assert rt._sandbox_source == "[sandbox].mode"

    # 失败注入解除后同一 runtime 可重试成功。
    rt.rebind_sandbox("subprocess")
    assert rt.sandbox_mode == "subprocess"
    print("✅ B2：真实 admission 失败不发布 /sandbox + 可重试")

if __name__ == "__main__":
    setup_stdout()
    test_command_context_injects_config_face_from_self()
    test_rebind_sandbox_applies_registrar_and_child_assembler()
    test_rebind_sandbox_updates_source_and_view()
    test_rebind_sandbox_failure_does_not_publish_state()
    test_rebind_sandbox_registrar_partial_failure_restores_master()
    test_rebind_sandbox_admission_failure_does_not_publish()
    test_service_sandbox_command_keeps_new_view()
    print("\n服务面装配接线行为守卫全部通过 ✅")
