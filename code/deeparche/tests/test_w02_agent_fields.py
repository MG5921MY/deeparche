#!/usr/bin/env python3
"""0.50.0 Phase 2：预设目录 = 子代理唯一来源 + [prompts] 整表 / [model_calls] section。

本文件覆盖的判据：
1. 预设目录字段完整到达 SubAgentConfig（无内联 `[agents.<name>]` 通道）
2. 子代理真实链路冒烟（system.md / tool_policy / 智能体级 skills / sampling）
3. 反向断言：父会话不被子代理覆盖污染
4. [prompts] 提供即整表覆盖；[model_calls] 提供即 section 级覆盖；未提供用全局
5. 未知键 fail-visible；旧内联配置 fail-visible

运行：python tests/test_w02_agent_fields.py
"""

import os
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import (  # noqa: E402,F401
    setup_stdout, scratch_path,
)
from deeparche.tests.support.subagent_fixture import with_assembler

from deeparche.core.context import ContextManager  # noqa: E402
from deeparche.core.loop import AgentLoop  # noqa: E402
from deeparche.core.tools import ToolRegistry  # noqa: E402
from deeparche.core.types import StreamEvent as SE, Usage  # noqa: E402
from deeparche.product.orch.approval import make_checker  # noqa: E402
from deeparche.orch.subagent import (  # noqa: E402
    SubAgentConfig,
    SubAgentDeps,
    SubAgentManager,
    SubAgentPolicy,
)
from deeparche.product.orch.agents import (  # noqa: E402
    PROMPT_KEYS,
    discover_presets,
    load_preset,
    preset_to_subagent_config,
    resolve_agent_prompts,
)

# 预设目录通道必须完整到达的字段
NEW_FIELDS = ["system_prompt", "tool_policy", "skills", "tools", "mcp",
              "model_calls", "sampling", "prompts",
              "tools_mode", "skills_mode", "mcp_mode", "hooks_mode"]

# 预设目录极限载荷（agent.toml section 形状）
PRESET_TOML = """[agent]
name = "research"
description = "检索类"
mode = "all"
persistent = false
max_turns = 7
temperature = 0.42

[skills]
directories = ["skills/kb"]
directories_mode = "extend"

[tools]
paths = ["tools/kb.toml"]
paths_mode = "replace"

[hooks]
paths = ["hooks.py:MyHook"]
paths_mode = "extend"

[[mcp.servers]]
name = "kb-mcp"
command = ["kb-server"]

[tools.policy]
only_tools = ["read"]
exclude_tools = ["shell_execute"]

[prompts]
title_prompt = "预设标题提示词"
env_block = "预设环境块"
loop_messages = { max_turns_reached = "预设轮次用尽 {max_turns}" }

[model_calls.summarize]
prompt_user = "预设摘要提示词"
"""


# ============================================================
# 脚手架
# ============================================================

class ScriptedLLM:
    """脚本化 MockLLM（与 test_subagent.py::ScriptedLLM 同契约）。"""

    def __init__(self, text="子代理最终回答"):
        self._text = text

    def stream(self, messages, tools=None, capabilities=None):
        yield SE(type="text", delta=self._text)
        yield SE(type="done", usage=Usage(input_tokens=10, output_tokens=5))


