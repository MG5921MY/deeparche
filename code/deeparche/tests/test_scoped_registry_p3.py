#!/usr/bin/env python3
"""0.50.0 Phase 3：scoped registry / 运行时包准入行为测试。

锁定语义（DEC-000099 D19/D20a/D26）：
- 每个 agent 状态一份 scoped registry；master 只作定义池；
- 包级拒绝 -> 整包工具/命令不注册、MCP 不连接；
- 准入 -> 完整工具/命令 + MCP 物化；
- always-on 命令（/tools /notices + 业务命令）不参与 policy；
- /agent 切换重建 scoped registry（消费源跟随），master 不被消费。
"""

import contextlib
import os
import sys
import tempfile
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._config_fixture import write_config  # noqa: E402
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401
import deeparche.orch.providers as _providers_mod  # noqa: E402

from deeparche.core.tools import CommandDef, ToolRegistry  # noqa: E402
from deeparche.product.tools.capability_set import (  # noqa: E402
    CapabilitySetBuilder,
)
from deeparche.product.tools.namespace import (  # noqa: E402
    PRIORITY_INTERNAL,
    PackageCatalog,
    RegistrationUnit,
    attach_package_catalog,
)
from deeparche.product.tools.policy import PolicySpec  # noqa: E402
from deeparche.product.tools.registry import (  # noqa: E402
    ToolSourceManager,
    ToolSourceRefreshError,
    ToolSourceRoot,
)


def _tool(reg, name, fn=None):
    reg.add(name=name, description=name,
            parameters={"type": "object", "properties": {}},
            fn=fn or (lambda: name), read_only=True)


def _master():
    reg = ToolRegistry()
    _tool(reg, "file_read")
    reg.add_command(CommandDef("/file_cmd", "file 包命令",
                               lambda ctx, arg: None))
    _tool(reg, "other_tool")
    reg.add_command(CommandDef("/tools", "工具列表", lambda ctx, arg: None))
    reg.add_command(CommandDef("/notices", "通知", lambda ctx, arg: None))
    catalog = PackageCatalog()
    catalog.record(RegistrationUnit(
        namespace="file", owner_key="file", source="builtin/file",
        package_ref="builtin:file", priority=PRIORITY_INTERNAL,
        tools=["file_read"], commands=["/file_cmd"],
        config_requires=[], prefix=False), "enabled")
    attach_package_catalog(reg, catalog)
    return reg


class _FakeMCP:
    def __init__(self, registry):
        self.registry = registry
        self.owners = {}
        self.stopped = False
        _tool(registry, "mcp_list")
        registry.add_command(CommandDef("/mcp", "MCP", lambda ctx, arg: None))

    def sync_configs(self, servers, build=None, scope="global"):
        self.owners[scope] = list(servers)
        return []

    def aggregate_configs(self, global_servers, agent_servers, *,
                          agent_scope, build=None, sync_global=True,
                          parallel=True):
        """P2a manager 级聚合接口（与真实 MCPManager 同语义的最小替身）。

        同名优先级与真实实现一致：agent 覆盖 global（global 让位）。
        """
        def _names(servers):
            return {str(s.get("name")) for s in (servers or ())
                    if isinstance(s, dict) and s.get("name")}

        duplicates = _names(global_servers) & _names(agent_servers)
        if duplicates:
            global_servers = [
                s for s in (global_servers or ())
                if str(s.get("name")) not in duplicates]
            if not sync_global:
                for scope, servers in list(self.owners.items()):
                    if scope == agent_scope:
                        continue
                    self.owners[scope] = [
                        s for s in servers
                        if str(s.get("name")) not in duplicates]
        results = []
        if sync_global:
            results += self.sync_configs(global_servers, build=build,
                                         scope="global")
        results += self.sync_configs(agent_servers, build=build,
                                     scope=agent_scope)
        for scope in [s for s in list(self.owners)
                      if s.startswith("agent:") and s != agent_scope]:
            results += self.sync_configs([], build=build, scope=scope)
        return results

    def stop_all(self):
        self.stopped = True

    @property
    def _owners(self):
        return self.owners


