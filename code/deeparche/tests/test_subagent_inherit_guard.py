#!/usr/bin/env python3
"""R4-1／R4-2 子代理构造面守卫（2026-09-16 立／2026-09-18 R4-2 更新）。

背景：
- R4-1（2026-09-16）：锁定"父 → 嵌套子 manager"继承面——此前嵌套手抄
  全参传递，已有漏传先例（append_suffix/headers/timeout/max_retries）。
- R4-2（2026-09-18）：构造收口为 `SubAgentDeps` + `SubAgentPolicy`（frozen）
  ——嵌套改用 `dataclasses.replace` **只改差异字段**（手抄漏传结构性免疫）。
  本守卫随之转向**分类完备性**：Deps/Policy 每个字段必须在
  INHERITED（嵌套同值）或 LEVEL_DIFF（允许差异——附理由）中登记——
  **新增字段不登记即红**（强制做继承决策，而不是静默继承或漏改）。

两层防线：
1. 结构完备性：`dataclasses.fields(SubAgentDeps/Policy)` 与登记表全等；
2. 运行时等价：真实调用 `_phase_build_child`（嵌套构造唯一真实路径）——
   继承字段逐一相等；差异字段显式断言（depth+1 / parent_loop / ...）。

白名单变更纪律：新增允许差异必须写明理由（为何不该继承）。

运行：python tests/test_subagent_inherit_guard.py
"""

import sys
from dataclasses import fields
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401
from deeparche.tests.support.subagent_fixture import with_assembler

from deeparche.core.context import ContextManager  # noqa: E402
from deeparche.core.loop import AgentLoop  # noqa: E402
from deeparche.core.tools import ToolRegistry  # noqa: E402
from deeparche.orch.providers import ProviderSpec  # noqa: E402
from deeparche.orch.subagent import (  # noqa: E402
    SubAgentConfig,
    SubAgentDeps,
    SubAgentManager,
    SubAgentPolicy,
)

