#!/usr/bin/env python3
"""0.50.0 Phase 2：智能体字段注册表 + 合并状态机（PLAN-000351）。

覆盖 OUT-000521 的语义核心：
1. 字段注册表：state / override / extend / policy / replace / section 六策略；
2. 键对齐：`[agent] max_turns` / `[prompts].loop_messages` /
   `[model_calls.summarize].prompt_user` / tools·skills·mcp·hooks section 形状；
3. `[prompts]`：未提供 = 全局；提供 = **整表覆盖**；
   `[model_calls]`：未提供/空表 = 全局；提供 = **section 级精准覆盖**；
4. 路径 normalize-then-merge（main→work_dir / agent→preset dir，先绝对化
   再合并；tools.paths / skills.directories / hooks.paths 去重；
   `[[mcp.servers]]` 按 name）；
5. sampling 七字段 override 非 None；
6. scoped schema：未知键 fail-visible（不维护已删除键清单）；
   内联 `[agents.<name>]` fail-visible。

运行：python tests/test_agent_config_merge.py
"""

import os
import sys
import tempfile
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

from deeparche.product.orch.agent_config import (  # noqa: E402
    AGENT_FIELD_SPECS,
    FIELD_BY_PATH,
    MODEL_CALL_KEYS,
    SAMPLING_KEYS,
    AgentConfigError,
    merge_agent_config,
    validate_agent_sections,
    validate_agents_section,
    validate_model_calls_table,
)
from deeparche.product.orch.agents import (  # noqa: E402
    AgentPreset,
    load_preset,
    preset_to_subagent_config,
    resolve_agent_prompts,
)


def _paths(work: str, preset: str) -> tuple[str, str]:
    w = Path(work).resolve()
    p = Path(preset).resolve()
    return str(w), str(p)


def test_registry_strategies_cover_fields():
    """注册表：六策略均存在；路径唯一；新字段只需加 FieldSpec。"""
    strategies = {spec.strategy for spec in AGENT_FIELD_SPECS}
    assert strategies == {"state", "override", "extend", "policy", "replace",
                          "section"}, strategies
    paths = [spec.path for spec in AGENT_FIELD_SPECS]
    assert len(paths) == len(set(paths)), "FieldSpec.path 必须唯一"
    assert FIELD_BY_PATH[("agent", "max_turns")].strategy == "override"
    assert FIELD_BY_PATH[("prompts",)].strategy == "replace"
    assert FIELD_BY_PATH[("model_calls",)].strategy == "section"
    assert FIELD_BY_PATH[("tools", "policy")].strategy == "policy"
    for key in SAMPLING_KEYS:
        assert FIELD_BY_PATH[("agent", key)].strategy == "override", key
    print("✅ 字段注册表：六策略 / 路径唯一 / sampling 七字段 override")


def test_state_and_override_semantics():
    """state 仅 supplement（缺省默认）；override 非 None 覆盖（0 也算提供）。"""
    with tempfile.TemporaryDirectory() as td:
        work, preset = _paths(td, os.path.join(td, "preset"))
        base = {"agent": {"name": "MAIN", "max_turns": 10,
                          "temperature": 0.9, "stop": ["<end>"]}}
        agent = {"agent": {"name": "AGENT", "description": "D",
                           "mode": "primary", "execution_mode": "sync",
                           "persistent": False, "max_turns": 0,
                           "temperature": 0.0, "top_p": 0.5}}
        merged = merge_agent_config(base, agent, work_dir=work,
                                    preset_dir=preset)
        a = merged["agent"]
        assert a["name"] == "AGENT" and a["description"] == "D"
        assert a["mode"] == "primary" and a["execution_mode"] == "sync"
        assert a["persistent"] is False
        assert a["max_turns"] == 0, "0 是显式提供（override 非 None）"
        assert a["temperature"] == 0.0, "0.0 是显式提供"
        assert a["top_p"] == 0.5
        assert a["stop"] == ["<end>"], "未提供 → 继承 base"
        # state 缺省（base 的 name 不被继承）
        merged2 = merge_agent_config(base, {}, work_dir=work,
                                     preset_dir=preset)
        assert merged2["agent"]["name"] == "", "state 缺省 → 默认，不继承 base"
        assert merged2["agent"]["mode"] == "all"
        assert merged2["agent"]["max_turns"] == 10
    print("✅ state（仅 supplement）+ override（非 None，含 0）")