def _builder(master, *, factory=None, always=()):
    def _skills(reg, mgr):
        _tool(reg, "skill_list")
        reg.add_command(CommandDef("/skills", "技能", lambda ctx, arg: None))

    def _subagent(reg, mgr):
        _tool(reg, "subagent")
        _tool(reg, "model_info")
        reg.add_command(CommandDef(
            "/subagent-cancel", "取消", lambda ctx, arg: None))

    def _help(reg):
        reg.add_command(CommandDef("/help", "帮助", lambda ctx, arg: None))

    return CapabilitySetBuilder(
        master, work_dir=str(Path(tempfile.gettempdir())),
        tools_config={}, always_on_commands=(_help, *always),
        skill_tool_register=_skills, skill_manager=object(),
        subagent_tool_register=_subagent, subagent_manager=object(),
        mcp_factory=factory, mcp_servers=(), mcp_state={"manager": None})


def test_package_rejection_is_whole_package_and_commands_follow():
    master = _master()
    builder = _builder(master, factory=_FakeMCP)
    policy = PolicySpec.from_tools_config(
        {"policy": {"exclude_packages": ["builtin:file"]}})
    cap = builder.build(None, policy)
    assert "file_read" not in cap.registry.names, cap.registry.names
    assert cap.registry.find_command("/file_cmd") is None, \
        "包命令必须随包拒绝"
    # always-on 命令层不参与 policy
    assert cap.registry.find_command("/tools") is not None
    assert cap.registry.find_command("/notices") is not None
    assert cap.registry.find_command("/help") is not None
    # 其他包不受影响
    assert "other_tool" in cap.registry.names
    assert "builtin:file" in cap.denied_packages
    print("✅ 包级拒绝 -> 整包工具+命令不注册；always-on 命令保留")


def test_always_on_commands_bypass_policy_and_handler_reads_scoped():
    """D26：/tools /notices + 业务命令不参与 [tools.policy]；handler 读 scoped。"""
    from types import SimpleNamespace

    master = _master()
    builder = _builder(master)
    # 工具级 only=[] -> 工具视图为空；命令不被工具级策略隐藏
    cap = builder.build(None, PolicySpec(only_tools=()))
    assert set(cap.registry.names) == set(), cap.registry.names
    assert cap.registry.find_command("/file_cmd") is not None, \
        "工具级策略不得隐藏包命令"
    for command in ("/tools", "/notices", "/help"):
        assert cap.registry.find_command(command) is not None, command
    # handler 只读当前 scoped registry（master 里的工具不得出现）
    out: list[str] = []
    ctx = SimpleNamespace(tools=cap.registry, master_tools=master,
                          emit=lambda text, level="info": out.append(text))
    cap.registry.find_command("/tools").handler(ctx, "")
    text = "\n".join(out)
    assert "file_read" not in text and "other_tool" not in text, text
    print("✅ always-on 命令不受 policy；/tools handler 读 scoped（master 不消费）")


def test_runtime_package_denied_does_not_materialize_or_connect():
    master = _master()
    calls = []

    def factory(reg):
        calls.append(reg)
        return _FakeMCP(reg)

    builder = _builder(master, factory=factory)
    policy = PolicySpec.from_tools_config(
        {"policy": {"exclude_packages": [
            "builtin:mcp", "builtin:skills", "builtin:subagent",
            "builtin:model_info"]}})
    cap = builder.build(None, policy)
    assert calls == [], "MCP 包拒绝不得创建/连接管理器"
    assert cap.mcp_manager is None
    for name in ("mcp_list", "skill_list", "subagent", "model_info"):
        assert name not in cap.registry.names, name
    for command in ("/mcp", "/skills", "/subagent-cancel"):
        assert cap.registry.find_command(command) is None, command
    print("✅ 运行时包拒绝 -> 不物化、无工具/命令、MCP 零连接")


