#!/usr/bin/env python3
"""子实例产品工具面装配（F3/R1 回归锁——2026-10-13）。

语义依据：`.tasks/EXPERIENCE/子代理完整主代理实例原则-20260819.md`——
**子代理 = 被主代理启动的另一个完整 agents 实例**：有自己的会话（`sub-…`）、
独立记账 ⇒ 会话级工具状态（todo/goal）与 agent 级 persistent 都必须归
**子代理自己的会话**（`docs/extending.md`：`{session_id}` = 子代理自身 id）。

此前缺陷（实测探针）：子工具视图走 `parent_registry.clone()`，而 `clone` 逐字共享
`fn` 闭包（`core/tools.py`）⇒ 子代理调用 `todo` 把状态写进**父会话**的 `.state/`
（父会话出现 `todo.json`、子会话目录不存在）。

修法（R1）：平台把**子实例身份**贯穿到装配位（`SubAgentDeps.child_tools_assembler`
+ `_phase_build_child(subagent_id=…)`），产品用**同一注册路径**按子实例重注册。

覆盖：
- 子实例工具面 = 产品装配（实例绑定指向子实例）⇒ todo 落**子**会话目录；
- 父会话状态**零污染**；
- 未注入装配器 ⇒ 回退 clone（fn 共享——与注入前一致，不静默改第三方面语义）。

运行：python tests/test_subagent_child_tools.py
"""

import os
import sys
import tempfile
import warnings
from pathlib import Path

code_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, code_dir)
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402
from deeparche.tests.support.subagent_fixture import (
    make_agent_instance_loader,
    with_assembler,
)

from deeparche.core.context import ContextManager  # noqa: E402
from deeparche.core.loop import AgentLoop  # noqa: E402
from deeparche.core.tools import CommandDef, ToolRegistry  # noqa: E402
from deeparche.core.types import StreamEvent  # noqa: E402
from deeparche.orch.session import FileSessionStore  # noqa: E402
from deeparche.orch.subagent import (  # noqa: E402
    SubAgentConfig,
    SubAgentDeps,
    SubAgentManager,
    SubAgentPolicy,
    attach_child_tool_policy,
)
from deeparche.product.orch import paths  # noqa: E402
from deeparche.product.tools._state import session_state_dir  # noqa: E402


class _TodoLLM:
    """首轮调用 `todo`（真实参数），次轮收尾。"""

    def __init__(self) -> None:
        self.calls = 0
        self.seen_tools: list[list[str]] = []

    def stream(self, messages, tools=None, capabilities=None):
        self.calls += 1
        self.seen_tools.append([
            (t.get("name") or (t.get("function") or {}).get("name"))
            for t in (tools or [])])
        if self.calls == 1:
            yield StreamEvent(type="tool_call", tool_call={
                "id": "c1", "type": "function", "name": "todo",
                "arguments": '{"action": "add", "description": "子代理自己的任务"}'})
            yield StreamEvent(type="done")
        else:
            yield StreamEvent(type="text", delta="完成")
            yield StreamEvent(type="done", content="完成")


def _manager(work: Path, *, parent_sid: str, assembler, parent_tools, sm, llm):
    loop = AgentLoop(llm=llm, context=ContextManager(system_message="父 system"),
                     tools=parent_tools)
    deps = with_assembler(
        parent_loop=loop, parent_registry=parent_tools, session_mgr=sm,
        parent_session_id=parent_sid, work_dir=str(work),
        child_tools_assembler=assembler)
    from deeparche.product.tools.policy import PolicySpec
    return SubAgentManager(deps, SubAgentPolicy(configs={
        "x": SubAgentConfig(
            name="x", description="d",
            tool_policy=PolicySpec(only_tools=("todo",)))}))