def test_extend_paths_normalize_and_dedupe():
    """先绝对化再合并：main→work_dir / agent→preset；去重 identity 稳定。"""
    with tempfile.TemporaryDirectory() as td:
        work, preset = _paths(td, os.path.join(td, "preset"))
        shared = os.path.join(work, "shared")
        base = {"tools": {"paths": ["a.toml", shared]},
                "skills": {"directories": ["skills/g"]},
                "hooks": {"paths": ["hooks.py:GlobalHook"]}}
        agent = {"tools": {"paths": ["./a2.toml", shared]},
                 "skills": {"directories": ["../preset/skills/a"]},
                 "hooks": {"paths": ["hooks2.py:AgentHook",
                                     "hooks2.py:AgentHook"]}}
        merged = merge_agent_config(base, agent, work_dir=work,
                                    preset_dir=preset)
        tools = merged["tools"]["paths"]
        assert tools[0] == str(Path(work) / "a.toml")
        assert tools[1] == shared
        assert tools[2] == str(Path(preset) / "a2.toml")
        assert len(tools) == 3, f"shared 绝对路径必须去重: {tools}"
        assert merged["skills"]["directories"] == [
            str(Path(work) / "skills" / "g"),
            str(Path(preset) / "skills" / "a")]
        hooks = merged["hooks"]["paths"]
        assert len(hooks) == 2, f"同文件同类 hook 去重: {hooks}"
        assert hooks[0] == f"{Path(work) / 'hooks.py'}:GlobalHook"
        assert hooks[1] == f"{Path(preset) / 'hooks2.py'}:AgentHook"
        # replace：只用 supplement
        agent_replace = {"tools": {"paths": ["only.toml"],
                                   "paths_mode": "replace"}}
        merged_r = merge_agent_config(base, agent_replace, work_dir=work,
                                      preset_dir=preset)
        assert merged_r["tools"]["paths"] == [str(Path(preset) / "only.toml")]
        assert merged_r["tools"]["paths_mode"] == "replace"
    print("✅ 路径 normalize-then-merge + 去重 + replace 模式")


def test_mcp_servers_by_name():
    """`[[mcp.servers]]`：extend 按 name 覆盖；replace 整表。"""
    with tempfile.TemporaryDirectory() as td:
        work, preset = _paths(td, os.path.join(td, "p"))
        base = {"mcp": {"servers": [
            {"name": "a", "command": ["base-a"]},
            {"name": "b", "command": ["base-b"]}]}}
        agent = {"mcp": {"servers": [
            {"name": "b", "command": ["agent-b"]},
            {"name": "c", "command": ["agent-c"]}]}}
        merged = merge_agent_config(base, agent, work_dir=work,
                                    preset_dir=preset)
        names = [s["name"] for s in merged["mcp"]["servers"]]
        assert names == ["a", "b", "c"], names
        assert merged["mcp"]["servers"][1]["command"] == ["agent-b"]
        merged_r = merge_agent_config(
            base, {"mcp": {"servers_mode": "replace",
                           "servers": [{"name": "c", "command": ["x"]}]}},
            work_dir=work, preset_dir=preset)
        assert [s["name"] for s in merged_r["mcp"]["servers"]] == ["c"]
    print("✅ [[mcp.servers]] 按 name 合并 / replace")