def test_runtime_package_admitted_is_complete():
    master = _master()
    calls = []

    def factory(reg):
        calls.append(reg)
        return _FakeMCP(reg)

    builder = _builder(master, factory=factory)
    preset = type("P", (), {"name": "probe", "mcp": [{"name": "s1"}]})()
    cap = builder.build(preset, PolicySpec())
    assert len(calls) == 1, "MCP 准入应创建一次管理器"
    assert cap.mcp_manager is not None
    for name in ("mcp_list", "skill_list", "subagent", "model_info"):
        assert name in cap.registry.names, (name, cap.registry.names)
    for command in ("/mcp", "/skills", "/subagent-cancel", "/help"):
        assert cap.registry.find_command(command) is not None, command
    # MCP 服务器随 agent scope 物化
    assert cap.mcp_manager._owners.get("agent:probe") == [{"name": "s1"}], \
        cap.mcp_manager._owners
    # master 零写入（定义池 + 诊断）
    for name in ("mcp_list", "skill_list", "subagent", "model_info"):
        assert name not in master.names, f"master 被运行时包污染: {name}"
    # 拒绝 -> 整包 teardown（连接断开）
    denied = PolicySpec.from_tools_config(
        {"policy": {"exclude_packages": ["builtin:mcp"]}})
    cap2 = builder.build(preset, denied)
    assert cap2.mcp_manager is None
    assert cap.mcp_manager.stopped is True
    assert "/mcp" not in cap2.registry.command_names()
    print("✅ 运行时包准入 -> 完整工具/命令 + MCP agent scope 物化/断开；master 零写入")


_TOML = """\
[snapshot]
enabled = false

[providers.fake]
name = "Fake"
base_url = "https://fake.local"
api_key = "${FAKE_KEY}"
protocol = "compatible"
models = ["fake-model"]
default_model = "fake-model"
"""


class _FakeAdapter:
    model = "fake-model"
    base_url = "https://fake.local/v1"
    api_key = "k"
    thinking = None
    timeout = 120.0
    max_retries = 3
    append_suffix = True
    headers: dict = {}
    prompt_cache = None
    _client = None


@contextlib.contextmanager
def _isolated_user_config():
    import deeparche.product.orch.config as cfg_mod
    old = cfg_mod.find_user_config
    cfg_mod.find_user_config = lambda: None
    try:
        yield
    finally:
        cfg_mod.find_user_config = old


def _make_runtime(agent: str):
    from deeparche.product.api import ProductRuntime
    work = Path(tempfile.mkdtemp(prefix="p3_scope_"))
    write_config(work, "deeparche.toml", _TOML, encoding="utf-8")
    orig = _providers_mod.build_adapter
    _providers_mod.build_adapter = lambda **k: _FakeAdapter()
    try:
        with _isolated_user_config():
            os.environ["FAKE_KEY"] = "k"
            return ProductRuntime(
                provider="fake", api_key="k", work_dir=str(work),
                sandbox_mode="passthrough", load_env=False, agent=agent)
    finally:
        _providers_mod.build_adapter = orig