# ------------------------------------------------------------------
# 登记表（R4-2：Deps/Policy 字段分类）
# ------------------------------------------------------------------
# Deps —— 必须继承（嵌套同值）
DEPS_INHERITED: set[str] = {
    "session_mgr", "providers", "toml_config",
    "cost_presets", "active_spec", "snapshot_recorder", "snapshot_begin",
    "hooks_loader",
    "tool_register", "work_dir",
    # W0-2（2026-10-06）：智能体级实例装载器——产品装载器在**每一层**都适用
    # （孙代理同样要能装载自己类型的 skills/tools/mcp/summary_prompt）
    "agent_instance_loader",
    # W0-3（2026-10-06）：工作区指令装载器——同样在**每一层**都适用
    # （孙代理同样要有工作区指令 `[prompts].instructions_template` 与指令
    # 文件提醒 `reminder_templates`——它自己的 ContextManager 也需要这两样）
    "workspace_loader",
    # T3-P1（2026-10-10）：审批审计回调——产品实现、orch 只调用；**每一层**都适用
    # （孙代理的审批超时同样要落审同一份 audit.log——不继承则嵌套层超时
    # 与"被拒"同形，下游按 decision 过滤会漏）
    "approval_audit",
    # F3（2026-10-13）：子实例产品工具面装配器——**每一层**都适用
    # （孙代理同样要按**自己的**会话装配工具面；不继承则嵌套层退回 clone
    # ⇒ 会话级工具状态落进祖父会话）
    "child_tools_assembler",
    # P3（2026-10-22）：会话装配器（唯一实现 product）——每一层共用同一实例
    "assembler",
    # 0.50.0 Phase 3：子实例 scoped registry 构建器——每一层都适用
    # （孙代理同样按自己的 effective policy 构建 scoped registry）。
    "capability_scope_builder",
    # 0.50.0 Phase 4（I6）：能力底 = 根定义池——每一层必须是同一份定义池；
    # 嵌套时 parent_registry 会退化为父视图，定义池不得随之退化。
    "definition_pool",
    # P7.7：父 effective 审批策略/来源/child checker builder 必须逐层继承
    # （嵌套孙代理同样继承同一会话策略；不得在深一层回落 ask/full）。
    "parent_approval_mode", "parent_approval_source",
    "approval_work_dir", "approval_parent_work_dir",
    "approval_checker_builder", "approval_policy_getter",
    # P1 R2（PLAN-000523）：子代理 live feed 注册 sink——嵌套层必须共用同一
    # sink（孙代理同样经注入 sink 注册到同一 Host；orch 不 import product）。
    "live_feed_sink",
}
# Deps —— 允许/必须差异（每项必须给理由——不继承是设计，不是漏传）
DEPS_LEVEL_DIFF: dict[str, str] = {
    # M1.1：嵌套 manager 归属本层子会话 scope（不是父 scope）
    "scope": "子 scope 的 parent = 本层 scope；owner 链逐层下传",
    "parent_loop": "子 manager 的父循环 = 本层子循环（sub_loop）——层级语义",
    "parent_registry": "子 manager 的父注册表 = 本层子工具集（sub_tools）——层级语义",
    "background_runner": "子 manager 用独立 runner（等自己后台不空悬/不误伤父）",
    "llm_factory": "嵌套继承父 llm 连接（sub_loop.llm）——工厂仅根装配注入",
    # P3 2C（D1）：嵌套 manager 的父 = 本层子实例（孙代理的直接创建者）
    "parent_session_id": "嵌套 manager 的父身份 = 本层子代理 sid（层级语义）",
    # P3 2C：本 manager 自身会话 id = 本层子代理 sid（授权单源）
    "session_id": "嵌套 manager 自身 id = 本层子代理 sid（授权/落盘单源）",
    # P3 2C：祖先链逐级追加直接父（root..parent）
    "lineage": "祖先链逐级追加（孙代理 lineage = 父链 + 本层子代理 sid）",
    # P3 2C：根会话 id 在嵌套构造时固化创建时 computed root（根动态源经
    # root_session_id_getter；嵌套不跟随主会话切换）
    "root_session_id": "嵌套构造固化创建时 computed root（provenance 单源）",
    # 2026-12-29：根 root 动态 getter 只属根 manager；嵌套层清空并固化 root
    "root_session_id_getter": "嵌套层清空——保证嵌套树根不随主会话切换漂移",
    # S3：根 deps 可为 None（manager 在 __init__ 创建 broker）；
    # 嵌套继承的是**manager 实例**上的同一对象，不是根 deps 的 None。
    "approval_broker": "根 deps=None ⇒ manager 创建；嵌套继承 manager 同一 broker",
    # 阶段1：动态当前上下文 getter 只属根 manager；嵌套层清空并按本层
    # parent_loop/session_id 静态上下文执行（不跟随主会话切换）。
    "parent_loop_getter": "嵌套层清空——使用本层 parent_loop（层级语义）",
    "session_id_getter": "嵌套层清空——使用本层 session_id（层级语义）",
    # 阶段1：名单 StateStore getter 不跨层继承——每层独立 InMemoryStateStore
    # （per-scope/backend 隔离；注册函数按 scope 绑定）。
    "state_getter": "嵌套层清空——per-scope 名单状态不共享",
}
# Policy —— 必须继承（嵌套同值）
POLICY_INHERITED: set[str] = {
    "configs", "max_concurrent", "max_total", "max_turns_max",
    "subagent_system_template", "wait_timeout_ms", "background_timeout",
    # T3-P2（2026-10-10）：审批等待上限（None=永不超时）——嵌套层必须同值：
    # 孙代理的 ask 上浮到同一父侧作答链，审批语义不能逐层变化。
    "approval_timeout_s",
    "enabled", "max_depth", "allow_model_change", "global_hooks",
    "global_max_turns", "global_title_prompt",

    # D2（2026-10-16）：`[prompts].inject_messages`（用户通道注入文案表）——
    # **每一层**都适用：孙代理的审批超时/不可用说明、等待超时说明与后台占位
    # 文案都出自同一张表；不继承 ⇒ 嵌套层文案静默回落内置默认（用户改了
    # 配置却在深一层看不到效果，属"配了没生效"的隐性缺陷）。
    "inject_messages",
    # 0.50.0：全局 `[tools.policy]` 是配置链基线——嵌套层必须同一份
    # （子代理视图 = global + 自身类型策略；逐层变化会静默放宽/收紧）。
    "global_tool_policy",
    # 0.50.0 D25 修正：嵌套层以本层生效 `[model_calls]` 为基线；子类型
    # 按 section 覆盖，未出现的 section 继承该基线。
    "global_model_calls",
}
# Policy —— 允许/必须差异
POLICY_LEVEL_DIFF: dict[str, str] = {
    "depth": "depth + 1（展示/清单语义——根=0）",
    # P3 2C（D2）：嵌套 manager 以**本层生效 prompts**为全局基线（本层类型级
    # 覆盖随实例下传）——不再沿用根 policy 的 global_prompts。
    "global_prompts": "嵌套基线 = 本层生效 prompts（D2 传播修复）",
}


