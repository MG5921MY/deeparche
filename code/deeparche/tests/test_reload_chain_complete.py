#!/usr/bin/env python3
"""装配链 E/F 两族的完整性守卫（2026-10-20 审计；2026-11-30 P2b 更新）。

## 覆盖对象

**E 族（热重载）**
- E1 `hooks` **不是**热重载源（显式 `/new`、`/agent`、`/sessions resume`、`/cd`）；
- E2 `tools` 源的 active-agent 刷新不触碰 identity/system（只重载工具面）；
- E3 active preset 的 `agent.toml` 工具增删由 `tools` 源同步（无独立 agent 源）。

**F 族（`/cd` 工作区重装配）**
- F1 活引用槽 `ctx_ref["command_ctx"]` 必须写回（否则会话级工具状态降级）；
- F2 旧热重载必须 `stop()`（否则泄漏线程 + 继续刷新已死注册表）；
- F3 `_ACTIVE_SUBAGENT_MGR` 必须指向新 manager（否则退出清理杀旧实例）；
- F4 `cached_media_parts` 必须按**新模型能力**重建。

F1–F4 都在 CLI `main()` 内的闭包里（需要 prompt_toolkit 输入栈才能跑到）⇒ 用
**结构锁**（源码判据）保证"这四件事仍在同一处被做"。这是本项目既有做法
（`test_rebind_wiring.py` 同样用源码锁守卫注入点）。
"""

import sys
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import scratch_path, setup_stdout  # noqa: E402

PKG = Path(code_dir) / "deeparche"


def _src(*parts: str) -> str:
    return (PKG.joinpath(*parts)).read_text(encoding="utf-8")


def test_hooks_not_hot_reload_source():
    """E1：`hooks` 不得进入热重载源（P2b：源只有 tools/mcp）。"""
    from deeparche.product.orch.app import _hot_reload_sources
    from deeparche.product.tools.registry import ToolSourceManager

    sources = _hot_reload_sources(
        ToolSourceManager(), {"mgr": None}, {},
        str(PKG), [])
    assert "hooks" not in sources, f"hooks 不得是热重载源：{sorted(sources)}"
    assert set(sources) == {"tools", "mcp"}, sorted(sources)
    print("✅ E1 hooks 不在热重载源（显式重装配）")


def test_agent_refresh_does_not_touch_identity():
    """E2（行为锁）：`tools` 源的 agent 刷新不调用身份迁移、不改 system。

    DEC-000085 R1/R2/R6：hot reload 只刷新当前 active 的 agent-scoped
    tools；identity/system.md 变化必须走显式 `/agent`、`/sessions resume`、`/new`
    或 `/cd`。纯内存 + 单源临时目录：预设直接放进 catalog 快照，组件/循环用
    `SimpleNamespace` 替身，`get_agent_state` 惰性挂账本。
    """
    from types import SimpleNamespace

    from deeparche.core.context import ContextManager, SystemPromptSpec
    from deeparche.core.tools import ToolRegistry
    from deeparche.product.orch.agents import (
        AgentCatalog,
        AgentPreset,
        get_agent_state,
    )
    from deeparche.product.orch.app import _hot_reload_sources
    from deeparche.product.tools.registry import ToolSourceManager

    ctx = ContextManager(
        system_message="s",
        spec=SystemPromptSpec.from_sections({"identity": "s"}))
    comps = SimpleNamespace(
        context=ctx,
        session=SimpleNamespace(checkpoint={}),
        skill_manager=None, mcp_manager=None)
    registry = ToolRegistry()
    loop = SimpleNamespace(tools=registry, context=ctx, hooks=[],
                           bind_context=lambda c: None)
    preset = AgentPreset(name="e2", description="", mode="all",
                         system_prompt="倾向文本")
    catalog = AgentCatalog.from_presets(
        {"e2": preset}, work_dir=scratch_path("e2_reload_"))
    sources = _hot_reload_sources(
        ToolSourceManager(), {"mgr": None}, {},
        scratch_path("e2_reload_"), [],
        agent_ref={"components": comps, "loop": loop,
                   "master_tools": registry, "catalog": catalog},
        preset=preset)
    assert set(sources) == {"tools", "mcp"}, sorted(sources)
    _, refresh = sources["tools"]
    get_agent_state(comps).scope = "e2"
    get_agent_state(comps).preset = preset

    before = ctx.system_message
    for _ in range(3):                     # 反复刷新 = 反复触发 tools 源
        refresh(registry)

    entries = [p for p in ctx.list_persistent()
               if "agent-prompt" in (p.get("text") or "")]
    assert entries == [], f"0.46 不再写 user 倾向段：{entries}"
    assert ctx.system_message == before, \
        f"hot reload 不得改 identity/system：{ctx.system_message!r}"
    assert "倾向文本" not in ctx.system_message, ctx.system_message
    print("✅ E2 行为验证：hot reload 只重载工具面，system/identity 不变")