def test_capability_builder_real_aggregate_agent_overrides_global():
    """真实 MCPManager 能力集路径：global 同名 server 由当前 agent 覆盖。"""
    import warnings

    from types import SimpleNamespace

    from deeparche.builtin import mcp as mcp_mod
    from deeparche.builtin.mcp import register_mcp_tools

    started: list[tuple[str, str, str]] = []
    stopped: list[str] = []

    def factory(reg):
        mgr = mcp_mod.MCPManager(reg)

        def _start(cfg, *, scope="global"):
            if cfg.name in mgr._clients:
                raise ValueError(f"MCP server '{cfg.name}' already running")
            started.append((cfg.name, str((cfg.command or [""])[0]), scope))
            mgr._servers[cfg.name] = cfg
            mgr._clients[cfg.name] = object()
            mgr._tools[cfg.name] = []
            mgr._owners[cfg.name] = scope
            return []

        def _stop(name):
            stopped.append(name)
            mgr._servers.pop(name, None)
            mgr._clients.pop(name, None)
            mgr._tools.pop(name, None)
            mgr._owners.pop(name, None)
            return 0

        mgr.start_server = _start
        mgr.stop_server = _stop
        register_mcp_tools(reg, mgr)
        return mgr

    def _build(srv):
        return mcp_mod.MCPServerConfig(
            name=srv["name"], command=list(srv.get("command") or ["x"]))

    builder = CapabilitySetBuilder(
        _master(), work_dir=str(Path(tempfile.gettempdir())),
        tools_config={}, mcp_factory=factory,
        mcp_servers=({"name": "same", "command": ["v1"]},),
        mcp_server_builder=_build, mcp_state={"manager": None})

    cap1 = builder.build(
        SimpleNamespace(name="base", skills=None, tools=None, mcp=[]),
        PolicySpec(), load_preset_tools=False)
    assert cap1.mcp_manager is not None
    assert cap1.mcp_manager._owners == {"same": "global"}, \
        cap1.mcp_manager._owners

    started.clear()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        cap2 = builder.build(
            SimpleNamespace(name="probe", skills=None, tools=None,
                            mcp=[{"name": "same", "command": ["v2"]}]),
            PolicySpec(), load_preset_tools=False)
    assert cap2.mcp_manager is not None
    assert any("agent 覆盖 global" in str(w.message) and "same" in str(w.message)
               for w in caught), [str(w.message) for w in caught]
    assert stopped == ["same"], stopped
    assert started == [("same", "v2", "agent:probe")], started
    assert cap2.mcp_manager._owners == {"same": "agent:probe"}, \
        cap2.mcp_manager._owners
    assert all(ok for _name, ok, _err in cap2.mcp_results), cap2.mcp_results
    print("✅ 能力集真实聚合：global+agent 同名 -> agent 覆盖并清理旧 owner")

    # agent→agent 同名切换：旧 probe owner 先停，当前 probe2 接管（无 already running）
    started.clear()
    stopped.clear()
    cap3 = builder.build(
        SimpleNamespace(name="probe2", skills=None, tools=None,
                        mcp=[{"name": "same", "command": ["v3"]}]),
        PolicySpec(), load_preset_tools=False)
    assert cap3.mcp_manager is not None
    assert stopped == ["same"], stopped
    assert started == [("same", "v3", "agent:probe2")], started
    assert cap3.mcp_manager._owners == {"same": "agent:probe2"}, \
        cap3.mcp_manager._owners
    assert all(ok for _name, ok, _err in cap3.mcp_results), cap3.mcp_results
    print("✅ 能力集真实聚合：agent probe -> probe2 同名 -> 旧 owner 先停、B 接管")


def test_ask_plan_scoped_registry_has_no_mcp():
    for name in ("ask", "plan"):
        rt = _make_runtime(name)
        try:
            assert rt.components.mcp_manager is None, name
            assert "/mcp" not in rt.tools.command_names(), name
            assert "mcp_list" not in rt.tools.names, name
            assert "/tools" in rt.tools.command_names(), \
                f"{name} 的 always-on 命令不得丢失"
            assert "/help" in rt.tools.command_names(), name
            # 消费源 = scoped；master 只是定义池
            assert rt.master_tools is not rt.tools, name
            assert "/mcp" not in rt.master_tools.command_names(), name
        finally:
            rt.close()
    print("✅ ask/plan：scoped 无 /mcp、不建 MCP 管理器；always-on 命令保留")