def test_policy_merge():
    """`[tools.policy]` 六字段按 DEC-000096 合并（exclude 并集；only 交集）。"""
    with tempfile.TemporaryDirectory() as td:
        work, preset = _paths(td, os.path.join(td, "p"))
        base = {"tools": {"policy": {"exclude_tools": ["a"]}}}
        agent = {"tools": {"policy": {"only_tools": ["x", "y"],
                                       "exclude_tools": ["b"]}}}
        merged = merge_agent_config(base, agent, work_dir=work,
                                    preset_dir=preset)
        pol = merged["tools"]["policy"]
        assert pol.only_tools == ("x", "y"), pol
        assert set(pol.exclude_tools) == {"a", "b"}, pol
    print("✅ [tools.policy] 合并（only 交集 / exclude 并集）")


def test_prompts_replace_model_calls_sections():
    """`[prompts]` 整表 replace；`[model_calls]` section 级精准覆盖。"""
    with tempfile.TemporaryDirectory() as td:
        work, preset = _paths(td, os.path.join(td, "p"))
        base = {
            "prompts": {"framework_prompt": "G",
                        "loop_messages": {"m": "G"}},
            "model_calls": {
                "summarize": {"prompt_user": "GS", "provider": "gp"},
                "title": {"enabled": True, "model": "gm"},
                "reviewer": {"enabled": True, "provider": "gr",
                             "backend": "llm"},
            },
        }
        absent = merge_agent_config(base, {"agent": {"mode": "all"}},
                                    work_dir=work, preset_dir=preset)
        assert absent["prompts"] == base["prompts"]
        assert absent["model_calls"] == base["model_calls"]

        # [prompts] 仍是整表 replace；model_calls 未提供 → 全局
        partial = merge_agent_config(
            base, {"prompts": {"title_prompt": "A"}},
            work_dir=work, preset_dir=preset)
        assert partial["prompts"] == {"title_prompt": "A"}, partial["prompts"]
        assert partial["model_calls"] == base["model_calls"]

        # [model_calls] 空表 → 继承全局（不是清空）
        empty = merge_agent_config(
            base, {"prompts": {}, "model_calls": {}},
            work_dir=work, preset_dir=preset)
        assert empty["prompts"] == {}, "prompts 空表仍是整表 replace"
        assert empty["model_calls"] == base["model_calls"]

        # reviewer-only：不影响 summarize/title
        reviewer_only = merge_agent_config(
            base, {"model_calls": {"reviewer": {
                "enabled": False, "backend": "discriminator",
                "uncertain_band": [0.2, 0.8], "instructions": "允许？"}}},
            work_dir=work, preset_dir=preset)
        mc = reviewer_only["model_calls"]
        assert mc["summarize"] == base["model_calls"]["summarize"], mc
        assert mc["title"] == base["model_calls"]["title"], mc
        assert mc["reviewer"]["backend"] == "discriminator", mc
        assert "provider" not in mc["reviewer"], "section 内不继承全局字段"

        # summarize-only：不影响 title/reviewer
        summarize_only = merge_agent_config(
            base, {"model_calls": {"summarize": {"prompt_user": "AS"}}},
            work_dir=work, preset_dir=preset)
        mc2 = summarize_only["model_calls"]
        assert mc2["summarize"] == {"prompt_user": "AS"}, mc2
        assert mc2["title"] == base["model_calls"]["title"], mc2
        assert mc2["reviewer"] == base["model_calls"]["reviewer"], mc2

        # 空 section 是显式覆盖 → 该 Spec 走默认，不继承全局 section
        empty_section = merge_agent_config(
            base, {"model_calls": {"title": {}}},
            work_dir=work, preset_dir=preset)
        assert empty_section["model_calls"]["title"] == {}, empty_section
        assert empty_section["model_calls"]["summarize"] == \
            base["model_calls"]["summarize"]
        assert base["model_calls"]["title"]["enabled"] is True, "入参零改写"
    print("✅ [prompts] 整表 replace；[model_calls] section 覆盖（含空表/空 section）")


