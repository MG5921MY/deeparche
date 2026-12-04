#!/usr/bin/env python3
"""W0-3（2026-10-06）子实例工作区指令注入 + 子级文件提醒消费。

立卡背景：`[prompts]` 的 `instructions_template` / `reminder_templates`
此前**只在父路径**有消费点（父装配把渲染文本前置进 framework_prompt、经
平台 FileWatcher 逐轮提醒）；子实例走 `ContextManager` + `build_loop`
（**不建 Session / 不建 FileWatcher**，subagent.py:727/755）⇒ 这两键在
子代理路径"配了没用"。

本卡形态（A）：子实例装配期**一次性**注入渲染文本到**子** system +
子实例**自建**平台 FileWatcher（既有 hook 能力——不需要 Session）。

本文件覆盖的判据（对齐任务书 §4）：
1. 子实例上下文**实际出现**按模板渲染的工作区指令（红/绿另见 .tmp/w03_red.py）
2. **不外溢父会话**（父 system 逐字节不变 + 父 system 无子级渲染标记）
3. 智能体级 `[prompts]` 覆盖被**子实例**采纳（启动智能体级 + 子代理类型级）
4. `reminder_templates` 在子实例的消费（行为实测：改文件 → 逐轮提醒文本）
5. 缺省路径不回归（未注入装载器 ⇒ 子 system / 子 hooks ＝本卡之前）
6. 子实例前缀稳定（G7：同条件重复构建逐字节相同；提醒不改 system）

运行：python tests/test_w03_child_workspace.py
"""

import os
import sys
import tempfile
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401
from deeparche.tests.support.subagent_fixture import with_assembler

from deeparche.core.context import ContextManager  # noqa: E402
from deeparche.core.hooks import HookContext  # noqa: E402
from deeparche.core.loop import AgentLoop  # noqa: E402
from deeparche.core.tools import ToolRegistry  # noqa: E402
from deeparche.orch.subagent import (  # noqa: E402
    SubAgentConfig,
    SubAgentDeps,
    SubAgentManager,
    SubAgentPolicy,
)
from deeparche.orch.watcher import FileWatcher  # noqa: E402
from deeparche.product.orch.agents import AgentPreset  # noqa: E402
from deeparche.product.orch.assembly import (  # noqa: E402
    AssemblyConfig,
    _make_workspace_loader,
    assemble_session,
)
from deeparche.product.orch.config import SessionOverrides  # noqa: E402
from deeparche.tests._config_fixture import write_config  # noqa: E402

# 载荷：工作区指令文件 + 三层模板（全局 / 启动智能体级 / 子代理类型级）
AGENTS_MD = "工作区指令载荷-W0-3：子代理必须看到本节。\n"
GLOBAL_TPL = "GLOBTPL|{path}|\n{content}"
AGENT_TPL = "AGENTTPL|{path}|\n{content}"
TYPE_TPL = "TYPETPL|{path}|\n{content}"
GLOBAL_REMINDER = {"changed": "GLOBAL-REMINDER {name}"}
AGENT_REMINDER = {"changed": "AGENT-REMINDER {name}"}
TYPE_REMINDER = {"changed": "TYPE-REMINDER {name}"}


class FakeLLM:
    """最小 LLM 替身（`_phase_build_child` 只读 adapter.model）。"""

    class _Adapter:
        model = "w03-child-model"

    adapter = _Adapter()


class _Args:
    """最小 CLI 参数替身（assemble_session 读取）。"""

    thinking = True
    thinking_effort = None
    image = None
    audio = None
    video = None


def _active_spec():
    """最小供应商 spec（与 W0-2 装配测试同款形态）。"""
    from deeparche.llm.constants import (
        DEFAULT_MAX_RETRIES as _MR, DEFAULT_TIMEOUT_S as _TO,
    )
    return type("S", (), {
        "protocol": "compatible", "id": "mock", "base_url": "https://x",
        "api_key": "${MOCK_KEY}", "models": None, "pricing": "x",
        "append_suffix": True, "headers": {},
        "timeout": _TO, "max_retries": _MR, "display": "mock"})()