class _FakeLLM:
    """最小 LLM 替身：只满足 `_phase_build_child` 的 adapter.model 读取。"""

    class _Adapter:
        model = "inherit-guard-model"

    adapter = _Adapter()


def _make_parent(**overrides) -> SubAgentManager:
    """父 manager（全字段取独特值——漏传/漏 replace 时子取值必不相等）。"""
    registry = ToolRegistry()
    context = ContextManager(system_message="系统")
    loop = AgentLoop(llm=None, context=context, tools=registry,
                     capabilities={})
    configs = {"research": SubAgentConfig(
        name="research", description="检索类",
        tool_policy={"only_tools": ["read"]})}
    spec = ProviderSpec(id="inherit-guard", name="守卫供应商",
                        base_url="https://example.invalid/v1",
                        api_key="${INHERIT_GUARD_KEY}",
                        protocol="compatible")
    deps = with_assembler(
        parent_loop=loop,
        parent_registry=registry,
        definition_pool=registry,
        session_mgr=object(),
        parent_session_id="parent-sid-1234",
        root_session_id_getter=lambda: "root-dyn-5678",
        background_runner=None,
        llm_factory=None,
        providers={"p1": spec},
        toml_config={"k": "v"},
        cost_presets={"c1": {}},
        active_spec=spec,
        snapshot_recorder=lambda checkpoint, count: None,
        hooks_loader=lambda specs, work_dir: [],
        tool_register=lambda tools, mgr: None,
        approval_audit=lambda ev, decision: None,
        live_feed_sink=object(),
        work_dir="/tmp/inherit-guard",
    )
    policy = SubAgentPolicy(
        configs=configs,
        max_concurrent=3, max_total=7, max_turns_max=5,
        subagent_system_template="SYS {name} / {description}",
        wait_timeout_ms=1234, background_timeout=42.0,
        depth=0, enabled=True, max_depth=2, allow_model_change=True,
        global_hooks=["hooks-a"],
        global_max_turns=9,
        global_title_prompt="标题提示词",
    )
    if overrides:
        from dataclasses import replace
        deps = replace(deps, **{k: v for k, v in overrides.items()
                                if k in {f.name for f in fields(deps)}})
        policy = replace(policy, **{k: v for k, v in overrides.items()
                                    if k in {f.name for f in fields(policy)}})
    return SubAgentManager(deps, policy)


def test_field_classification_completeness():
    """结构完备性：Deps/Policy 每个字段必须登记继承归属（新增即红）。"""
    for cls, inherited, diff in (
            (SubAgentDeps, DEPS_INHERITED, DEPS_LEVEL_DIFF),
            (SubAgentPolicy, POLICY_INHERITED, POLICY_LEVEL_DIFF)):
        names = {f.name for f in fields(cls)}
        declared = set(inherited) | set(diff)
        undecided = names - declared
        assert not undecided, (
            f"{cls.__name__} 新增字段未登记继承归属——请加入 INHERITED 或 "
            f"LEVEL_DIFF（附理由）: {sorted(undecided)}")
        stale = declared - names
        assert not stale, f"{cls.__name__} 登记表含不存在字段（清理）: {sorted(stale)}"
        overlap = set(inherited) & set(diff)
        assert not overlap, f"{cls.__name__} 继承/差异分类重叠: {sorted(overlap)}"
    print(f"✅ 分类完备性（Deps {len(DEPS_INHERITED)}+{len(DEPS_LEVEL_DIFF)} / "
          f"Policy {len(POLICY_INHERITED)}+{len(POLICY_LEVEL_DIFF)}——新增未登记即红）")