def test_model_call_keyset_and_types():
    """agent 级 MODEL_CALL_KEYS = handler 完整键集；类型/枚举 fail-visible。"""
    assert set(MODEL_CALL_KEYS) == {
        "enabled", "provider", "model", "api_key",
        "prompt_system", "prompt_user", "prompt_system_file", "prompt_user_file",
        "fallback", "no_response_timeout_s", "max_tokens", "max_retries",
        "thinking", "thinking_effort",
        "backend", "uncertain_band", "instructions",
    }, MODEL_CALL_KEYS
    validate_model_calls_table({"reviewer": {
        "enabled": True,
        "provider": "p",
        "model": "m",
        "api_key": "${K}",
        "prompt_system": "S",
        "prompt_user": "U {tool}",
        "fallback": ["p2"],
        "no_response_timeout_s": 180,
        "max_tokens": 256,
        "max_retries": 3,
        "thinking": True,
        "thinking_effort": "high",
        "backend": "discriminator",
        "uncertain_band": [0.30, 0.70],
        "instructions": "是否应允许？",
    }})
    validate_model_calls_table({"title": {
        "prompt_system_file": "s.md",
        "prompt_user_file": "u.md",
    }})
    bad_sections = [
        {"backend": "other"},
        {"uncertain_band": [0.8, 0.2]},
        {"uncertain_band": [0.2]},
        {"uncertain_band": ["low", 0.8]},
        {"uncertain_band": [0.0, 1.2]},
        {"instructions": 1},
        {"fallback": "p2"},
        {"fallback": [1]},
    ]
    for section in bad_sections:
        try:
            validate_model_calls_table({"reviewer": section})
            raise AssertionError(f"应 fail-visible: {section}")
        except AgentConfigError:
            pass
    print("✅ MODEL_CALL_KEYS 17 键 + backend/band/instructions/fallback 类型校验")


def test_model_call_old_prompt_keys_fail_visible():
    """旧 prompt/prompt_file 不在键集 → AgentConfigError（错误含新键名）。"""
    for old in ({"prompt": "x"}, {"prompt_file": "x.md"}):
        try:
            validate_model_calls_table({"reviewer": old})
        except AgentConfigError as exc:
            assert "prompt_system" in str(exc) and "prompt_user" in str(exc), exc
        else:
            raise AssertionError(f"旧键应 fail-visible: {old}")
    print("✅ 旧 prompt/prompt_file 在 agent/preset 层 fail-visible（新键可见）")


def test_agent_preset_reviewer_discriminator_keys():
    """agent.toml `[model_calls.reviewer]` 判别型字段可加载并进入 effective。"""
    with tempfile.TemporaryDirectory() as td:
        preset_dir = Path(td) / "agents" / "rev"
        preset_dir.mkdir(parents=True)
        (preset_dir / "agent.toml").write_text(
            '[agent]\nname = "rev"\nmode = "all"\n'
            '[model_calls.reviewer]\n'
            'enabled = true\n'
            'backend = "discriminator"\n'
            'uncertain_band = [0.25, 0.75]\n'
            'instructions = "是否应允许执行这个工具调用？"\n',
            encoding="utf-8")
        preset = load_preset(preset_dir)
        assert preset is not None
        assert preset.model_calls["reviewer"]["backend"] == "discriminator"
        main_cfg = {"model_calls": {
            "title": {"enabled": True},
            "summarize": {"prompt_user": "G"}}}
        effective = preset.effective_config(main_cfg, td)
        mc = effective["model_calls"]
        assert mc["reviewer"]["backend"] == "discriminator", mc
        assert mc["reviewer"]["uncertain_band"] == [0.25, 0.75], mc
        assert mc["title"] == {"enabled": True}, "未出现 section 继承全局"
        assert mc["summarize"] == {"prompt_user": "G"}, mc
    print("✅ agent 级 reviewer 判别型字段加载 + section 覆盖（全局其余继承）")


