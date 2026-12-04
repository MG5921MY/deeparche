"""会话恢复单源测试（2026-09-14——"产品级单入口"批次）。

覆盖 `build_restore_plan`（纯数据）：规范化/身份别名/倾向链/注入模式/
子代理类型/软回退视图；副作用应用层（apply_llm_settings /
apply_agent_identity）由 test_cli_integration（/sessions resume 与 --task 路径）与
test_product_api（服务面开关）覆盖。
"""

import sys
from pathlib import Path
from types import SimpleNamespace

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402


def _loaded(**over):
    from deeparche.core.context import ContextManager
    from deeparche.core.types import Part, Turn
    from deeparche.orch.transcript import DisplayProjector
    ctx = ContextManager("SYS")
    ctx.ensure_epoch("SYS", [])
    ctx.add_user("hi")
    ctx.add_assistant(Turn(role="assistant", parts=[
        Part(type="tool_call", tool_call_id="c1", tool_name="t",
             tool_arguments={})]))
    ctx.add_tool_result("c1", "t", "r")
    ctx.add_assistant(Turn(role="assistant",
                           parts=[Part(type="text", text="done")]))
    data = {
        "system_prompt": "SYS",
        "transcript": DisplayProjector.project(ctx.events),
        "checkpoint": {},
        "cost_data": {"history": []},
    }
    data.update(over)
    return data


def test_plan_consistency_resume_vs_task():
    """同一会话：/sessions resume 与 --task 共用同一计划（T4：视图只由 RevertEvent 决定）。"""
    from deeparche.product.orch.restore import build_restore_plan

    loaded = _loaded(checkpoint={"revert_stack": [{"target_seq": 2}],
                                 "agent": "code"})
    p1 = build_restore_plan(loaded, session_id="s1")
    p2 = build_restore_plan(loaded, session_id="s1")
    # view_count = 展示消息数（不是回退坐标；回退栈不再截断计划）
    assert p1.view_count == len(p1.messages) == len(p2.messages), p1.view_count
    assert p1.messages == p2.messages and p1.checkpoint == p2.checkpoint
    assert p1.agent_kind == "primary" and p1.agent_name == "code"
    assert p1.cost_data == {"history": []}
    print("✅ 计划一致（/sessions resume 与 --task 仅视图截断语义不同）")


def test_plan_alias_and_prompt_chain():
    """身份别名（build/code/空）+ 倾向链（预设 > [prompts] > 内置）。"""
    from deeparche.product.orch.restore import build_restore_plan

    code_preset = SimpleNamespace(name="code", system_prompt="")
    custom = SimpleNamespace(name="writer", system_prompt="WRITER PROMPT")
    presets = {"code": code_preset, "writer": custom}
    p_alias = build_restore_plan(_loaded(checkpoint={"agent": "build"}),
                                 presets=presets, default_preset=code_preset)
    assert p_alias.agent_name == "build"
    p_custom = build_restore_plan(_loaded(checkpoint={"agent": "writer"}),
                                  presets=presets)
    assert p_custom.prompt_text == "WRITER PROMPT", p_custom.prompt_text
    p_cfg = build_restore_plan(_loaded(checkpoint={"agent": "code"}),
                               presets=presets,
                               prompts_cfg={"framework_prompt": "CFG PROMPT"})
    assert p_cfg.prompt_text == "CFG PROMPT", p_cfg.prompt_text
    p_ghost = build_restore_plan(_loaded(checkpoint={"agent": "ghost"}),
                                 presets=presets, current_prompt_text="CUR")
    assert p_ghost.prompt_text == "CUR", p_ghost.prompt_text
    print("✅ 身份别名 + 倾向链（预设 > [prompts] > 内置；未知保持当前）")


def test_resume_agent_validation_primary_all_only():
    """D17：/sessions resume 只校验预设存在且可作主代理（primary/all）。"""
    from deeparche.product.orch.restore import (
        build_restore_plan,
        resume_agent_error,
    )

    writer = SimpleNamespace(name="writer", mode="all", system_prompt="")
    primary = SimpleNamespace(name="ask", mode="primary", system_prompt="")
    legacy = SimpleNamespace(name="legacy", mode="subagent", system_prompt="")
    presets = {"writer": writer, "ask": primary, "legacy": legacy}

    p = build_restore_plan(_loaded(checkpoint={"agent": "writer"}),
                           presets=presets)
    assert resume_agent_error(p, presets) == ""
    p = build_restore_plan(_loaded(checkpoint={"agent": "ask"}),
                           presets=presets)
    assert resume_agent_error(p, presets) == ""
    p = build_restore_plan(_loaded(checkpoint={"agent": "ghost"}),
                           presets=presets)
    err = resume_agent_error(p, presets)
    assert "不存在" in err, err
    p = build_restore_plan(_loaded(checkpoint={"agent": "legacy"}),
                           presets=presets)
    err = resume_agent_error(p, presets)
    assert "不可作主代理" in err, err
    print("✅ /sessions resume 预设校验（存在 + primary/all；无 subagent 专项）")


def test_resume_subagent_session_uses_primary_path():
    """D17：subagent 会话恢复 = 同一主代理预设激活路径（无专项分支）。"""
    from deeparche.product.orch import agents as agents_mod
    from deeparche.product.orch.restore import (
        apply_agent_identity,
        build_restore_plan,
    )

    writer = SimpleNamespace(name="writer", mode="all",
                             system_prompt="WRITER")
    presets = {"writer": writer}
    plan = build_restore_plan(
        _loaded(checkpoint={"agent_type": "subagent", "agent": "writer"}),
        presets=presets)
    assert plan.agent_kind == "subagent", plan.agent_kind
    calls: list[str] = []
    orig = agents_mod.activate_agent_capabilities

    def _fake(loop, components, target, master_tools, **kw):
        calls.append(target.name)
        return "PRIMARY-VIEW"

    agents_mod.activate_agent_capabilities = _fake
    try:
        components = SimpleNamespace(
            agent_state=SimpleNamespace(scope="current"))
        view, prompt, activated = apply_agent_identity(
            plan, loop=SimpleNamespace(tools="OLD"), components=components,
            master_tools=object(), presets=presets, work_dir=".")
    finally:
        agents_mod.activate_agent_capabilities = orig
    assert calls == ["writer"], calls
    assert view == "PRIMARY-VIEW" and activated is writer
    assert prompt == "WRITER"
    print("✅ subagent 会话 /sessions resume 走统一主代理路径（无 subagent 专项分支）")



if __name__ == "__main__":
    setup_stdout()
    for fn in (test_plan_consistency_resume_vs_task,
               test_plan_alias_and_prompt_chain,
               test_resume_agent_validation_primary_all_only,
               test_resume_subagent_session_uses_primary_path):
        fn()
    print("恢复计划测试通过 ✅")