def write(work: str, rel: str, content: str) -> None:
    path = os.path.join(work, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(content)


def make_registry() -> ToolRegistry:
    """父工具面：read（只读）+ shell_execute（高危）。"""
    registry = ToolRegistry()
    registry.add(
        name="read", description="读取文件", read_only=True,
        parameters={"type": "object", "properties": {"path": {"type": "string"}},
                    "required": ["path"]},
        fn=lambda path: f"内容: {path}", risk_level="low", path_args=("path",))
    registry.add(
        name="shell_execute", description="执行 shell", executes_code=True,
        parameters={"type": "object",
                    "properties": {"command": {"type": "string"}},
                    "required": ["command"]},
        fn=lambda command: f"输出: {command}", risk_level="high",
        resource_args={"command": "cmd"})
    return registry


def make_parent(configs, loader=None, global_prompts=None):
    """(parent_loop, registry, manager)——父注册表供子视图 clone。"""
    registry = make_registry()
    safety = make_checker(scratch_path("w02_wd_"), require_approval=False,
                           include_user=False)
    context = ContextManager(system_message="父系统消息（缓存红线锚点）")
    loop = AgentLoop(llm=ScriptedLLM("父回答"), context=context, tools=registry,
                     safety_checker=safety)
    manager = SubAgentManager(
        with_assembler(parent_loop=loop, parent_registry=registry,
                     work_dir=scratch_path("w02_wd_"),
                     agent_instance_loader=loader),
        SubAgentPolicy(configs=configs, global_prompts=global_prompts))
    return loop, registry, manager


def capture_child(manager):
    """包装 `_phase_build_child` 捕获子实例（返回 captured dict）。"""
    captured: dict = {}
    original = manager._phase_build_child

    def _capture(*args, **kwargs):
        out = original(*args, **kwargs)
        captured["system"] = out.system
        captured["loop"] = out.loop
        captured["tools"] = out.tools
        return out

    manager._phase_build_child = _capture
    return captured


# ============================================================
# 判据 1：三通道字段同构（逐一比对——7 类此前全丢弃）
# ============================================================

def test_preset_channel_fields_and_inline_removed():
    """预设目录通道字段完整；内联 `[agents.<name>]` 已删除（fail-visible）。"""
    with tempfile.TemporaryDirectory() as work:
        write(work, "agents/research/agent.toml", PRESET_TOML)
        write(work, "agents/research/system.md", "预设倾向文本")

        preset = load_preset(Path(work) / "agents" / "research")
        assert preset is not None, "预设应可加载"
        cfg = preset_to_subagent_config(preset)
        assert cfg is not None, "mode=all 应产出 SubAgentConfig"

        missing = [f for f in NEW_FIELDS if not hasattr(cfg, f)]
        assert not missing, f"SubAgentConfig 缺字段: {missing}"

        assert cfg.system_prompt == "预设倾向文本"
        assert cfg.tool_policy is not None
        assert cfg.tool_policy.only_tools == ("read",)
        assert cfg.tool_policy.exclude_tools == ("shell_execute",)
        # 路径 normalize-then-merge：SubAgentConfig 收到绝对化路径
        assert len(cfg.skills) == 1 and Path(cfg.skills[0]).is_absolute()
        assert Path(cfg.skills[0]).name == "kb"
        assert len(cfg.tools) == 1 and Path(cfg.tools[0]).is_absolute()
        assert cfg.tools_mode == "replace" and cfg.skills_mode == "extend"
        assert cfg.hooks and Path(cfg.hooks[0].rsplit(":", 1)[0]).is_absolute()
        assert cfg.mcp and cfg.mcp[0].get("name") == "kb-mcp", cfg.mcp
        assert cfg.model_calls["summarize"]["prompt_user"] == "预设摘要提示词"
        assert cfg.sampling.temperature == 0.42, cfg.sampling
        assert cfg.prompts.get("title_prompt") == "预设标题提示词"
        assert cfg.max_turns == 7
        # 相对路径基准 = 预设目录（绝对化后 base_dir 仍保留供兼容装载器）
        assert cfg.base_dir and cfg.base_dir.endswith("research")

        # 内联 `[agents.<name>]` 解析器已删除：模块导入面不再暴露
        import deeparche.orch.subagent as subagent_mod
        assert not hasattr(subagent_mod, "parse_agent_configs"), \
            "内联 [agents.<name>] 解析器必须删除"
    print("✅ 判据 1：预设目录字段完整到达；内联 [agents.<name>] 已删除")


# ============================================================
# 判据 2：子代理真实链路冒烟
# ============================================================

def test_subagent_system_prompt_reaches_child_system():
    """① system.md 生效——子代理 system 含预设倾向文本；父 system 零变化。"""
    with tempfile.TemporaryDirectory() as work:
        write(work, "agents/research/agent.toml", PRESET_TOML)
        write(work, "agents/research/system.md", "预设倾向文本")
        preset = load_preset(Path(work) / "agents" / "research")
        cfg = preset_to_subagent_config(preset)
        parent_loop, _, manager = make_parent({"research": cfg})
        captured = capture_child(manager)
        parent_system_before = parent_loop.context._system_message

        result = manager.run_subagent("干活", "research")
        assert result.status == "ok", result.output
        assert "预设倾向文本" in captured["system"], captured["system"]
        assert captured["system"].startswith("SYS") or "research" in captured["system"]
        # 判据 3：父 system 字节零变化
        assert parent_loop.context._system_message == parent_system_before
    print("✅ 判据 2①：system.md 到达子代理 system，父 system 字节不变")


def test_subagent_tool_policy_applies_to_child_only():
    """② tool_policy.exclude 生效——被禁工具不在子视图；父注册表零触碰。"""
    from deeparche.product.tools.policy import PolicySpec

    cfg = SubAgentConfig(
        name="research", description="检索",
        tool_policy=PolicySpec(exclude_tools=("shell_execute",)))
    parent_loop, registry, manager = make_parent({"research": cfg})
    captured = capture_child(manager)
    parent_names_before = set(registry.names)
    parent_view_before = set(parent_loop.tools.names)

    result = manager.run_subagent("干活", "research")
    assert result.status == "ok", result.output
    child_names = set(captured["tools"].names)
    assert "read" in child_names, child_names
    assert "shell_execute" not in child_names, child_names
    # 父注册表 / 父视图零触碰
    assert set(registry.names) == parent_names_before
    assert set(parent_loop.tools.names) == parent_view_before
    print("✅ 判据 2②：tool_policy.exclude 从子视图移除 shell_execute，父注册表零触碰")


def test_subagent_agent_level_capabilities_loaded_into_child():
    """③ 智能体级 skills/mcp（声明 → 子实例装载）+ teardown 回收。"""
    seen: dict = {}
    teardowns: list = []

    def loader(loop, registry, sub_cfg, *, work_dir):
        """产品装载器替身：装载一个智能体级工具 + 返回 teardown。"""
        seen["cfg"] = sub_cfg
        seen["work_dir"] = work_dir
        seen["loop_is_child"] = loop is not None
        registry.add(
            name="kb_lookup", description="智能体级工具", read_only=True,
            parameters={"type": "object", "properties": {}}, fn=lambda: "kb 命中")
        teardowns.append(True)

        def _teardown():
            teardowns.append("closed")
        return _teardown

    cfg = SubAgentConfig(name="research", description="检索",
                         skills=["skills/kb"], mcp=[{"name": "kb-mcp"}])
    parent_loop, registry, manager = make_parent({"research": cfg}, loader=loader)
    captured = capture_child(manager)

    result = manager.run_subagent("干活", "research")
    assert result.status == "ok", result.output
    # 装载器收到**子**实例与声明
    assert seen["cfg"].skills == ["skills/kb"]
    assert seen["cfg"].mcp and seen["cfg"].mcp[0]["name"] == "kb-mcp"
    # 智能体级工具进子视图、不进父注册表
    assert "kb_lookup" in set(captured["tools"].names)
    assert "kb_lookup" not in set(registry.names), "智能体级工具不得污染父注册表"
    # teardown 已由 close 调用
    assert teardowns == [True, "closed"], teardowns
    print("✅ 判据 2③：智能体级 skills/mcp 装载进子视图，父注册表零触碰；teardown 已回收")


def test_subagent_sampling_applied_without_parent_pollution():
    """④ sampling 生效——子实例换用**独立** LLM；父 llm 对象零触碰。"""
    from deeparche.llm.adapter import SamplingConfig
    from deeparche.orch.providers import build_llm_client

    parent_llm = build_llm_client(
        protocol="compatible", base_url="https://x", api_key="k",
        model="m-parent", sampling=SamplingConfig(temperature=0.9))
    parent_llm_before = parent_llm.adapter.sampling
    cfg = SubAgentConfig(name="research", description="检索",
                         sampling=SamplingConfig(temperature=0.01))
    _, _, manager = make_parent({"research": cfg})

    pa = parent_llm.adapter
    got = manager._apply_model_override(parent_llm, pa, None, cfg, None)
    assert got is not parent_llm, "智能体级 sampling 必须产出独立 LLM（父 adapter 零触碰）"
    assert got.adapter.sampling.temperature == 0.01, got.adapter.sampling
    # 判据 3：父 LLM 采样未被改动
    assert parent_llm.adapter.sampling is parent_llm_before
    assert parent_llm.adapter.sampling.temperature == 0.9
    print("✅ 判据 2④ + 判据 3：sampling 覆盖子实例、父 LLM 采样值零变化")


# ============================================================
# 判据 3：反向断言（父会话不受子代理覆盖影响）
# ============================================================

def test_parent_not_polluted_by_child_overrides():
    """父 system / 父工具集 / 父摘要器 均不因子代理覆盖而改变。"""
    summary_calls: list = []

    def loader(loop, registry, sub_cfg, *, work_dir):
        summary_calls.append((sub_cfg.model_calls or {}).get(
            "summarize", {}).get("prompt_user"))
        return None

    from deeparche.product.tools.policy import PolicySpec

    cfg = SubAgentConfig(name="research", description="检索",
                         model_calls={"summarize": {"prompt_user": "子代理摘要提示词"}},
                         system_prompt="子倾向",
                         # 非空能力触发装配侧 loader（本测试只观察生效 cfg）
                         tools=["preset_tool.toml"],
                         tool_policy=PolicySpec(exclude_tools=("shell_execute",)))
    parent_loop, registry, manager = make_parent({"research": cfg}, loader=loader)
    captured = capture_child(manager)

    from deeparche.core.compaction import CompactionPolicy
    parent_summarizer = CompactionPolicy(llm_client=ScriptedLLM()).summarizer
    parent_loop.compaction = CompactionPolicy(llm_client=ScriptedLLM())
    parent_summarizer = parent_loop.compaction.summarizer

    parent_system = parent_loop.context._system_message
    parent_tools = set(registry.names)

    result = manager.run_subagent("干活", "research")
    assert result.status == "ok", result.output

    assert summary_calls == ["子代理摘要提示词"], summary_calls
    # 父摘要器实例与父 system / 父工具集零变化
    assert parent_loop.compaction.summarizer is parent_summarizer
    assert parent_loop.context._system_message == parent_system
    assert set(registry.names) == parent_tools
    # 子实例有独立 compaction 对象（clone）——不共享状态
    assert captured["loop"].compaction is not parent_loop.compaction
    print("✅ 判据 3：父 system/工具集/摘要器均未被子代理覆盖污染")


# ============================================================
# 判据 4：[prompts] 逐键智能体级覆盖（全键）
# ============================================================

def test_prompts_all_keys_overridable_per_key():
    """D25：智能体提供 `[prompts]` = 整表覆盖（全键；不做 key merge）。"""
    assert len(PROMPT_KEYS) == 14, PROMPT_KEYS
    global_prompts = {k: f"GLOBAL::{k}" for k in PROMPT_KEYS}
    agent_prompts = {k: f"AGENT::{k}" for k in PROMPT_KEYS}
    global_prompts["system"] = {"order": ["shell_notes"]}
    agent_prompts["system"] = {"order": ["identity"]}
    global_prompts["loop_messages"] = {"m": "GLOBAL"}
    global_prompts["reminder_templates"] = {"changed": "GLOBAL"}
    global_prompts["inject_messages"] = {"deny_user": "GLOBAL"}
    agent_prompts["loop_messages"] = {"m": "AGENT"}
    agent_prompts["reminder_templates"] = {"changed": "AGENT"}
    agent_prompts["inject_messages"] = {"deny_user": "AGENT"}
    merged = resolve_agent_prompts(global_prompts, agent_prompts)
    for key in PROMPT_KEYS:
        if key in ("system", "loop_messages", "reminder_templates",
                   "inject_messages"):
            assert merged[key] == agent_prompts[key], merged[key]
        else:
            assert merged[key] == f"AGENT::{key}", f"键 {key} 未被智能体级覆盖"
    # 零改写（不外溢）：两个入参保持原值
    assert global_prompts["system"] == {"order": ["shell_notes"]}
    assert agent_prompts["system"] == {"order": ["identity"]}
    # 提供即整表：partial 未声明的键**不继承全局**
    partial = resolve_agent_prompts(global_prompts, {"title_prompt": "A"})
    assert partial == {"title_prompt": "A"}, partial
    # 未提供 ⇒ 全局
    assert resolve_agent_prompts(global_prompts, None) == global_prompts
    print(f"✅ 判据 4：{len(PROMPT_KEYS)} 个 [prompts] 键整表覆盖（未提供=全局；零外溢）")


def test_prompts_unknown_key_fail_visible():
    """未知键 fail-visible（不静默忽略/不告警降级）。"""
    try:
        resolve_agent_prompts({}, {"not_a_key": 1})
        raise AssertionError("智能体级 [prompts] 未知键应 ValueError")
    except ValueError as exc:
        assert "not_a_key" in str(exc) and "未知键" in str(exc), exc
    print("✅ 判据 4：智能体级 [prompts] 未知键 fail-visible")


def test_child_prompts_reach_child_instance():
    """子代理路径：`[prompts]` 整表（loop_messages/system 模板）+
    `[model_calls]` section 级覆盖逐项生效。"""
    global_prompts = {
        "loop_messages": {"max_turns_reached": "全局轮次用尽"},
        "title_prompt": "全局标题提示词",
        "subagent_system_template": "GLOBAL {name} / {description}",
    }
    global_model_calls = {
        "summarize": {"prompt_user": "全局摘要提示词"},
        "title": {"enabled": True},
    }
    cfg = SubAgentConfig(
        name="research", description="检索",
        prompts={
            "loop_messages": {"max_turns_reached": "智能体级轮次用尽"},
            "title_prompt": "智能体级标题提示词",
            "subagent_system_template": "AGENT {name} / {description}",
        },
        model_calls={"summarize": {"prompt_user": "智能体级摘要提示词"}},
        tools=["preset_tool.toml"])  # 非空能力触发装配侧 loader
    loaded: list = []

    def loader(loop, registry, sub_cfg, *, work_dir):
        loaded.append((loop, sub_cfg.model_calls or {}))
        return None

    parent_loop, registry, manager = make_parent(
        {"research": cfg}, loader=loader, global_prompts=global_prompts)
    manager._policy = replace(manager._policy,
                              global_model_calls=global_model_calls)
    captured = capture_child(manager)

    result = manager.run_subagent("干活", "research")
    assert result.status == "ok", result.output
    # subagent_system_template：智能体级覆盖生效于它**创建**的子代理
    assert captured["system"].startswith("AGENT research / 检索"), captured["system"]
    # loop_messages：智能体级覆盖到达子循环
    assert captured["loop"]._messages["max_turns_reached"] == "智能体级轮次用尽", \
        captured["loop"]._messages
    # model_calls：类型出现的 section 覆盖全局；未出现的 title 继承全局
    assert loaded, "子实例 loader 未调用"
    effective_calls = loaded[0][1]
    assert effective_calls["summarize"] == {"prompt_user": "智能体级摘要提示词"}, \
        effective_calls
    assert effective_calls["title"] == {"enabled": True}, \
        f"未出现的 section 应继承全局: {effective_calls}"
    # 父 policy 零改写（不外溢）
    assert manager._policy.global_prompts == global_prompts
    assert manager._policy.global_model_calls == global_model_calls
    print("✅ 判据 4 + 2：子实例的 system 模板/loop_messages/model_calls 逐项生效")


def test_prompts_fallback_to_global_when_absent():
    """类型级未声明 ⇒ 回落全局（缺省路径不回归）。"""
    cfg = SubAgentConfig(name="research", description="检索")
    parent_loop, registry, manager = make_parent(
        {"research": cfg},
        global_prompts={"loop_messages": {"max_turns_reached": "全局轮次用尽"},
                        "subagent_system_template": "GLOBAL {name} / {description}"})
    captured = capture_child(manager)
    result = manager.run_subagent("干活", "research")
    assert result.status == "ok", result.output
    assert captured["system"].startswith("GLOBAL research / 检索"), captured["system"]
    assert captured["loop"]._messages["max_turns_reached"] == "全局轮次用尽"
    print("✅ 判据 4：类型级缺省 ⇒ 回落全局（缺省路径不回归）")


# ============================================================
# 判据 1（预设发现通道端到端）：discover_presets 也带全字段
# ============================================================

def test_discover_presets_carries_fields():
    """统一发现路径（discover_presets）与单目录加载字段一致。"""
    with tempfile.TemporaryDirectory() as work:
        write(work, "agents/research/agent.toml", PRESET_TOML)
        write(work, "agents/research/system.md", "预设倾向文本")
        presets = discover_presets(work, [os.path.join(work, "agents")])
        assert "research" in presets, list(presets)
        preset = presets["research"]
        cfg = preset_to_subagent_config(preset)
        assert cfg.system_prompt == "预设倾向文本"
        assert cfg.tool_policy is not None
        assert cfg.tool_policy.only_tools == ("read",)
        assert len(cfg.skills) == 1 and Path(cfg.skills[0]).is_absolute()
        assert len(cfg.tools) == 1 and Path(cfg.tools[0]).is_absolute()
        assert cfg.model_calls["summarize"]["prompt_user"] == "预设摘要提示词"
        assert cfg.prompts.get("title_prompt") == "预设标题提示词"
    print("✅ 判据 1：discover_presets（统一发现）路径字段与单目录加载一致")


def test_assemble_session_applies_agent_system_order():
    """0.45.8：启动路径应用智能体级 [prompts.system].order（Session.create）。"""
    import shutil

    from deeparche.llm.constants import (
        DEFAULT_MAX_RETRIES as _MR, DEFAULT_TIMEOUT_S as _TO,
    )
    from deeparche.product.orch.agents import AgentPreset
    from deeparche.product.orch.assembly import AssemblyConfig, assemble_session
    from deeparche.product.orch.config import SessionOverrides
    from deeparche.tests._config_fixture import write_config

    order = ("environment", "shell_notes", "identity")
    preset = AgentPreset(
        name="code", description="默认智能体", mode="all",
        system_prompt="ID", prompts={"system": {"order": list(order)}})
    work = tempfile.mkdtemp(prefix="w02order_")
    try:
        write_config(work, "deeparche.toml", "")
        active_spec = type("S", (), {
            "protocol": "compatible", "id": "mock", "base_url": "https://x",
            "api_key": "${MOCK_KEY}", "models": None, "pricing": "x",
            "append_suffix": True, "headers": {},
            "timeout": _TO, "max_retries": _MR, "display": "mock"})()
        result = assemble_session(AssemblyConfig(
            work_dir=work,
            toml_config={},
            args=type("A", (), {"thinking": True, "thinking_effort": None,
                                "image": None, "audio": None, "video": None})(),
            overrides=SessionOverrides(max_turns=5, compact_soft=0.5,
                                       compact_hard=0.8, compact_force=0.9,
                                       compact_tail=16384),
            active_spec=active_spec, api_key="mock-key", start_model="mock-model",
            pricing=None, wait_policy="wait_all",
            media_exts=frozenset(), tools_cfg={},
            prompts_cfg={},
            safety_cfg={},
            register_tools=lambda registry: None,
            subagent_tool_register=None,
            tools_description_base="",
            presets={"code": preset},
            default_preset=preset, start_preset_name="code",
            start_preset=preset,
            agent_prompt_text="", framework_prompt="",
        ))
        assert result.session.system_spec.order == order, \
            result.session.system_spec.order
        system = result.session.system_message
        assert "ID" in system
        assert system.index("Environment:") < system.index("ID"), system[:400]
        print("✅ 启动路径：智能体级 system.order 生效（environment 在 identity 前）")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_assemble_session_applies_agent_prompts_all_keys():
    """判据 4（父路径 live）：`[prompts]` 全键经装配后**逐键**生效。

    live（有可观测消费点）：framework_prompt / tools_description / env_block /
    memory_note_template（→ system 消息）、loop_messages（→ loop 反馈消息）、
    subagent_system_template / title_prompt（→ 子代理 policy）。
    0.45.9：summary_prompt 已从 `[prompts]` 键集移除（全局已删除；智能体级
    [model_calls] section 承载摘要模板，不在本键集）。
    resolution（W0-2 当时**无**子实例侧消费点）：instructions_template /
    reminder_templates——本用例只断言其已并层到达 `global_prompts`。
    注：子实例侧消费点已由 W0-3（2026-10-06）补齐（见
    tests/test_w03_child_workspace.py）；本用例的断言**不随之扩大**
    （此处仍只覆盖"并层到达"这一半）。
    """
    import shutil
    from deeparche.llm.constants import (
        DEFAULT_MAX_RETRIES as _MR, DEFAULT_TIMEOUT_S as _TO,
    )
    from deeparche.product.orch.agents import AgentPreset
    from deeparche.product.orch.assembly import AssemblyConfig, assemble_session
    from deeparche.product.orch.config import SessionOverrides
    from deeparche.tests._config_fixture import write_config

    overrides = {k: f"AGENT::{k}" for k in PROMPT_KEYS}
    globals_ = {k: f"GLOBAL::{k}" for k in PROMPT_KEYS}
    # 0.45.8：system 键是布局表（order），不是文本——用 dict 覆盖；
    # 本用例要验证各文本键仍进 system ⇒ order 用全量（不让布局干扰断言）。
    from deeparche.core.context import DEFAULT_SECTION_ORDER
    overrides["system"] = {"order": list(DEFAULT_SECTION_ORDER)}
    globals_["system"] = {"order": ["identity"]}
    overrides["loop_messages"] = {"max_turns_reached": "AGENT::loop_messages"}
    overrides["reminder_templates"] = {"changed": "AGENT::reminder_templates"}
    overrides["inject_messages"] = {"deny_user": "AGENT::inject_messages"}
    # 模板键须含 {name}/{description} 占位符（SubAgentPolicy 构造期校验）
    overrides["subagent_system_template"] = "AGENT {name} / {description}"
    globals_["loop_messages"] = {"max_turns_reached": "GLOBAL::loop_messages"}
    globals_["reminder_templates"] = {"changed": "GLOBAL::reminder_templates"}
    globals_["inject_messages"] = {"deny_user": "GLOBAL::inject_messages"}
    preset = AgentPreset(name="code", description="默认智能体", mode="all",
                         system_prompt="", prompts=dict(overrides))

    work = tempfile.mkdtemp(prefix="w02asm_")
    try:
        write_config(work, "deeparche.toml", "")
        active_spec = type("S", (), {
            "protocol": "compatible", "id": "mock", "base_url": "https://x",
            "api_key": "${MOCK_KEY}", "models": None, "pricing": "x",
            "append_suffix": True, "headers": {},
            "timeout": _TO, "max_retries": _MR, "display": "mock"})()
        result = assemble_session(AssemblyConfig(
            work_dir=work,
            toml_config={},
            args=type("A", (), {"thinking": True, "thinking_effort": None,
                                "image": None, "audio": None, "video": None})(),
            overrides=SessionOverrides(max_turns=5, compact_soft=0.5,
                                       compact_hard=0.8, compact_force=0.9,
                                       compact_tail=16384),
            active_spec=active_spec, api_key="mock-key", start_model="mock-model",
            pricing=None, wait_policy="wait_all",
            media_exts=frozenset(), tools_cfg={},
            prompts_cfg=dict(globals_),
            safety_cfg={},
            register_tools=lambda registry: None,
            subagent_tool_register=None,
            tools_description_base="",
            presets={"code": preset},
            default_preset=preset, start_preset_name="code",
            start_preset=preset,
            agent_prompt_text="", framework_prompt="",
        ))
        system = result.session.system_message
        policy = result.subagent_mgr._policy

        # live：framework_prompt / tools_description / env_block 进 system；
        # memory_note_template / global_rules 走 workspace user 通道（0.46）
        assert "AGENT::framework_prompt" in system, system[:400]
        assert "AGENT::tools_description" in system, system[:400]
        assert "AGENT::env_block" in system, system[:400]
        assert "AGENT::memory_note_template" not in system
        assert "GLOBAL::framework_prompt" not in system
        _ws = "\n".join(str((e.payload or {}).get("text", ""))
                         for e in result.context.events
                         if getattr(e, "kind", "") == "sys_notice")
        assert "AGENT::memory_note_template" in _ws, _ws[:400]
        assert "AGENT::global_rules" in _ws, _ws[:400]
        # live：loop_messages
        assert result.loop._messages["max_turns_reached"] == "AGENT::loop_messages"
        # live：subagent_system_template / title_prompt（子代理 policy 通道）
        assert policy.subagent_system_template == "AGENT {name} / {description}"
        assert policy.global_title_prompt == "AGENT::title_prompt"
        # 全键并层到达（含 W0-3 之前无子实例消费点的两键——本用例只测并层）
        for key in PROMPT_KEYS:
            assert policy.global_prompts[key] == overrides[key], key
        # 不外溢：全局 toml 配置对象未被改写
        assert globals_ == {
            **{k: f"GLOBAL::{k}" for k in PROMPT_KEYS},
            "system": {"order": ["identity"]},
            "loop_messages": {"max_turns_reached": "GLOBAL::loop_messages"},
            "reminder_templates": {"changed": "GLOBAL::reminder_templates"},
            "inject_messages": {"deny_user": "GLOBAL::inject_messages"}}, globals_
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print(f"✅ 判据 4（父路径 live）：{len(PROMPT_KEYS)} 键中 8 键运行时可见生效，"
          f"另 2 键（instructions_template/reminder_templates）已并层到达 "
          f"global_prompts（子实例侧消费点见 W0-3 的 test_w03_child_workspace）")


if __name__ == "__main__":
    tests = [
        test_preset_channel_fields_and_inline_removed,
        test_subagent_system_prompt_reaches_child_system,
        test_subagent_tool_policy_applies_to_child_only,
        test_subagent_agent_level_capabilities_loaded_into_child,
        test_subagent_sampling_applied_without_parent_pollution,
        test_parent_not_polluted_by_child_overrides,
        test_prompts_all_keys_overridable_per_key,
        test_prompts_unknown_key_fail_visible,
        test_child_prompts_reach_child_instance,
        test_prompts_fallback_to_global_when_absent,
        test_discover_presets_carries_fields,
        test_assemble_session_applies_agent_system_order,
        test_assemble_session_applies_agent_prompts_all_keys,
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
        print(f"\nW0-2 字段同构测试: {len(tests) - failed}/{len(tests)} 通过，"
              f"{failed} 失败")
        sys.exit(1)
    print(f"\nW0-2 子代理字段同构测试全部通过 ✅（{len(tests)} 项）")
