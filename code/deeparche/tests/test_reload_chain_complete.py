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
- F4 turn 媒体入口按**当前模型能力**解析（不再持有启动时缓存）。

F1–F3 都在 CLI `main()` 内的闭包里（需要 prompt_toolkit 输入栈才能跑到）⇒ 用
**结构锁**（源码判据）保证"这三件事仍在同一处被做"；F4 由 turn 媒体入口
（`repl.py` / `tasks.py` / `media.py` / `main.py`）源码锁守卫。这是本项目既有
做法（`test_rebind_wiring.py` 同样用源码锁守卫注入点）。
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


def test_reload_rebind_owned_by_runtime():
    """T5：hot reload / rebind 归运行时单源；CLI 不再持有平行重绑实现。"""
    cli_src = _src("product", "cli", "main.py")
    assert "_rebind_after_reload" not in cli_src, \
        "CLI 不得保留平行 reload rebind（运行时命令上下文单源）"
    assert "hot_reload_ref" not in cli_src, \
        "CLI 不得再持有 hot_reload_ref（CommandContext 由运行时构造）"
    runtime_src = _src("product", "api", "runtime.py")
    assert "command_context_from" in runtime_src, \
        "运行时必须经唯一 command_context 构造"
    assert "hot_reload_manager" in _src("product", "tools", "hot_reload_tool.py")
    from deeparche.core.tools import ToolRegistry
    from deeparche.product.api.commands import register_commands
    reg = ToolRegistry()
    register_commands(reg)
    assert reg.find_command("/reload") is not None, "/reload 必须在册"
    print("✅ hot reload / rebind 归运行时单源（CLI 无平行重绑）")


def test_f4_turn_media_uses_current_capabilities():
    """F4：turn 媒体按当前模型能力解析；CLI 不再持有启动缓存。"""
    repl_src = _src("product", "cli", "repl.py")
    tasks_src = _src("product", "cli", "tasks.py")
    media_src = _src("product", "cli", "media.py")
    main_src = _src("product", "cli", "main.py")
    for name, source in (("repl.py", repl_src), ("tasks.py", tasks_src),
                         ("media.py", media_src)):
        assert "cached_media_parts" not in source, \
            f"{name} 不得再持有 turn 媒体启动缓存"
    assert "build_turn_media_parts" in repl_src, \
        "REPL 必须经唯一 turn 媒体入口"
    assert "build_turn_media_parts" in tasks_src, \
        "--task 必须经唯一 turn 媒体入口"
    assert "control.capabilities()" in media_src, \
        "turn 媒体能力必须取当前 runtime 投影"
    assert "service.media.build" in media_src, \
        "turn 媒体必须复用 harness 单源构建"
    assert "_build_media_parts(args, capabilities=None" in main_src, \
        "启动只做输入校验（不按启动模型编码/缓存）"
    print("✅ F4 turn 媒体按当前 caps 解析（无启动缓存）")


if __name__ == "__main__":
    setup_stdout()
    test_hooks_not_hot_reload_source()
    test_agent_refresh_does_not_touch_identity()
    test_agent_hot_reload_only_tools_not_identity()
    test_reload_rebind_owned_by_runtime()
    test_f4_turn_media_uses_current_capabilities()
    print("\nE/F 两族完整性守卫全部通过 ✅")