def test_agent_hot_reload_only_tools_not_identity():
    """E3：active preset 的工具增删由 `tools` 源同步；identity 不变。

    真实工具包 + 真实 agent.toml：第一次刷新注册 probe_tool；改 system.md
    后 system 不变；从 agent.toml 删除 tools 后再次刷新，probe_tool 消失，
    system 仍不变（DEC-000085 R1/R2/R6）。
    """
    import tempfile
    from pathlib import Path as _Path
    from types import SimpleNamespace

    from deeparche.core.context import ContextManager, SystemPromptSpec
    from deeparche.core.tools import ToolRegistry
    from deeparche.product.orch.agents import (
        AgentCatalog,
        get_agent_state,
    )
    from deeparche.product.orch.app import _hot_reload_sources
    from deeparche.product.orch.hot_reload import HotReloadManager
    from deeparche.product.tools.registry import ToolSourceManager

    work = _Path(tempfile.mkdtemp(prefix="agent_hr_"))
    try:
        pdir = work / ".deeparche" / "agents" / "probe"
        pdir.mkdir(parents=True)
        tdir = pdir / "tools" / "probe_pkg"
        tdir.mkdir(parents=True)
        (tdir / "tool.toml").write_text(
            '[tool]\nname = "probe_pkg"\ntools = ["probe_tool"]\n'
            'entry = "entry.py:register"\ncommands = []\n',
            encoding="utf-8")
        (tdir / "entry.py").write_text(
            "def register(registry, *, work_dir, tools_config=None):\n"
            "    registry.add(name='probe_tool', description='probe',\n"
            "                 parameters={'type': 'object', 'properties': {}},\n"
            "                 fn=lambda: 'ok', read_only=True)\n",
            encoding="utf-8")
        (pdir / "agent.toml").write_text(
            '[agent]\nname = "probe"\ndescription = "hot probe"\n'
            'mode = "all"\n[tools]\n'
            'paths = ["tools/probe_pkg/tool.toml"]\n',
            encoding="utf-8")
        (pdir / "system.md").write_text("identity-v1", encoding="utf-8")

        catalog = AgentCatalog.discover(str(work))
        preset = catalog.resolve("probe")
        assert preset is not None
        ctx = ContextManager(
            system_message="stable-system",
            spec=SystemPromptSpec.from_sections({"identity": "stable-system"}))
        comps = SimpleNamespace(
            context=ctx, session=SimpleNamespace(checkpoint={}),
            skill_manager=None, mcp_manager=None)
        registry = ToolRegistry()
        loop = SimpleNamespace(tools=registry, context=ctx,
                               bind_context=lambda c: None)
        sources = _hot_reload_sources(
            ToolSourceManager(), {"mgr": None}, {},
            str(work), [],
            agent_ref={"components": comps, "loop": loop,
                       "master_tools": registry, "catalog": catalog},
            preset=preset)
        manager = HotReloadManager(
            interval=60.0, trigger="manual", allowed=["tools"])
        manager.bind_registry(registry)
        manager.register("tools", *sources["tools"])

        def _reload_agent():
            report = manager.reload(["tools"])
            assert "tools" in report.ok, report

        state = get_agent_state(comps)
        state.scope = "probe"
        state.preset = preset

        _reload_agent()
        assert "probe_tool" in registry.names, registry.names
        assert ctx.system_message == "stable-system", ctx.system_message

        # 只改 system.md——工具面可以重载，但 identity 不通过 hot reload 生效。
        (pdir / "system.md").write_text("identity-v2", encoding="utf-8")
        _reload_agent()
        assert "probe_tool" in registry.names, registry.names
        assert ctx.system_message == "stable-system", ctx.system_message

        # 从 agent.toml 删除 tools：force reload 必须清掉旧 agent scope。
        (pdir / "agent.toml").write_text(
            '[agent]\nname = "probe"\ndescription = "hot probe"\n'
            'mode = "all"\n', encoding="utf-8")
        _reload_agent()
        assert "probe_tool" not in registry.names, registry.names
        assert ctx.system_message == "stable-system", ctx.system_message

        # B2：失败只丢 work clone，master 不变。工具先注册再抛错，若
        # agent refresh 直接使用 master，leaky_tool 会残留在原注册表。
        bdir = work / ".deeparche" / "agents" / "bad"
        btdir = bdir / "tools" / "bad_pkg"
        btdir.mkdir(parents=True)
        (btdir / "tool.toml").write_text(
            '[tool]\nname = "bad_pkg"\ntools = ["leaky_tool"]\n'
            'entry = "entry.py:register"\ncommands = []\n',
            encoding="utf-8")
        (btdir / "entry.py").write_text(
            "def register(registry, *, work_dir, tools_config=None):\n"
            "    registry.add(name='leaky_tool', description='leak',\n"
            "                 parameters={'type': 'object', 'properties': {}},\n"
            "                 fn=lambda: 'x', read_only=True)\n"
            "    raise RuntimeError('load failed')\n",
            encoding="utf-8")
        (bdir / "agent.toml").write_text(
            '[agent]\nname = "bad"\ndescription = "bad"\nmode = "all"\n'
            '[tools]\npaths = ["tools/bad_pkg/tool.toml"]\n',
            encoding="utf-8")
        catalog.refresh()
        bad = catalog.resolve("bad")
        assert bad is not None
        state.scope, state.preset = "bad", bad
        manager.reload(["tools"])
        assert "leaky_tool" not in registry.names, registry.names
    finally:
        import shutil
        shutil.rmtree(work, ignore_errors=True)
    print("✅ E3 tools 源重载 active agent-scoped tools；identity 不变")