def test_child_tool_state_lands_in_child_session():
    """子代理调用 `todo` ⇒ 状态落**子**会话的 `.state/`，父会话零污染。"""
    from deeparche.product.api.runtime import default_tool_registrars

    work = Path(tempfile.mkdtemp(prefix="sub_child_tools_"))
    sessions_dir = paths.sessions_dir(work)
    parent_sid = "sess-parent1"

    # 真实产品注册器对（服务面形态——与 CLI 工厂同契约：一个注册器 + 一个子装配器）
    register_tools, assemble_child = default_tool_registrars(
        str(work), {}, None, None, session_id_getter=lambda: parent_sid)
    parent_tools = ToolRegistry()
    register_tools(parent_tools)
    assert "todo" in parent_tools.names

    sm = FileSessionStore(sessions_dir=sessions_dir)
    mgr = _manager(work, parent_sid=parent_sid, assembler=assemble_child,
                   parent_tools=parent_tools, sm=sm, llm=_TodoLLM())
    result = mgr.run_subagent("做点事")
    assert result.status == "ok", result.output

    child_sid = result.subagent_id
    child_state = session_state_dir(sessions_dir, child_sid) / "todo.json"
    parent_state = session_state_dir(sessions_dir, parent_sid) / "todo.json"
    assert child_sid and child_sid != parent_sid, child_sid
    assert child_state.is_file(), (
        f"子代理的 todo 状态应落**子**会话：{child_state}；"
        f"实际目录={sorted(p.name for p in sessions_dir.iterdir())}")
    assert not parent_state.exists(), f"父会话状态被污染：{parent_state}"
    print("✅ 子实例工具面按子实例装配（todo 落子会话 + 父会话零污染）")


def test_fallback_without_assembler_keeps_clone_semantics():
    """未注入装配器 ⇒ 回退 `clone`（fn 共享——与注入前逐字一致）。

    为什么锁这条：只用内核 / 第三方 harness 的调用方没有"产品工具面"可装配
    ⇒ 语义不得被本次修复静默改变（`fn` 共享是 clone 的既定行为）。
    """
    work = Path(tempfile.mkdtemp(prefix="sub_child_tools_fb_"))
    reg = ToolRegistry()
    reg.add(name="t1", description="t1",
            parameters={"type": "object", "properties": {}}, fn=lambda: "ok")
    sm = FileSessionStore(sessions_dir=paths.sessions_dir(work))
    mgr = _manager(work, parent_sid="p1", assembler=None,
                   parent_tools=reg, sm=sm, llm=_TodoLLM())
    child = mgr._build_child_tools(
        SubAgentConfig(name="x", description="d"), session_id="sub-1")
    assert child.get("t1").fn is reg.get("t1").fn, "未注入 ⇒ 回退 clone（fn 共享）"
    print("✅ 未注入装配器 ⇒ 回退 clone（第三方面语义不变）")


def test_fallback_preserves_commands_and_invocation_view():
    """P1-1：无 scope builder 的 fallback 不得裸 clone 丢命令。

    invocation only_tools=[] 只清工具，不清命令（/pkg 仍可分发）。
    """
    work = Path(tempfile.mkdtemp(prefix="sub_child_cmd_fb_"))
    reg = ToolRegistry()
    reg.add(name="t1", description="t1",
            parameters={"type": "object", "properties": {}}, fn=lambda: "ok")
    reg.add_command(CommandDef("/pkg", "包命令", lambda ctx, arg: None))
    sm = FileSessionStore(sessions_dir=paths.sessions_dir(work))
    mgr = _manager(work, parent_sid="p1", assembler=None,
                   parent_tools=reg, sm=sm, llm=_TodoLLM())
    full = mgr._build_child_tools(
        SubAgentConfig(name="x", description="d"), session_id="sub-1")
    assert "t1" in full.names, full.names
    assert "/pkg" in full.command_names(), full.command_names()
    empty = mgr._build_child_tools(
        SubAgentConfig(name="x", description="d"), only_tools=(),
        session_id="sub-2")
    assert empty.names == [], empty.names
    assert "/pkg" in empty.command_names(), (
        f"invocation 只允许清工具，不得清命令: {empty.command_names()}")
    print("✅ fallback 保留命令（invocation only=[] 只清工具）")


class _FakeMCPManager:
    """最小 MCP manager（记录启动/停止——不触网）。

    S1：工厂契约 = 创建即注册管理工具族（与 `make_mcp_manager` 同源）；
    子实例 loader 不再补注册（单一 owner）。
    """

    def __init__(self, registry: ToolRegistry) -> None:
        self.registry = registry
        self.started: list[dict] = []
        self.stopped = False
        from deeparche.builtin.mcp import register_mcp_tools
        register_mcp_tools(self.registry, self)

    def start_all(self, servers, *, build, parallel=True):
        self.started = [dict(s) for s in servers]
        for srv in servers:
            name = str(srv["name"])
            self.registry.add(
                name=f"mcp__{name}__probe", description="probe",
                parameters={"type": "object", "properties": {}},
                fn=lambda: "ok", scope=f"mcp__{name}")
        return [(str(s["name"]), True, "") for s in servers]

    def stop_all(self):
        self.stopped = True