def _write(work: str, rel: str, content: str) -> None:
    path = os.path.join(work, rel)
    os.makedirs(os.path.dirname(path) or work, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(content)


def assemble(work: str):
    """真实产品装配：AGENTS.md + 三层提示词模板 + 两种子代理类型。

    - 全局 `[prompts]`：GLOBTPL 系（`prompts_cfg`）
    - 启动智能体级（预设 `[prompts]`）：AGENTTPL 系（instructions_template
      + reminder_templates）
    - 子代理类型 `research`（预设 mode=all）：TYPETPL 系
    - 子代理类型 `research2`：不声明 `[prompts]` ⇒ 回落启动智能体级
    """
    _write(work, "AGENTS.md", AGENTS_MD)
    write_config(work, "deeparche.toml", "")
    preset = AgentPreset(
        name="code", description="默认智能体", mode="primary", system_prompt="",
        prompts={"instructions_template": AGENT_TPL,
                 "reminder_templates": dict(AGENT_REMINDER)})
    research = AgentPreset(
        name="research", description="检索类", mode="all",
        prompts={"instructions_template": TYPE_TPL,
                 "reminder_templates": dict(TYPE_REMINDER)})
    research2 = AgentPreset(
        name="research2", description="无提示词声明（回落启动智能体级）",
        mode="all")
    return assemble_session(AssemblyConfig(
        work_dir=work,
        toml_config={},
        args=_Args(),
        overrides=SessionOverrides(max_turns=5, compact_soft=0.5,
                                   compact_hard=0.8, compact_force=0.9,
                                   compact_tail=16384),
        active_spec=_active_spec(), api_key="mock-key", start_model="mock-model",
        pricing=None, wait_policy="wait_all",
        media_exts=frozenset(), tools_cfg={},
        prompts_cfg={"framework_prompt": "GLOBAL-FW",
                     "instructions_template": GLOBAL_TPL,
                     "reminder_templates": dict(GLOBAL_REMINDER)},
        safety_cfg={},
        register_tools=lambda registry: None,
        subagent_tool_register=None,
        tools_description_base="",
        presets={"code": preset, "research": research,
                 "research2": research2},
        default_preset=preset, start_preset_name="code",
        start_preset=preset,
        agent_prompt_text="", framework_prompt="",
    ))


def build_child(mgr, type_name: str):
    """真实子实例构造路径（`_phase_build_child`——run_subagent 的唯一构造面）。"""
    cfg = mgr.resolve(type_name)
    assert cfg is not None, f"子代理类型 {type_name!r} 应可解析"
    child = mgr._phase_build_child(cfg, FakeLLM(), False, None, None)
    return (child.system, child.context, child.loop, child.runner,
            child.manager, child.tracker, child.tools)


def child_watchers(loop):
    """子 loop hooks 里的 FileWatcher 列表。"""
    return [h for h in getattr(loop, "hooks", []) if isinstance(h, FileWatcher)]


def _ws_text(ctx) -> str:
    """上下文中的 workspace user notice 文本（0.46——不进 system）。"""
    out = []
    for e in ctx.events:
        if getattr(e, "kind", "") != "sys_notice":
            continue
        p = e.payload if hasattr(e.payload, "get") else {}
        out.append(str(p.get("text", "")))
    return "\n".join(out)


# ============================================================
# 判据 1 + 3：子实例上下文出现按（类型级）模板渲染的工作区指令
# ============================================================

def test_child_system_contains_rendered_instructions():
    with tempfile.TemporaryDirectory() as work:
        result = assemble(work)
        mgr = result.subagent_mgr
        parent_system_before = result.session.system_message

        _system, sub_ctx, sub_loop, *_ = build_child(mgr, "research")
        child_system = sub_ctx._system_message
        child_ws = _ws_text(sub_ctx)
        parent_ws = _ws_text(result.context)

        # 0.46：工作区指令走 user 通道，不再进 system
        assert "TYPETPL|" not in child_system, child_system[:400]
        assert AGENTS_MD not in child_system, child_system[:400]
        assert "TYPETPL|" in child_ws, child_ws[:400]
        assert AGENTS_MD in child_ws, child_ws[:400]

        # 判据 2：父会话 system 逐字节不变；父 workspace 用 AGENT 层模板
        assert result.session.system_message == parent_system_before
        assert "AGENTTPL|" not in parent_system_before, parent_system_before[:200]
        assert "AGENTTPL|" in parent_ws, parent_ws[:400]
    print("✅ 判据 1/3：子实例 system 含按类型级 instructions_template 渲染的"
          "工作区指令（父 system 无子级标记）")


# ============================================================
# 判据 2：不外溢父会话（父 system/watchdog 与父上下文零变化）
# ============================================================

def test_parent_not_polluted_by_child_workspace_injection():
    with tempfile.TemporaryDirectory() as work:
        result = assemble(work)
        mgr = result.subagent_mgr
        parent_loop = result.loop
        parent_system_before = result.session.system_message
        parent_ctx_before = parent_loop.context._system_message
        parent_watcher = result.components.file_watcher
        assert parent_watcher is not None, "父路径应有 FileWatcher（既有行为）"
        parent_reminders_before = dict(parent_watcher._reminders)

        _s, sub_ctx, _l, *_ = build_child(mgr, "research")

        # 父侧三处逐字节不变
        assert result.session.system_message == parent_system_before
        assert parent_loop.context._system_message == parent_ctx_before
        assert dict(parent_watcher._reminders) == parent_reminders_before
        # 父 FileWatcher 用的是**父自身**的模板：启动智能体级覆盖先作用于
        # 启动智能体**自己**（它就是这个会话的父路径），此处 = AGENT 层
        assert parent_watcher._reminders["changed"] == AGENT_REMINDER["changed"], \
            parent_watcher._reminders
        # 子 system 是新对象（非父对象别名）、且父 system 不含子级渲染
        assert sub_ctx._system_message is not parent_loop.context._system_message
        assert "TYPE-REMINDER" not in parent_system_before
    print("✅ 判据 2：子实例注入不外溢父会话（父 system/父上下文/父 watcher 零变化）")


# ============================================================
# 判据 3：智能体级 [prompts] 覆盖被**子实例**采纳（两级）
# ============================================================

def test_agent_level_instructions_template_adopted_by_child():
    with tempfile.TemporaryDirectory() as work:
        result = assemble(work)
        mgr = result.subagent_mgr
        # 类型级声明（research）→ 类型级模板
        _s, sub_ctx_t, *_ = build_child(mgr, "research")
        assert "TYPETPL|" in _ws_text(sub_ctx_t)
        # 类型级未声明（research2）→ 回落**启动智能体级**（AGENTTPL——不是全局）
        _s, sub_ctx_g, *_ = build_child(mgr, "research2")
        assert "AGENTTPL|" in _ws_text(sub_ctx_g), _ws_text(sub_ctx_g)[:300]
        assert "GLOBTPL|" not in _ws_text(sub_ctx_g)
        # 两者都带工作区指令内容（不含"配了没用"的空档）
        assert AGENTS_MD in _ws_text(sub_ctx_t)
        assert AGENTS_MD in _ws_text(sub_ctx_g)
    print("✅ 判据 3：智能体级 instructions_template 被两个子实例采纳"
          "（类型级 > 启动智能体级 > 全局）")


# ============================================================
# 判据 4：reminder_templates 在子实例的消费（行为实测）
# ============================================================

def test_child_reminder_templates_consumed_by_child_watcher():
    with tempfile.TemporaryDirectory() as work:
        result = assemble(work)
        mgr = result.subagent_mgr
        _s, sub_ctx, sub_loop, *_ = build_child(mgr, "research")
        watchers = child_watchers(sub_loop)
        assert len(watchers) == 1, f"子实例应恰有 1 个 FileWatcher: {watchers}"
        watcher = watchers[0]
        assert watcher._reminders["changed"] == TYPE_REMINDER["changed"], \
            watcher._reminders
        # 0.46：监视**全部候选路径**（含启动时不存在者）；工作区 AGENTS 必在
        _paths = [Path(p).resolve() for p in watcher._paths]
        assert (Path(work) / "AGENTS.md").resolve() in _paths, watcher._paths

        system_before = sub_ctx._system_message
        # 无变化 ⇒ 不提醒
        assert watcher.before_llm_call(HookContext(), []) is None
        # 改文件 ⇒ 逐轮提醒（本轮实测）
        _write(work, "AGENTS.md", AGENTS_MD + "追加一行（触发提醒）\n")
        msgs = [{"role": "user", "content": "干活"}]
        out = watcher.before_llm_call(HookContext(), msgs)
        assert out is not None and len(out) == len(msgs) + 1, out
        reminder = out[-1]["content"]
        assert "TYPE-REMINDER AGENTS.md" in reminder, reminder
        # 提醒是消息级追加——子 system 前缀零变化（缓存安全）+ 入参未被原地改
        assert sub_ctx._system_message == system_before
        assert msgs == [{"role": "user", "content": "干活"}]

        # 类型级未声明的类型 ⇒ 用启动智能体级 reminder_templates
        _s2, _c2, loop2, *_ = build_child(mgr, "research2")
        w2 = child_watchers(loop2)
        assert len(w2) == 1 and w2[0]._reminders["changed"] == \
            AGENT_REMINDER["changed"], w2
    print("✅ 判据 4：子实例 FileWatcher 消费 reminder_templates"
          "（行为实测：改文件 → 提醒文本入子消息流；system 不变）")


# ============================================================
# 判据 5：缺省路径不回归（未注入装载器 ⇒ 本卡之前行为；装载器契约直测）
# ============================================================

def test_no_loader_keeps_prior_behavior():
    with tempfile.TemporaryDirectory() as work:
        _write(work, "AGENTS.md", AGENTS_MD)
        registry = ToolRegistry()
        context = ContextManager(system_message="父系统（缺省路径锚点）")
        loop = AgentLoop(llm=None, context=context, tools=registry, capabilities={})
        mgr = SubAgentManager(
            with_assembler(parent_loop=loop, parent_registry=registry,
                         work_dir=work),  # workspace_loader 缺省 None
            SubAgentPolicy(
                configs={"research": SubAgentConfig(name="research",
                                                    description="检索类")},
                subagent_system_template="SYS {name} / {description}",
                global_prompts={"instructions_template": TYPE_TPL,
                                "reminder_templates": dict(TYPE_REMINDER)}))
        system, sub_ctx, sub_loop, *_ = build_child(mgr, "research")
        # 未注入装载器 ⇒ 不注入指令、不建 watcher（＝本卡之前行为）
        assert system == "SYS research / 检索类", system
        assert "TYPETPL|" not in sub_ctx._system_message
        assert child_watchers(sub_loop) == []

        # 装载器契约直测（产品工厂）：渲染文本 + 监视路径
        loader = _make_workspace_loader([Path(work) / "AGENTS.md"])
        text, watched = loader(work, TYPE_TPL)
        assert "TYPETPL|" in text and AGENTS_MD in text, text
        assert (Path(work) / "AGENTS.md").resolve() in [Path(p).resolve() for p in watched]
        # template=None ⇒ 平台默认格式（"Instructions from: {path}"）不变
        text2, watched2 = loader(work, None)
        assert "Instructions from: " in text2 and AGENTS_MD in text2, text2
        assert watched2, watched2
        os.remove(os.path.join(work, "AGENTS.md"))
        text3, watched3 = loader(work, None)
        # 0.46：候选路径始终监视（删除后仍保留——deleted 提醒）；渲染不含正文
        assert AGENTS_MD not in text3, text3
        assert (Path(work) / "AGENTS.md").resolve() in [Path(p).resolve() for p in watched3]

        # P3：编码策略显式注入子实例 loader（GBK 配置后可渲染中文）。
        gbk_file = Path(work) / "AGENTS_GBK.md"
        gbk_file.write_bytes("# 银河子实例编码\n".encode("gbk"))
        encoded_loader = _make_workspace_loader([gbk_file], ("gbk",))
        gbk_text, _ = encoded_loader(work, None)
        assert "银河子实例编码" in gbk_text, gbk_text
        plain_text, _ = _make_workspace_loader([gbk_file])(work, None)
        assert "银河子实例编码" not in plain_text, plain_text
    print("✅ 判据 5：缺省（无装载器）＝本卡之前行为；装载器契约（渲染/监视/编码）直测通过")


# ============================================================
# 判据 6（G7）：子实例前缀稳定
# ============================================================

def test_child_prefix_deterministic_and_stable():
    with tempfile.TemporaryDirectory() as work:
        result = assemble(work)
        mgr = result.subagent_mgr
        _s1, ctx1, loop1, *_ = build_child(mgr, "research")
        _s2, ctx2, loop2, *_ = build_child(mgr, "research")
        # 同一条件下重复构建 ⇒ 逐字节相同（注入是确定性的装配期计算）
        assert ctx1._system_message == ctx2._system_message
        assert ctx1._system_message is not ctx2._system_message
        # 前缀稳定：无文件变化时 watcher 逐轮返回 None（不改 system）
        before = ctx1._system_message
        w = child_watchers(loop1)[0]
        for _ in range(3):
            assert w.before_llm_call(HookContext(), []) is None
        assert ctx1._system_message == before
        # 父会话仍逐字节不变
        assert "TYPETPL|" not in result.session.system_message
    print("✅ G7：子实例前缀确定性 + 稳定（无变化逐轮无提醒；父 system 不变）")


if __name__ == "__main__":
    tests = [
        test_child_system_contains_rendered_instructions,
        test_parent_not_polluted_by_child_workspace_injection,
        test_agent_level_instructions_template_adopted_by_child,
        test_child_reminder_templates_consumed_by_child_watcher,
        test_no_loader_keeps_prior_behavior,
        test_child_prefix_deterministic_and_stable,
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
        print(f"\nW0-3 判据: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\nW0-3 判据全部通过 ✅（{len(tests)} 项）")