def test_rebind_after_reload_does_all_four_things():
    """F1–F4/F6 **行为验证**：直接调 `_rebind_after_reload`，逐项断言。

    （此前是源码结构锁——闭包需要 prompt_toolkit 输入栈；把后处理抽成模块级
    函数后即可用 fake env/ctx 做真断言，见 `main.py::_rebind_after_reload`。）
    """
    import warnings
    from types import SimpleNamespace

    from deeparche.product.cli import main as cli_main
    from deeparche.product.orch import turn_boundary as tb

    class _OldHr:
        def __init__(self):
            self.stopped = False

        def stop(self):
            self.stopped = True

    class _FakeMgr:
        """最小 manager：tick 只需能收集 pending（空）+ 报活跃列表。"""

        def __init__(self):
            self.collect_calls = 0

        def collect_pending_approvals(self):
            self.collect_calls += 1
            return []

        def list_active(self):
            return []

    old_hr = _OldHr()
    old_components = SimpleNamespace(hot_reload_manager=old_hr)
    new_mgr = _FakeMgr()

    class _Completer:
        def __init__(self):
            self.calls = []

        def rebind(self, **kwargs):
            self.calls.append(kwargs)

    completer = _Completer()
    runner = SimpleNamespace(tick=None, drain_results=lambda: [])
    env = SimpleNamespace(args=SimpleNamespace(), subagent_mgr=new_mgr,
                          cached_media_parts=["stale"],
                          session_mgr="sm-new", providers={"p": 1},
                          work_dir="wd-new", completer=completer)
    command_ctx = SimpleNamespace(
        loop=SimpleNamespace(capabilities={"modalities": ("text",)}),
        background_runner=runner,
        reload_workspace=None, rebind_sandbox=None, sandbox_mode="")
    live_ctx_ref = {"command_ctx": None, "rebuild_sandbox": "hook-sb",
                    "sandbox_mode": "docker"}
    built = {}

    def _fake_builder(args, capabilities=None):
        built["capabilities"] = capabilities
        return ["fresh"]

    old_global = cli_main._ACTIVE_SUBAGENT_MGR
    try:
        cli_main._rebind_after_reload(
            env=env, command_ctx=command_ctx, old_components=old_components,
            live_ctx_ref=live_ctx_ref, reload_hook="hook-rw",
            media_builder=_fake_builder)
        # F1 活引用槽写回
        assert live_ctx_ref["command_ctx"] is command_ctx, "F1 活槽未写回"
        # F2 旧热重载停掉
        assert old_hr.stopped, "F2 旧热重载未 stop"
        # F3 全局 manager 跟随
        assert cli_main._ACTIVE_SUBAGENT_MGR is new_mgr, "F3 全局 manager 未跟随"
        # F4 媒体缓存按新能力重建
        assert env.cached_media_parts == ["fresh"], "F4 媒体缓存未重建"
        assert built["capabilities"] == {"modalities": ("text",)}, built
        # 能力钩子重注入
        assert command_ctx.reload_workspace == "hook-rw"
        assert command_ctx.rebind_sandbox == "hook-sb"
        assert command_ctx.sandbox_mode == "docker"
        assert completer.calls and completer.calls[-1] == {
            "session_mgr": "sm-new", "providers": {"p": 1},
            "work_dir": "wd-new"}, completer.calls
        # F6 子代理审批 tick 重接线（新 runner.tick 指向新 manager）
        assert callable(runner.tick), "F6 重绑后 tick 不可调用"

        # 防御：tick 缺失 ⇒ 可见告警、不抛 NoneType（守住回归边界）
        for key in ("subagent_tick", "subagent_tick_missing"):
            tb._WARNED.discard(key)
        bare = SimpleNamespace(tick=None, drain_results=lambda: [])
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            tb.flush_turn_boundary(background_runner=bare,
                                   subagent_mgr=new_mgr)
        assert any("未接线" in str(w.message) for w in caught), \
            [str(w.message) for w in caught]
        assert new_mgr.collect_calls == 0, "tick 缺失时不得声称已推进"

        # 工作区切换（重绑）后的下一 boundary：走新 manager 的 tick，无告警。
        before = new_mgr.collect_calls
        with warnings.catch_warnings(record=True) as caught2:
            warnings.simplefilter("always")
            tb.flush_turn_boundary(background_runner=runner,
                                   subagent_mgr=new_mgr)
        assert new_mgr.collect_calls == before + 1, \
            "重绑后 boundary 未调用 tick（新 manager 未推进）"
        assert not [w for w in caught2
                    if "子代理审批推进" in str(w.message)], \
            [str(w.message) for w in caught2]
    finally:
        cli_main._ACTIVE_SUBAGENT_MGR = old_global
    print("✅ F1–F4/F6 行为验证通过（单点重绑函数 + boundary tick 回归）")


if __name__ == "__main__":
    setup_stdout()
    test_hooks_not_hot_reload_source()
    test_agent_refresh_does_not_touch_identity()
    test_agent_hot_reload_only_tools_not_identity()
    test_rebind_after_reload_does_all_four_things()
    print("\nE/F 两族完整性守卫全部通过 ✅")