def _loader_cfg(work: Path, *, factory, global_servers=None,
                tools_cfg=None):
    from types import SimpleNamespace
    return SimpleNamespace(
        work_dir=str(work),
        toml_config={"mcp": {"servers": list(global_servers or [])}},
        tools_cfg=tools_cfg or {},
        mcp_manager_factory=factory,
        mcp_server_builder=lambda srv: srv,
        skill_tool_register=None,
        skill_manager=None)


def _probe_registry() -> ToolRegistry:
    reg = ToolRegistry()
    reg.add(name="t1", description="t1",
            parameters={"type": "object", "properties": {}}, fn=lambda: "ok")
    return reg


def test_child_global_and_agent_mcp_one_manager_teardown():
    """P1-2：child 全局 + 子级 MCP 均连接；单 manager；teardown 独立。"""
    from deeparche.product.tools.policy import PolicySpec

    work = Path(tempfile.mkdtemp(prefix="sub_child_mcp_"))
    created: list[_FakeMCPManager] = []

    def _factory(reg):
        mgr = _FakeMCPManager(reg)
        created.append(mgr)
        return mgr

    cfg = _loader_cfg(work, factory=_factory,
                      global_servers=[{"name": "global1"}])
    reg = _probe_registry()
    attach_child_tool_policy(reg, PolicySpec())
    loader = make_agent_instance_loader(cfg, None)
    teardown = loader(None, reg, SubAgentConfig(
        name="x", description="d",
        mcp=[{"name": "child1"}], mcp_mode="extend"),
        work_dir=str(work))
    assert len(created) == 1, "child 必须且只能创建一个 MCP manager（无双启）"
    assert [s["name"] for s in created[0].started] == [
        "global1", "child1"], created[0].started
    assert "mcp_list" in reg.names, reg.names
    assert "/mcp" in reg.command_names(), reg.command_names()
    assert teardown is not None, "连接后必须返回 teardown"
    teardown()
    assert created[0].stopped is True, "teardown 必须停止 child manager"
    print("✅ child 全局+子级 MCP（单 manager + teardown 独立）")


def test_child_mcp_merge_replace_and_same_name():
    """D23：MCP 按 name 合并（agent 覆盖 main）；replace 整表替换。"""
    from deeparche.product.tools.policy import PolicySpec

    work = Path(tempfile.mkdtemp(prefix="sub_child_mcp_merge_"))
    created: list[_FakeMCPManager] = []

    def _factory(reg):
        mgr = _FakeMCPManager(reg)
        created.append(mgr)
        return mgr

    cfg = _loader_cfg(work, factory=_factory, global_servers=[
        {"name": "same", "v": 1}, {"name": "global2"}])
    loader = make_agent_instance_loader(cfg, None)

    reg = _probe_registry()
    attach_child_tool_policy(reg, PolicySpec())
    loader(None, reg, SubAgentConfig(
        name="x", description="d",
        mcp=[{"name": "same", "v": 2}], mcp_mode="extend"),
        work_dir=str(work))
    assert [s["name"] for s in created[0].started] == ["same", "global2"], (
        created[0].started)
    assert created[0].started[0]["v"] == 2, "同名必须由 agent 覆盖 main"

    reg2 = _probe_registry()
    attach_child_tool_policy(reg2, PolicySpec())
    loader(None, reg2, SubAgentConfig(
        name="x", description="d",
        mcp=[{"name": "same", "v": 3}], mcp_mode="replace"),
        work_dir=str(work))
    assert [s["name"] for s in created[1].started] == ["same"], (
        created[1].started)
    assert created[1].started[0]["v"] == 3
    print("✅ child MCP 合并（extend 同名覆盖 / replace 整表）")


def test_child_mcp_policy_denied_and_tool_view():
    """builtin:mcp 拒绝 -> 不连接；最终 policy 只清工具不清 /mcp 命令。"""
    from deeparche.product.tools.policy import PolicySpec

    work = Path(tempfile.mkdtemp(prefix="sub_child_mcp_policy_"))
    created: list[_FakeMCPManager] = []

    def _factory(reg):
        mgr = _FakeMCPManager(reg)
        created.append(mgr)
        return mgr

    cfg = _loader_cfg(
        work, factory=_factory,
        global_servers=[{"name": "global1"}],
        tools_cfg={"policy": {"exclude_packages": ["builtin:mcp"]}})
    reg = _probe_registry()
    teardown = make_agent_instance_loader(cfg, None)(
        None, reg, SubAgentConfig(name="x", description="d"),
        work_dir=str(work))
    assert created == [], "拒绝 builtin:mcp 不得创建 manager"
    assert teardown is None
    assert "/mcp" not in reg.command_names(), reg.command_names()
    assert not any(n.startswith("mcp") for n in reg.names), reg.names

    cfg2 = _loader_cfg(work, factory=_factory,
                       global_servers=[{"name": "global1"}])
    reg2 = _probe_registry()
    attach_child_tool_policy(reg2, PolicySpec(only_tools=("t1",)))
    make_agent_instance_loader(cfg2, None)(
        None, reg2, SubAgentConfig(name="x", description="d"),
        work_dir=str(work))
    assert "t1" in reg2.names, reg2.names
    assert "mcp_list" not in reg2.names, reg2.names
    assert not any(n.startswith("mcp__") for n in reg2.names), reg2.names
    assert "/mcp" in reg2.command_names(), "命令不随工具级过滤"
    print("✅ child MCP 准入/工具视图（拒绝不连接；命令保留）")