def test_scoped_schema_fail_visible():
    """owned sections 未知键 fail-visible；动态 [tools.<tool>] 交给 handler。"""
    bad_docs = [
        ({"behavior": {"max_turns": 1}}, "behavior"),
        ({"agent": {"model": "m"}}, "model"),
        ({"agent": {"bogus": 1}}, "bogus"),
        ({"tools": {"allow": ["x"]}}, "allow"),
        ({"tools": {"tool_allowlist": ["x"]}}, "tool_allowlist"),
        ({"skills": {"bogus": 1}}, "bogus"),
        ({"hooks": {"bogus": 1}}, "bogus"),
        ({"mcp": {"bogus": 1}}, "bogus"),
        ({"prompts": {"summary_prompt": "x"}}, "summary_prompt"),
        ({"model_calls": {"summarize": {"bogus": 1}}}, "bogus"),
    ]
    for doc, needle in bad_docs:
        try:
            validate_agent_sections(doc, where="agent.toml")
            raise AssertionError(f"应 fail-visible: {doc}")
        except AgentConfigError as exc:
            assert needle in str(exc), (doc, exc)
    # 动态 [tools.<tool>] 子表允许（handler 自解释）
    validate_agent_sections(
        {"tools": {"my_tool": {"enabled": True}, "paths": []}},
        where="agent.toml")
    # 全局 [agents] 只接受 directories / directories_mode（内联 fail-visible）
    try:
        validate_agents_section({"research": {"description": "x"}})
        raise AssertionError("内联 [agents.<name>] 应 fail-visible")
    except AgentConfigError as exc:
        assert "research" in str(exc) and "未知键" in str(exc), exc
    validate_agents_section({"directories": ["a"], "directories_mode": "extend"})
    print("✅ scoped schema：未知键/内联 agents fail-visible；动态子表放行")


def test_preset_effective_config_and_modes():
    """AgentPreset 携带归一化文档；effective_config 执行合并状态机。"""
    with tempfile.TemporaryDirectory() as td:
        preset_dir = Path(td) / "agents" / "research"
        preset_dir.mkdir(parents=True)
        (preset_dir / "agent.toml").write_text(
            '[agent]\nname = "research"\ndescription = "R"\n'
            'mode = "all"\nmax_turns = 7\ntemperature = 0.2\n'
            '[tools]\npaths = ["tools/a.toml"]\npaths_mode = "extend"\n'
            '[skills]\ndirectories = ["skills/k"]\n'
            '[mcp]\nservers_mode = "replace"\n'
            '[[mcp.servers]]\nname = "kb"\ncommand = ["kb"]\n',
            encoding="utf-8")
        preset = load_preset(preset_dir)
        assert preset is not None and preset.config is not None
        assert preset.max_turns == 7
        assert preset.sampling.temperature == 0.2
        assert preset.tools_mode == "extend"
        assert preset.mcp_mode == "replace"
        assert Path(preset.tools[0]).is_absolute()
        sub = preset_to_subagent_config(preset)
        assert sub is not None
        assert sub.max_turns == 7 and sub.mcp_mode == "replace"
        assert sub.model_calls is None and sub.prompts is None
        main_cfg = {"tools": {"paths": ["main.toml"]},
                    "skills": {"directories": ["main-skill"]},
                    "prompts": {"framework_prompt": "G"},
                    "model_calls": {"summarize": {"prompt_user": "GS"}}}
        effective = preset.effective_config(main_cfg, str(Path(td) / "work"))
        tool_paths = effective["tools"]["paths"]
        assert len(tool_paths) == 2 and Path(tool_paths[0]).name == "main.toml"
        assert effective["prompts"] == {"framework_prompt": "G"}
        assert effective["model_calls"] == {"summarize": {"prompt_user": "GS"}}
    print("✅ AgentPreset 归一化 + effective_config（未提供=全局）")