def test_code_has_mcp_and_switch_rebuilds_scoped():
    rt = _make_runtime("ask")
    try:
        assert "/mcp" not in rt.tools.command_names()
        assert rt.components.mcp_manager is None
        # P2a：tools manager 聚合 user + active agent scope（静态内置包不在内）
        src_mgr = getattr(rt.components, "tool_source_manager", None)
        assert src_mgr is not None, "装配应提供 ToolSourceManager"
        assert "user" in src_mgr.owner_scopes(), src_mgr.owner_scopes()
        assert src_mgr.owner_scopes().get("agent") == ("agent:ask",), \
            src_mgr.owner_scopes()
        old_view = rt.tools
        ctx = rt.command_context(confirm=lambda *a, **k: True,
                                 emit=lambda *a, **k: None)
        assert rt._execute_command_internal("/agent code", ctx=ctx)
        assert rt.tools is not old_view, "切换必须重建 scoped registry"
        assert rt.components.capability_set.registry is rt.tools
        assert src_mgr.owner_scopes().get("agent") == ("agent:code",), \
            src_mgr.owner_scopes()
        assert "/mcp" in rt.tools.command_names()
        assert "mcp_list" in rt.tools.names
        assert rt.components.mcp_manager is not None
        hr = getattr(rt.components, "hot_reload_manager", None)
        if hr is not None:
            assert hr._registry is rt.tools, "热重载目标必须跟随 scoped"
        # 定义池未被运行时包污染
        assert "/mcp" not in rt.master_tools.command_names()
        # 切回 ask：包拒绝 -> 命令/工具消失 + MCP 管理器断开
        ctx = rt.command_context(confirm=lambda *a, **k: True,
                                 emit=lambda *a, **k: None)
        assert rt._execute_command_internal("/agent ask", ctx=ctx)
        assert "/mcp" not in rt.tools.command_names()
        assert "mcp_list" not in rt.tools.names
        assert rt.components.mcp_manager is None
    finally:
        rt.close()
    print("✅ /agent 切换：scoped 重建 + MCP 随包 connect/teardown")


def test_agent_hot_reload_rebuilds_scoped_only():
    from deeparche.product.api import ProductRuntime
    work = Path(tempfile.mkdtemp(prefix="p3_hot_"))
    write_config(work, "deeparche.toml",
                 _TOML + "\n[tools]\nhot_reload_trigger = \"manual\"\n",
                 encoding="utf-8")
    adir = work / ".deeparche" / "agents" / "dev"
    adir.mkdir(parents=True)
    (adir / "agent.toml").write_text(
        '[agent]\nname = "dev"\nmode = "all"\n', encoding="utf-8")
    orig = _providers_mod.build_adapter
    _providers_mod.build_adapter = lambda **k: _FakeAdapter()
    rt = None
    try:
        with _isolated_user_config():
            os.environ["FAKE_KEY"] = "k"
            rt = ProductRuntime(
                provider="fake", api_key="k", work_dir=str(work),
                sandbox_mode="passthrough", load_env=False, agent="dev")
        assert "probe_agent_tool" not in rt.tools.names
        pkg = adir / "tools" / "probe"
        pkg.mkdir(parents=True)
        (pkg / "tool.toml").write_text(
            '[tool]\nname = "probe"\ntools = ["probe_agent_tool"]\n'
            'commands = []\nconfig_requires = []\n'
            'entry = "entry.py:register"\n', encoding="utf-8")
        (pkg / "entry.py").write_text(
            "def register(registry, *, work_dir, tools_config=None):\n"
            "    registry.add(name='probe_agent_tool', description='probe',\n"
            "                 parameters={'type': 'object', 'properties': {}},\n"
            "                 fn=lambda: 'ok', read_only=True)\n",
            encoding="utf-8")
        (adir / "agent.toml").write_text(
            '[agent]\nname = "dev"\nmode = "all"\n'
            '[tools]\npaths = ["tools/probe/tool.toml"]\n', encoding="utf-8")
        rep = rt.components.hot_reload_manager.reload(["tools"])
        assert "tools" in rep.ok, (rep.ok, rep.failed, rep.skipped)
        assert "probe_agent_tool" in rt.tools.names, rt.tools.names
        assert rt.components.capability_set.registry is rt.tools
        # P0 回归：真实产品面 reload 后命令面仍可解析（不得被清空）
        assert "/help" in rt.tools.command_names(), rt.tools.command_names()
        assert "/tools" in rt.tools.command_names(), rt.tools.command_names()
        # 删除声明 -> 热重载后从 scoped 消失（定义池一并卸载）
        (adir / "agent.toml").write_text(
            '[agent]\nname = "dev"\nmode = "all"\n', encoding="utf-8")
        rep = rt.components.hot_reload_manager.reload(["tools"])
        assert "tools" in rep.ok, (rep.ok, rep.failed)
        assert "probe_agent_tool" not in rt.tools.names, rt.tools.names
    finally:
        _providers_mod.build_adapter = orig
        if rt is not None:
            rt.close()
    print("✅ agent 热重载：只重建当前 scoped registry（增/删同步）")