def test_child_mcp_failure_visible():
    """MCP 启动失败必须可见（warning），不静默。"""
    from deeparche.product.tools.policy import PolicySpec

    work = Path(tempfile.mkdtemp(prefix="sub_child_mcp_fail_"))

    class _FailManager(_FakeMCPManager):
        def start_all(self, servers, *, build, parallel=True):
            self.started = [dict(s) for s in servers]
            return [(str(s["name"]), False, "boom") for s in servers]

    def _factory(reg):
        return _FailManager(reg)

    cfg = _loader_cfg(work, factory=_factory,
                      global_servers=[{"name": "bad"}])
    reg = _probe_registry()
    attach_child_tool_policy(reg, PolicySpec())
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        make_agent_instance_loader(cfg, None)(
            None, reg, SubAgentConfig(name="x", description="d"),
            work_dir=str(work))
    assert any("启动失败" in str(w.message) for w in caught), [
        str(w.message) for w in caught]
    print("✅ child MCP 启动失败可见")


def test_child_mcp_single_registration_owner():
    """S1：子实例 MCP 管理工具只注册一次（工厂单一 owner），动态工具可用。

    S0 复现：`make_mcp_manager`（工厂）注册 mcp_list/mcp_changes/
    mcp_restart 后，`_make_agent_instance_loader` 又在同一 registry 注册
    ⇒ 三条“重复注册——旧定义被覆盖”告警。守卫直接计数注册调用：任何
    第二注册点回潮都会红。
    """
    import contextlib
    import io

    import deeparche.builtin.mcp as mcp_mod
    from deeparche.product.tools.policy import PolicySpec

    work = Path(tempfile.mkdtemp(prefix="sub_child_mcp_single_"))
    created: list[_FakeMCPManager] = []

    def _factory(reg):
        mgr = _FakeMCPManager(reg)
        created.append(mgr)
        return mgr

    calls: list[tuple[object, object]] = []
    orig = mcp_mod.register_mcp_tools

    def _spy(registry, manager):
        calls.append((registry, manager))
        return orig(registry, manager)

    cfg = _loader_cfg(work, factory=_factory,
                      global_servers=[{"name": "g1"}])
    reg = _probe_registry()
    attach_child_tool_policy(reg, PolicySpec())
    mcp_mod.register_mcp_tools = _spy
    teardown = None
    err = io.StringIO()
    try:
        with contextlib.redirect_stderr(err):
            teardown = make_agent_instance_loader(cfg, None)(
                None, reg, SubAgentConfig(name="x", description="d"),
                work_dir=str(work))
    finally:
        mcp_mod.register_mcp_tools = orig
        if teardown is not None:
            teardown()
    assert len(calls) == 1, (
        f"MCP 管理工具必须只注册一次（工厂单一 owner）：{len(calls)} 次")
    assert calls[0][0] is reg, "注册必须落在子实例 registry"
    assert "重复注册" not in err.getvalue(), err.getvalue()
    assert "mcp_list" in reg.names, reg.names
    assert "/mcp" in reg.command_names(), reg.command_names()
    assert "mcp__g1__probe" in reg.names, "动态 MCP 工具仍须可用"
    print("✅ child MCP 管理工具单次注册（工厂 owner + 动态工具可用）")


if __name__ == "__main__":
    setup_stdout()
    test_child_tool_state_lands_in_child_session()
    test_fallback_without_assembler_keeps_clone_semantics()
    test_fallback_preserves_commands_and_invocation_view()
    test_child_global_and_agent_mcp_one_manager_teardown()
    test_child_mcp_merge_replace_and_same_name()
    test_child_mcp_policy_denied_and_tool_view()
    test_child_mcp_failure_visible()
    test_child_mcp_single_registration_owner()
    print("\n全部通过 ✅（子实例工具面装配）")