def test_nested_inheritance_runtime():
    """运行时等价：真实嵌套构造路径下，继承字段逐一相等 + 差异项显式。"""
    parent = _make_parent()
    cfg = parent.resolve("research")
    # 真实路径：_phase_build_child（含嵌套 replace 构造）——S2 每个 child
    # 都有独立 manager（能力由自身 config/policy/depth 决定，父不授予）
    _child = parent._phase_build_child(
        cfg, _FakeLLM(), False, None, None,
        subagent_id="sub-inherit-guard")
    (system, sub_ctx, sub_loop, sub_runner, sub_manager,
     sub_tracker, sub_tools) = (
        _child.system, _child.context, _child.loop, _child.runner,
        _child.manager, _child.tracker, _child.tools)
    assert sub_manager is not None, "每个 child 都应有独立嵌套 manager"

    # 1) Deps 继承字段：逐一比对（漏 replace 不会发生——replace 全量复制；
    #    此断言防"显式传了错值/被覆盖"）
    for name in sorted(DEPS_INHERITED):
        assert getattr(sub_manager._deps, name) == getattr(parent._deps, name), (
            f"嵌套 deps.{name} 应继承父值: "
            f"父={getattr(parent._deps, name)!r} 子={getattr(sub_manager._deps, name)!r}")
    # 2) Deps 差异字段：显式断言（白名单腐化检测）
    assert sub_manager._deps.parent_loop is sub_loop
    assert sub_manager._deps.parent_registry is sub_tools
    assert sub_manager._deps.background_runner is sub_runner
    assert sub_manager._deps.llm_factory is None
    # 根动态 getter 只属根 manager；嵌套清空固化 computed root
    assert callable(parent._deps.root_session_id_getter)
    assert parent._root_session_id() == "root-dyn-5678"
    assert sub_manager._deps.root_session_id_getter is None
    assert sub_manager._deps.root_session_id == "root-dyn-5678"
    assert sub_manager._root_session_id() == "root-dyn-5678"

    # 3) Policy：除 depth 外全部继承
    for name in sorted(POLICY_INHERITED):
        assert getattr(sub_manager._policy, name) == getattr(parent._policy, name), (
            f"嵌套 policy.{name} 应继承父值: "
            f"父={getattr(parent._policy, name)!r} "
            f"子={getattr(sub_manager._policy, name)!r}")
    assert sub_manager._policy.depth == parent._policy.depth + 1

    # 4) 子 system 模板来自父（缓存红线：模板单源——父 system 字节零变化）
    assert system == "SYS research / 检索类"
    print(f"✅ 运行时继承面（Deps {len(DEPS_INHERITED)} 字段相等 + "
          f"{len(DEPS_LEVEL_DIFF)} 差异显式；Policy {len(POLICY_INHERITED)} + "
          f"{len(POLICY_LEVEL_DIFF)}；depth+1）")

    # 5) root 解析顺序：空/无 getter → 静态 root → 当前 parent/session
    from deeparche.orch.subagent import SubAgentDeps, SubAgentPolicy as _P
    m_static = SubAgentManager(
        SubAgentDeps(root_session_id="static-root",
                     parent_session_id="p1", session_id="s1"),
        _P())
    assert m_static._root_session_id() == "static-root"
    m_empty = SubAgentManager(
        SubAgentDeps(root_session_id="static-root",
                     root_session_id_getter=lambda: "",
                     parent_session_id="p1", session_id="s1"),
        _P())
    assert m_empty._root_session_id() == "static-root"
    m_dyn = SubAgentManager(
        SubAgentDeps(root_session_id="static-root",
                     root_session_id_getter=lambda: "dyn-root",
                     parent_session_id="p1", session_id="s1"),
        _P())
    assert m_dyn._root_session_id() == "dyn-root"
    m_fallback = SubAgentManager(
        SubAgentDeps(root_session_id_getter=lambda: "",
                     parent_session_id="p1", session_id="s1"),
        _P())
    assert m_fallback._root_session_id() == "s1"


if __name__ == "__main__":
    tests = [test_field_classification_completeness,
             test_nested_inheritance_runtime]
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
        print(f"\nR4 守卫: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\nR4 构造面守卫全部通过 ✅（{len(tests)} 项）")