def test_tool_source_manager_aggregate_owner_scope_and_rollback():
    """P2a：ToolSourceManager 聚合 user/agent/channel（owner/scope + 回滚）。

    - 静态内置包（owner=builtin）必须 fail-visible——不是可变工具根；
    - active agent 切换移除旧 scope（无残留），回调按 active-agent 语义保留；
    - 刷新顺序 user→agent→channel；失败 ⇒ 工具+命令整体回滚；
    - 本类不持有 registry（刷新作用在调用方唯一注册表上）。
    """
    order: list[str] = []

    def _refresh(label: str):
        def _fn(registry):
            order.append(label)
            registry.add(name=label, description=label,
                         parameters={"type": "object", "properties": {}},
                         fn=lambda: label, read_only=True)
            registry.add_command(CommandDef(
                f"/{label}", label, lambda ctx, arg: None))
        return _fn

    mgr = ToolSourceManager()
    mgr.set_user_roots(["u/tool.toml"], signature_fn=lambda: "u1",
                       refresh_fn=_refresh("user_tools"))
    mgr.set_active_agent("alpha", roots=["a/tool.toml"],
                         signature_fn=lambda: "a1",
                         refresh_fn=_refresh("agent_tools"))
    mgr.install_channel_root("c1", "c1root",
                             signature_fn=lambda: "c1",
                             refresh_fn=_refresh("channel_tools"))
    assert mgr.owner_scopes() == {
        "user": ("user",), "agent": ("agent:alpha",),
        "channel": ("channel:c1",)}, mgr.owner_scopes()

    # 内置包不是可变根
    try:
        mgr.register_root(ToolSourceRoot(owner="builtin", scope="builtin:file"))
    except ValueError:
        pass
    else:
        raise AssertionError("builtin owner 必须拒绝（静态内置包不进热重载）")

    # 切换 active agent：旧 scope 移除，roots/回调沿用（active-agent 语义）
    mgr.set_active_agent("beta")
    assert mgr.owner_scopes()["agent"] == ("agent:beta",), mgr.owner_scopes()
    assert ("agent:alpha",) not in mgr.owner_scopes().values()

    reg = ToolRegistry()
    reg.add(name="base", description="base",
            parameters={"type": "object", "properties": {}}, fn=lambda: "b")
    reg.add_command(CommandDef("/base", "base", lambda ctx, arg: None))
    applied = mgr.refresh(reg)
    assert applied == ["user", "agent:beta", "channel:c1"], applied
    assert order == ["user_tools", "agent_tools", "channel_tools"], order
    assert {"base", "user_tools", "agent_tools", "channel_tools"} <= set(reg.names)
    assert reg.find_command("/base") is not None
    assert reg.find_command("/channel_tools") is not None

    # 失败回滚：失败源已清空/新增内容，恢复为刷新前（工具+命令）
    def _bad(registry):
        registry._tools.clear()
        registry._commands.clear()
        registry.add(name="poison", description="p", fn=lambda: "p")
        raise RuntimeError("探针失败")

    mgr2 = ToolSourceManager()
    mgr2.set_user_roots([], signature_fn=lambda: "u",
                        refresh_fn=_refresh("ok_tools"))
    mgr2.install_channel_root("bad", "badroot", signature_fn=lambda: "b",
                              refresh_fn=_bad)
    reg2 = ToolRegistry()
    reg2.add(name="stable", description="s", fn=lambda: "s")
    reg2.add_command(CommandDef("/stable", "s", lambda ctx, arg: None))
    before = reg2.snapshot()
    try:
        mgr2.refresh(reg2)
    except ToolSourceRefreshError as exc:
        assert exc.scope == "channel:bad", exc.scope
    else:
        raise AssertionError("聚合刷新失败必须抛 ToolSourceRefreshError")
    assert reg2.snapshot() == before, "失败必须回滚工具与命令面"
    assert "poison" not in reg2.names
    assert reg2.find_command("/stable") is not None
    print("✅ ToolSourceManager（owner/scope 聚合 + 切换 + 刷新顺序 + 失败回滚）")