def test_resolve_agent_prompts_replace_no_key_merge():
    """resolve_agent_prompts：未提供→全局；提供→整表（缺失键不继承）。"""
    global_prompts = {"framework_prompt": "G", "env_block": "G-ENV"}
    assert resolve_agent_prompts(global_prompts, None) == global_prompts
    assert resolve_agent_prompts(global_prompts, {"title_prompt": "A"}) == {
        "title_prompt": "A"}
    assert resolve_agent_prompts(global_prompts, {}) == {}
    try:
        resolve_agent_prompts({}, {"unknown": "x"})
        raise AssertionError("未知 prompt 键应 fail-visible")
    except ValueError as exc:
        assert "unknown" in str(exc)
    print("✅ resolve_agent_prompts：整表 replace / 未知键 fail-visible")


def test_agent_preset_has_no_model_field():
    """D24：AgentPreset / SubAgentConfig 不再有 model（运行期参数保留）。"""
    import dataclasses
    from deeparche.orch.subagent import SubAgentConfig

    assert "model" not in {f.name for f in dataclasses.fields(AgentPreset)}
    assert "model" not in {f.name for f in dataclasses.fields(SubAgentConfig)}
    assert AgentPreset(name="x").model_calls is None
    assert SubAgentConfig(name="x").model_calls is None
    assert AgentPreset(name="x").mode == "all"
    print("✅ AgentPreset/SubAgentConfig 无 model；默认 mode=all")


def test_load_config_rejects_inline_agents():
    """任何配置读取入口：内联 `[agents.<name>]` fail-visible。"""
    from deeparche.product.orch.config import load_config

    with tempfile.TemporaryDirectory() as td:
        d = Path(td) / ".deeparche"
        d.mkdir()
        (d / "deeparche.toml").write_text(
            '[agents.research]\ndescription = "x"\n', encoding="utf-8")
        try:
            load_config(td)
            raise AssertionError("内联 [agents.<name>] 应 fail-visible")
        except AgentConfigError as exc:
            assert "research" in str(exc) and "未知键" in str(exc), exc
    print("✅ load_config 拒绝内联 [agents.<name>]")


def test_resolve_subagent_system_no_synthetic_code():
    """D18：type 表唯一来源 = mode=all 预设；不合成 code 兜底。"""
    from deeparche.product.orch.assembly import resolve_subagent_system

    configs, _ = resolve_subagent_system(
        {}, {"p": AgentPreset(name="p", mode="primary")})
    assert "p" not in configs and "code" not in configs, configs
    configs2, _ = resolve_subagent_system(
        {}, {"code": AgentPreset(name="code", mode="all"),
            "p": AgentPreset(name="p", mode="primary")})
    assert set(configs2) == {"code"}, configs2
    try:
        resolve_subagent_system({"agents": {"research": {"description": "x"}}},
                                {})
        raise AssertionError("内联 [agents.<name>] 应 fail-visible")
    except AgentConfigError as exc:
        assert "research" in str(exc), exc
    print("✅ resolve_subagent_system：仅 mode=all；无合成 code；内联拒绝")


if __name__ == "__main__":
    setup_stdout()
    tests = [
        test_registry_strategies_cover_fields,
        test_state_and_override_semantics,
        test_extend_paths_normalize_and_dedupe,
        test_mcp_servers_by_name,
        test_policy_merge,
        test_prompts_replace_model_calls_sections,
        test_model_call_keyset_and_types,
        test_model_call_old_prompt_keys_fail_visible,
        test_agent_preset_reviewer_discriminator_keys,
        test_scoped_schema_fail_visible,
        test_preset_effective_config_and_modes,
        test_resolve_agent_prompts_replace_no_key_merge,
        test_agent_preset_has_no_model_field,
        test_load_config_rejects_inline_agents,
        test_resolve_subagent_system_no_synthetic_code,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001 —— 跑完再汇总
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    if failed:
        print(f"\n智能体合并状态机测试: {len(tests) - failed}/{len(tests)} 通过")
        sys.exit(1)
    print(f"\n智能体合并状态机测试全部通过 ✅（{len(tests)} 项）")