def test_tools_audit_follows_live_scoped_and_agent_switch():
    """0.50.0 P3：tools_audit 在执行的 scoped registry 上取数，/agent 切换后跟随。

    默认（code）含 MCP 管理工具；ask 被包策略拒绝 ⇒ 审计无 MCP 层；
    definition 层来自定义池（不是 live），计数由集合派生（无硬编码）。
    """
    rt = _make_runtime("ask")
    try:
        def _audit():
            return rt.tools.execute("tools_audit", {"top": 0})

        out = _audit()
        assert f"live scoped 共 {len(rt.tools.names)} 个工具" in out, out[:400]
        assert (f"+ {len(rt.tools.list_commands())} 个命令"
                "（用户面 /xxx，免审批）") in out, out[:400]
        assert f"definition 池：{len(rt.master_tools.names)} 个工具" in out, out
        assert rt.master_tools is not rt.tools
        assert "MCP 管理工具" not in out, "ask 包被拒绝：审计不得报 MCP"
        from deeparche.product.cli.commands import LOCAL_SPECS
        assert "/quit" in out and f"local CLI 命令（{len(LOCAL_SPECS)} 条" in out, out
        ask_tools = len(rt.tools.names)

        ctx = rt.command_context(confirm=lambda *a, **k: True,
                                 emit=lambda *a, **k: None)
        assert rt._execute_command_internal("/agent code", ctx=ctx)
        out2 = _audit()
        assert f"live scoped 共 {len(rt.tools.names)} 个工具" in out2, out2[:400]
        assert len(rt.tools.names) != ask_tools, "切换后 live 集合必须变化"
        # 管理工具层按集合断言（数量由清单守卫派生，不在本测试硬编码）。
        assert "MCP 管理工具（" in out2, out2
        for name in ("mcp_changes", "mcp_list", "mcp_restart"):
            assert name in out2, out2
        assert "/mcp" in out2, "live 命令面必须含 /mcp"

        ctx = rt.command_context(confirm=lambda *a, **k: True,
                                 emit=lambda *a, **k: None)
        assert rt._execute_command_internal("/agent ask", ctx=ctx)
        out3 = _audit()
        assert f"live scoped 共 {len(rt.tools.names)} 个工具" in out3, out3[:400]
        assert "MCP 管理工具" not in out3, "切回 ask：MCP 层必须消失"
        assert "/mcp" not in out3
    finally:
        rt.close()
    print("✅ tools_audit 读 live scoped 且 /agent 切换后跟随（code/ask 计数派生）")


def _tests():
    return [
        test_package_rejection_is_whole_package_and_commands_follow,
        test_always_on_commands_bypass_policy_and_handler_reads_scoped,
        test_runtime_package_denied_does_not_materialize_or_connect,
        test_runtime_package_admitted_is_complete,
        test_capability_builder_real_aggregate_agent_overrides_global,
        test_ask_plan_scoped_registry_has_no_mcp,
        test_code_has_mcp_and_switch_rebuilds_scoped,
        test_agent_hot_reload_rebuilds_scoped_only,
        test_tool_source_manager_aggregate_owner_scope_and_rollback,
        test_tools_audit_follows_live_scoped_and_agent_switch,
    ]


if __name__ == "__main__":
    failed = 0
    for fn in _tests():
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    if failed:
        print(f"\nPhase 3 scoped registry: {len(_tests()) - failed}/"
              f"{len(_tests())} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\nPhase 3 scoped registry 全部通过 ✅（{len(_tests())} 项）")
