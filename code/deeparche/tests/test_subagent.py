"""子代理（Subagent）功能测试——深度校验/工具集过滤/执行/审批/缓存安全/成本。

覆盖（设计文档 Step 6）：
1. 配置解析与深度校验（未知类型/超限拒绝）
2. 子工具集过滤（allowlist 生效 + subagent 自身排除 + 父注册表零触碰）
3. 子代理执行（MockLLM 完整链路 → 结构化结果）
4. 审批（confirm_handler approve/deny 两路径 + 无 handler 默认拒绝不挂起）
5. 缓存安全（父 system 字节不变 + 父 context 零变化）
6. 成本（子代理 usage 结构化回传 + 独立记账——子 tracker 累计，不跨层汇总）
"""

import json
import os
import re
import sys
import threading
import time
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
# Windows 控制台默认 GBK——统一 UTF-8 保证跨平台输出
from deeparche.tests._test_bootstrap import setup_stdout, scratch_path  # 任务E单源
from deeparche.tests._config_fixture import write_config  # noqa: E402

from deeparche.core.context import ContextManager
from deeparche.product.orch.approval import make_checker
from deeparche.core.loop import AgentLoop
from deeparche.core.permission import Resource, Rule
from deeparche.core.tools import ToolRegistry
from deeparche.core.types import StreamEvent as SE, Usage
from deeparche.orch.subagent import (
    SUBAGENT_SYSTEM_TEMPLATE,
    SubAgentConfig,
    SubAgentDeps,
    SubAgentManager,
    SubAgentPolicy,
    parse_subagent_policy,
)
from deeparche.builtin.subagent_tool import register_subagent_tool
from deeparche.core.subagent_result import format_subagent_result
from deeparche.product.orch.assembly import ProductSessionAssembler


def _deps(**kw):
    """测试装配：P3 起 SubAgentDeps.assembler 必填（唯一实现 product）。"""
    kw.setdefault("assembler", ProductSessionAssembler())
    return SubAgentDeps(**kw)


# ============================================================
# 测试脚手架
# ============================================================

class ScriptedLLM:
    """脚本化 MockLLM：按轮次执行脚本（事件序列），耗尽后返回最终文本。

    脚本元素：("tool", {name, id, arguments}) 调用工具；("text", str) 输出文本。
    事件类型与真实 LLMClient 一致（reasoning/text/tool_call/done）。
    """

    def __init__(self, script=None, usage=None):
        self._script = list(script or [])
        self._turn = 0
        self._usage = usage or Usage(input_tokens=10, output_tokens=5)

    def stream(self, messages, tools=None, capabilities=None):
        self._turn += 1
        if self._turn <= len(self._script):
            for item in self._script[self._turn - 1]:
                kind = item[0]
                if kind == "tool":
                    _, tc = item
                    yield SE(type="tool_call", tool_call=tc)
                elif kind == "text":
                    yield SE(type="text", delta=item[1])
                elif kind == "reasoning":
                    yield SE(type="reasoning", delta=item[1])
            yield SE(type="done", usage=self._usage)
        else:
            yield SE(type="text", delta=f"最终回答（turn {self._turn}）")
            yield SE(type="done", usage=self._usage)


def _set_deps(manager, **changes):
    """R4-2：frozen deps 派生（测试配置变更——replace 只改差异字段）。"""
    from dataclasses import replace
    manager._deps = replace(manager._deps, **changes)


def _set_policy(manager, **changes):
    """R4-2：frozen policy 派生（同上）。"""
    from dataclasses import replace
    manager._policy = replace(manager._policy, **changes)


def _package_scope_builder(*, work_dir: str = ""):
    """测试用 scoped builder：builtin:subagent 包 + late-bound provider。

    与产品接线同构：包注册面拿 provider，执行时解析当前 child manager；
    管理族工具随包出现，不再经 tool_register 特判补回。
    """
    from deeparche.product.orch.app import register_subagent_tool as _reg
    from deeparche.product.tools.capability_set import CapabilitySetBuilder

    def _builder(cfg, policy, source, *, subagent_manager=None):
        builder = CapabilitySetBuilder(
            source, work_dir=work_dir or scratch_path("sub_pkg_"),
            tools_config={},
            subagent_tool_register=lambda reg, mgr: _reg(
                reg, mgr, {}, {}, {}),
            subagent_manager=subagent_manager)
        return builder.build(
            cfg, policy, base=source, load_preset_tools=False).registry

    return _builder


def make_parent(fn_calls=None, llm_factory=None, max_concurrent=2, max_total=10,
                max_turns_max=0, scope_builder=None, **policy_kw) -> tuple:
    """构建父级组件：registry（read + shell_execute + subagent 工具）+ loop。

    llm_factory: 可选——子代理 LLM 工厂（模型覆盖场景；None = 继承父 llm）
    max_concurrent / max_total: 父侧调用配额（0 = 不限制）
    scope_builder: 可选——子实例 scoped builder（builtin:subagent 包接线）
    policy_kw: 其他 `SubAgentPolicy` 字段覆盖（enabled/max_depth 等）

    Returns:
        (loop, registry, context, manager)
    """
    registry = ToolRegistry()
    calls: list[str] = []

    registry.add(
        name="read",
        description="读取文件",
        parameters={"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
        fn=lambda path: f"内容: {path}",
        read_only=True,
        risk_level="low",
        path_args=("path",),
    )
    registry.add(
        name="shell_execute",
        description="执行 shell 命令",
        parameters={"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]},
        fn=lambda command: (calls.append(command) or f"输出: {command}"),
        executes_code=True,
        risk_level="high",
        # 2026-08-25（权限内核 v3）：command → cmd 资源（审批接线）
        resource_args={"command": "cmd"},
    )

    # 2026-08-26（最终精简——make_checker 策略）：审批开关开（shell 需审批）——
    # subagent 编排工具白名单放行（测试焦点是子代理审批——编排工具不拦截）
    #
    # **隔离工作区**（2026-10-19 修）：此前传 `os.getcwd()` 且 include_user 缺省
    # True ⇒ 读到本机真实配置。工作区实例的 `[global] deny` 一旦列了
    # `tool:shell_execute`（deny 在审批开关**之前**求值），本文件所有依赖
    # "shell_execute 需审批"的用例会被**直接拒绝**、`confirm_handler` 根本不
    # 被调用（实测 7 项误红）。测试不得依赖真实配置（台账 R5）。
    wd = scratch_path("subagent_wd_")
    write_config(wd, "permissions.toml", "[approval]\ntool_confirmation = true\n")
    safety = make_checker(wd, require_approval=True, include_user=False,
                          extra_rules=[Rule("subagent", None, "allow")])
    context = ContextManager(system_message="父系统消息（缓存红线锚点）")
    loop = AgentLoop(llm=None, context=context, tools=registry, safety_checker=safety)

    from deeparche.product.tools.policy import PolicySpec

    configs = {
        "research": SubAgentConfig(
            name="research", description="检索类",
            tool_policy=PolicySpec(only_tools=("read",))),
        "all": SubAgentConfig(name="all", description="全工具"),
    }
    manager = SubAgentManager(
        _deps(parent_loop=loop, parent_registry=registry,
                     llm_factory=llm_factory,
                     capability_scope_builder=scope_builder),
        SubAgentPolicy(configs=configs, max_concurrent=max_concurrent,
                       max_total=max_total, max_turns_max=max_turns_max,
                       **policy_kw))
    register_subagent_tool(registry, manager)
    return loop, registry, context, manager, calls


def _run_child(manager, task, subagent_type=None, confirm_handler=None, script=None, usage=None):
    """便捷：运行子代理（llm_factory 提供脚本 LLM——不污染父 loop 的 llm）。"""
    assert manager._deps.llm_factory is not None, \
        "测试须经 llm_factory 注入子代理 LLM"
    return manager.run_subagent(task, subagent_type, confirm_handler)


# ============================================================
# 1. 配置解析与深度/类型校验
# ============================================================

def test_parse_agent_configs_removed():
    """0.50.0：内联 `[agents.<name>]` 解析器已删除（预设目录唯一来源）。"""
    import deeparche.orch.subagent as subagent_mod
    assert not hasattr(subagent_mod, "parse_agent_configs")
    # 运行期契约默认值保持（唯一构造来源 = preset_to_subagent_config）
    cfg = SubAgentConfig(name="research", description="检索")
    assert cfg.tool_policy is None
    assert cfg.execution_mode == "auto"
    assert cfg.persistent is True
    assert not hasattr(cfg, "model"), "SubAgentConfig 不再有 model 字段"
    assert not hasattr(cfg, "summary_prompt"), \
        "摘要模板改由 [model_calls] section 覆盖承载"
    assert not hasattr(cfg, "loop_messages"), \
        "loop_messages 随 [prompts] 整表承载"
    print("✅ 内联 [agents.*] 解析器已删除；运行期契约默认值保持")


def test_unknown_type():
    """未知类型 → error（类型表可操作提示）；正常类型照常执行。"""
    _, _, _, manager, _ = make_parent(
        llm_factory=lambda: ScriptedLLM([[("text", "完成")]]))

    r = manager.run_subagent("任务", "不存在类型")
    assert r.status == "error"

    r2 = manager.run_subagent("任务", "research")
    assert r2.status == "ok", r2.output[:200]
    print("✅ 未知类型校验（error + 可用类型提示；正常类型可执行）")


# ============================================================
# 2. 子工具集过滤
# ============================================================

def test_child_tools_filter():
    """allowlist 生效 + 父注册表零触碰；fallback 只承载定义源静态工具。

    S2：管理族不再是恒排除项——它以 builtin:subagent 包形式由 scope
    builder 注册；fallback（无 package builder）只复制定义源内容。本用例把
    定义源显式收窄为静态工具，避免把"父注册表里绑定父 manager 的运行时定义"
    误当能力底。
    """
    loop, registry, context, manager, _ = make_parent()
    static_pool = registry.clone(allow={"read", "shell_execute"})
    _set_deps(manager, parent_registry=static_pool,
              definition_pool=static_pool)
    cfg = manager.resolve("research")  # allowlist=["read"]
    sub_tools = manager._build_child_tools(cfg)

    names = sorted(sub_tools.names)
    assert names == ["read"], f"期望仅 read，实际 {names}"
    # 父注册表未被修改（subagent 族工具仍在，read/shell_execute 原样）
    parent_names = sorted(registry.names)
    for expected in ("read", "shell_execute", "subagent",
                     "subagent_wait", "subagent_status", "subagent_cancel"):
        assert expected in parent_names, f"缺 {expected}: {parent_names}"

    # 无 allowlist：定义源里的静态工具全部保留（管理族不是静态定义）
    cfg2 = manager.resolve("all")
    names2 = sorted(manager._build_child_tools(cfg2).names)
    assert names2 == ["read", "shell_execute"], f"实际 {names2}"
    print("✅ 子工具集过滤（allowlist + 父零触碰；管理族不再 hard_exclude）")


def test_management_family_is_package_with_child_manager():
    """S2：builtin:subagent 包注册管理族；工具执行解析当前 child manager。

    - 管理族随包出现（不再由 allow_nested/tool_register 补回）；
    - 工具闭包捕获的是 late-bound provider，且已绑定**子** manager；
    - model_info 只在自身包准入时出现（subagent 回调不得误注册）。
    """
    import inspect

    from deeparche.orch.subagent import SubAgentManagerRef
    from deeparche.product.tools.namespace import PackageRef
    from deeparche.product.tools.policy import PolicySpec

    loop, reg, ctx, mgr, _ = make_parent(scope_builder=_package_scope_builder())
    cfg = SubAgentConfig(name="pkg", description="包测试")
    child = mgr._phase_build_child(
        cfg, ScriptedLLM([]), False, None, None, subagent_id="sub-pkg")
    assert child.manager is not None, "每个 child 都有独立 manager"
    for name in ("subagent", "subagent_wait", "subagent_list",
                 "subagent_cancel_all", "subagent_steer"):
        assert name in child.tools.names, (name, child.tools.names)
    assert "model_info" in child.tools.names, child.tools.names

    fn = child.tools.get("subagent_list").fn
    captured = inspect.getclosurevars(fn).nonlocals.get("manager")
    # 阶段2：注入 backend = 产品 backend 包装器（内部包装 late-bound ref；
    # 执行期解析并绑定当前 child manager，不捕获启动时父 manager）
    from deeparche.product.orch.subagent_backend import ProductSubAgentBackend
    assert isinstance(captured, ProductSubAgentBackend), captured
    assert isinstance(captured._manager, SubAgentManagerRef), captured._manager
    assert captured._manager._manager is child.manager, \
        "provider 必须绑定当前 child manager"

    # model_info 包被拒绝 -> 只缺 model_info；subagent 包仍在（各自包独立）
    cfg_no_mi = SubAgentConfig(
        name="pkg2", description="包测试",
        tool_policy=PolicySpec(exclude_packages=(
            PackageRef.parse("builtin:model_info"),)))
    child2 = mgr._phase_build_child(
        cfg_no_mi, ScriptedLLM([]), False, None, None,
        subagent_id="sub-pkg2")
    assert "subagent" in child2.tools.names, child2.tools.names
    assert "model_info" not in child2.tools.names, child2.tools.names

    # subagent 包被拒绝 -> 管理族整体不存在；model_info 仍在
    cfg_no_sa = SubAgentConfig(
        name="pkg3", description="包测试",
        tool_policy=PolicySpec(exclude_packages=(
            PackageRef.parse("builtin:subagent"),)))
    child3 = mgr._phase_build_child(
        cfg_no_sa, ScriptedLLM([]), False, None, None,
        subagent_id="sub-pkg3")
    assert not any(n.startswith("subagent") for n in child3.tools.names), \
        child3.tools.names
    assert "model_info" in child3.tools.names, child3.tools.names
    print("✅ 管理族随 builtin:subagent 包（provider 绑定 child；model_info 独立包）")


# ============================================================
# 3. 子代理执行（完整链路）
# ============================================================

def test_run_subagent_ok():
    """子代理执行成功 → 结构化结果文本。"""
    usage = Usage(input_tokens=100, output_tokens=20)
    _, _, _, manager, _ = make_parent(
        llm_factory=lambda: ScriptedLLM([[("text", "研究发现：pytest 是最佳选择")]], usage),
    )
    result = _run_child(manager, "研究任务")
    assert result.status == "ok"
    assert "研究发现" in result.output
    assert result.depth == 1

    # 结构化包装（core 单源实现——见持久化套件契约测试）
    wrapped = format_subagent_result(result.status, result.depth, result.output)
    assert wrapped.startswith('<subagent_result status="ok" depth="1">')
    assert "研究发现" in wrapped
    print("✅ 子代理执行 + 结构化结果包装")


def test_subagent_tool_roundtrip():
    """父代理经 subagent 工具调用子代理 → 工具结果含结构化包（端到端）。"""
    # 子代理 llm 经 llm_factory 注入（独立实例——不污染父 loop 的 llm）
    _, registry, context, manager, _ = make_parent(
        llm_factory=lambda: ScriptedLLM([[("text", "pytest 优点：简单强大")]]),
    )
    # 父 loop 的 llm：turn1 调 subagent 工具，turn2 收敛
    parent_llm = ScriptedLLM([
        [("tool", {"id": "c1", "name": "subagent", "arguments": {"task": "总结 pytest 优点", "subagent_type": "research"}})],
        [("text", "子代理已完成")],
    ])
    loop = manager._deps.parent_loop
    loop.llm = parent_llm

    events = list(loop.run_stream("帮我研究"))
    results = [e for e in events if e.type == "tool_result"]
    assert results, "应有工具结果事件"
    assert "<subagent_result" in results[0].tool_result
    assert "pytest 优点" in results[0].tool_result
    print("✅ 父代理 → subagent 工具 → 子代理 → 结构化回传（端到端）")


# ============================================================
# 4. 审批（confirm_handler 三路径）
# ============================================================

def test_confirm_handler_approve():
    """handler 返回 approve → 子代理内工具执行成功。"""
    _, _, _, manager, calls = make_parent(
        llm_factory=lambda: ScriptedLLM([
            [("tool", {"id": "s1", "name": "shell_execute", "arguments": {"command": "echo hi"}})],
            [("text", "命令已执行")],
        ]),
    )
    approved = {"hit": False}

    def handler(ev):
        approved["hit"] = True
        return "approve"

    result = _run_child(manager, "跑个命令", "all", confirm_handler=handler)
    assert approved["hit"], "confirm_handler 应被调用"
    assert calls == ["echo hi"], f"工具应被批准执行，实际 {calls}"
    assert result.status == "ok"
    print("✅ 审批 approve 路径（工具被批准执行）")


def test_confirm_handler_deny():
    """handler 返回非 approve → 子代理内工具被拒绝（结果进子上下文，不挂起）。"""
    _, _, _, manager, calls = make_parent(
        llm_factory=lambda: ScriptedLLM([
            [("tool", {"id": "s1", "name": "shell_execute", "arguments": {"command": "echo hi"}})],
            [("text", "被拒绝了")],
        ]),
    )
    denied = {"hit": False}

    def handler(ev):
        denied["hit"] = True
        return "deny"

    result = _run_child(manager, "跑个命令", "all", confirm_handler=handler)
    assert denied["hit"]
    assert calls == [], "工具不应执行"
    assert result.status == "ok"  # 子代理正常收敛（拒绝结果已入其上下文）
    print("✅ 审批 deny 路径（工具被拒绝，子代理继续）")


def test_confirm_default_never_times_out_and_cancel_unblocks():
    """**审批默认永不超时**（T3-P2 用户裁定 2026-10-10）——与停滞检测**解耦**。

    此前 `_wait_approval` 直接绑 `background_timeout`（**停滞检测**秒）⇒ 无人作答
    满 1 小时即被降级 deny，与"审批默认无限等（渠道矩阵：CLI 无超时语义）"相悖。
    本用例把**停滞检测**调到 0.2s 来钉住解耦：改前，0.2s 后必 timeout→deny；
    改后，未决审批继续无限等，解阻塞只走逃生门（取消 → `cancel_all_pending`）。
    """
    _, _, _, manager, calls = make_parent(
        llm_factory=lambda: ScriptedLLM([
            [("tool", {"id": "s1", "name": "shell_execute", "arguments": {"command": "echo hi"}})],
            [("text", "取消后继续")],
        ]),
        max_total=0,
    )
    _set_policy(manager, background_timeout=0.2)     # 停滞检测极短 ≠ 审批超时
    done: dict = {}

    def _run() -> None:
        done["r"] = _run_child(manager, "跑个命令", "all")

    th = threading.Thread(target=_run, daemon=True)
    th.start()
    time.sleep(1.0)                                   # ≫ background_timeout
    assert calls == [], "未决审批不得因停滞检测超时而被执行"
    assert manager.pending_approvals(), \
        "缺省（approval_timeout_s=None）应继续无限等——不自行降级 deny"
    n = manager.cancel_all_pending()                  # 逃生门
    th.join(timeout=15)
    assert not th.is_alive(), "取消后子代理线程应解阻塞收口（不空挂）"
    assert n >= 1 and calls == [], \
        f"取消路径拒绝未决审批（逃生门），工具仍未执行：n={n} calls={calls}"
    print("✅ 审批默认永不超时（与停滞检测解耦；取消路径解阻塞）")


def test_confirm_explicit_approval_timeout_denies():
    """**显式配置**才有超时（渠道式语义）：`policy.approval_timeout_s` ⇒ deny。

    超时语义只存在于显式配置处（渠道侧：飞书 300s / webui toml；子代理侧=
    本字段，默认 None）。显式收窄时，无人作答按安全默认 deny、工具不执行，
    且超时**可辨**（"审批等待超时"——`_audit_approval_timeout` 同源上报）。
    """
    _, _, _, manager, calls = make_parent(
        llm_factory=lambda: ScriptedLLM([
            [("tool", {"id": "s1", "name": "shell_execute", "arguments": {"command": "echo hi"}})],
            [("text", "未授权")],
        ]),
    )
    _set_policy(manager, approval_timeout_s=0.2)      # 显式收窄（测试场景无 tick）
    result = _run_child(manager, "跑个命令", "all")
    assert calls == [], "显式超时 ⇒ 工具不得执行（安全默认 deny）"
    assert result.status == "ok"
    assert "审批等待超时" in result.output, result.output
    print("✅ 显式审批超时（approval_timeout_s=0.2 → 可辨超时 → 安全默认 deny）")


# ============================================================
# 5. 缓存安全（父 system 字节不变）
# ============================================================

def test_cache_safety():
    """子代理执行前后父 system 字节一致 + 父 context 零变化（缓存红线）。"""
    _, _, context, manager, _ = make_parent(
        llm_factory=lambda: ScriptedLLM([[("text", "完成")]], Usage(input_tokens=50, output_tokens=10)),
    )

    before_system = context.build_messages()[0]["content"]
    before_turns = len(context.turns)
    before_bytes = len(before_system.encode("utf-8"))

    _run_child(manager, "研究任务")

    after_messages = context.build_messages()
    after_system = after_messages[0]["content"]
    assert after_system == before_system, "父 system 字节变化——缓存红线被破坏"
    assert len(after_system.encode("utf-8")) == before_bytes
    assert len(context.turns) == before_turns, "父 context 不应新增轮次"
    print("✅ 缓存安全：父 system 字节不变 + 父 context 零变化")


# ============================================================
# 6. 成本（usage 结构化回传 + 独立记账）
# ============================================================

def test_usage_structured_and_independent():
    """子代理 usage 结构化回传 + 独立记账（2026-09-14 P9.2 重写）。

    背景：`_pending_usage`/`drain_usage` 死码已删（生产零消费——子代理
    成本经内核 usage_sink 写进自己的 tracker；2026-08-19 独立记账语义）。
    断言据此改为：① result.usage 非空且如实（结构化回传）；② 子 tracker
    累计增长（内核 usage_sink 单源）——不跨层汇总（父侧无记账挂载）。
    子 tracker 经包装 _phase_build_child 捕获（测试独占访问——生产无
    消费方）。
    """
    usage = Usage(input_tokens=123, output_tokens=45)
    _, _, _, manager, _ = make_parent(
        llm_factory=lambda: ScriptedLLM([[("text", "完成")]], usage),
    )
    trackers: list = []
    _orig_build = manager._phase_build_child

    def _capture(*args, **kw):
        out = _orig_build(*args, **kw)
        trackers.append(out.tracker)  # ChildBuild.tracker（子实例独立记账）
        return out

    manager._phase_build_child = _capture
    result = _run_child(manager, "任务")

    # ① 结构化回传：result.usage 非空且如实
    assert result.usage is not None, "子代理 usage 应结构化回传"
    assert result.usage.input_tokens == 123
    assert result.usage.output_tokens == 45

    # ② 独立记账：子 tracker 累计增长（子循环 usage_sink 单源——A′2）；
    #    不跨层汇总——父 loop 无 usage_sink/无 tracker（成本只进子实例
    #    自己的会话——与 2026-08-19 独立记账语义一致，不并入父成本）
    assert len(trackers) == 1, f"应恰好捕获一个子 tracker: {len(trackers)}"
    assert trackers[0].total.input_tokens == 123
    assert trackers[0].total.output_tokens == 45
    assert getattr(manager._deps.parent_loop, "_usage_sink", None) is None, \
        "父 loop 不应挂记账通道（不跨层汇总）"
    # 阶段1：不再向父事件流发射 sys_subagent_result（去父身份/父事件依赖）。
    parent_events = manager._deps.parent_loop.context.events
    assert not any(getattr(e, "kind", "") == "sys_subagent_result"
                   or (isinstance(e, dict)
                       and e.get("kind") == "sys_subagent_result")
                   for e in parent_events), "不应再发射 sys_subagent_result"
    # 阶段3/DEC-000130：旧 sys_subagent_result 消费残留已移除（不读不迁移）；
    # 父不持有 child ledger，child 成本由产品从名单+子会话 cost_data 独立展示。
    assert not hasattr(manager, "child_cost_entries"), \
        "旧 sys_subagent_result 消费路径应已移除"
    from dataclasses import replace
    manager._deps.parent_loop.context = ContextManager("new")
    assert not hasattr(manager, "child_cost_entries")
    # 旧事件即使存在也不再被解析/重建（不读不迁移）
    resume_ctx = ContextManager("resume")
    resume_ctx.ensure_epoch("resume", [])
    resume_ctx.append_control("sys_subagent_result", {
        "child_scope_id": "scope-resume",
        "session_id": "sub-resume",
        "subagent_id": "sub-resume",
        "status": "ok",
        "usage": result.usage.to_dict() if result.usage else None,
        "cost": result.cost,
    }, critical=True)
    resume_loop = AgentLoop(llm=None, context=resume_ctx,
                            tools=manager._deps.parent_registry)
    resumed = SubAgentManager(
        replace(manager._deps, parent_loop=resume_loop),
        manager._policy)
    assert not hasattr(resumed, "child_cost_entries")
    print("✅ 子代理 usage 结构化回传 + 独立记账（旧 sys_subagent_result 消费残留已移除）")


# ============================================================
# 7. 子代理系统提示词
# ============================================================

def test_subagent_system_template():
    """子代理 system 提示词包含类型名与描述（独立 system——父不可见）。"""
    text = SUBAGENT_SYSTEM_TEMPLATE.format(name="research", description="检索类")
    assert "research" in text and "检索类" in text
    assert "自包含" in text
    print("✅ 子代理系统提示词模板")


# ============================================================
# 8. 父侧调用许可（[subagent] 节——enabled/配额）
# ============================================================

def test_parse_subagent_policy():
    """[subagent] 节解析：默认值/enabled=false/max_depth/0=不限制/负数归零。

    2026-08-18：新增 wait_timeout_ms（subagent_wait 缺省超时——1 小时；
    0=无限）——与 wait_timeout（停滞检测）语义区分。
    2026-10-19 用户裁定：max_concurrent 默认 **0（不限）**；
    allow_model_change 默认 **true**；wait_timeout（停滞检测）与
    wait_timeout_ms（显式等待）默认 **0 = 无限**。
    S2 2026-11-30：删除 allow_nested；新增 max_depth（默认 3；0=不限；
    负数/非法 fail-visible）。"""
    # 缺省安全默认
    default = parse_subagent_policy(None)
    assert default == {"enabled": True, "max_depth": 3,
                       "allow_model_change": True,
                       "max_concurrent": 0, "max_total": 0,
                       "wait_timeout": 0.0, "wait_timeout_ms": 0,
                       "max_turns_max": 0}

    # 显式配置（含 max_depth=0 = 不限）
    cfg = parse_subagent_policy({
        "enabled": False,
        "max_depth": 0,
        "allow_model_change": True,
        "max_concurrent": 5,
        "max_total": 0,          # 0 = 不限制
        "wait_timeout": 120,
        "wait_timeout_ms": 0,    # 0 = subagent_wait 无限等待
    })
    assert cfg == {"enabled": False, "max_depth": 0,
                   "allow_model_change": True,
                   "max_concurrent": 5, "max_total": 0,
                   "wait_timeout": 120.0, "wait_timeout_ms": 0,
                   "max_turns_max": 0}

    # 负数防御性归零（0 = 不限制）——仅既有配额键
    neg = parse_subagent_policy({"max_concurrent": -3})
    assert neg["max_concurrent"] == 0

    # max_depth 负数/非法 fail-visible（不静默归零）
    for bad in (-1, -3, "3", 1.5, True, None):
        try:
            parse_subagent_policy({"max_depth": bad})
        except ValueError as exc:
            assert "max_depth" in str(exc), exc
        else:
            raise AssertionError(f"max_depth={bad!r} 应 fail-visible")
    print("✅ [subagent] 节解析（默认/enabled/max_depth/0=不限/非法 fail-visible）")


def test_quota_total():
    """总数配额：max_total=2 → 第 3 次调用 denied（软失败）。"""
    usage = Usage(input_tokens=10, output_tokens=5)
    _, _, _, manager, _ = make_parent(
        llm_factory=lambda: ScriptedLLM([[("text", "完成")]], usage),
        max_total=2,
    )
    assert manager.run_subagent("任务1").status == "ok"
    assert manager.run_subagent("任务2").status == "ok"
    r = manager.run_subagent("任务3")
    assert r.status == "denied"
    assert "max_total=2" in r.output
    assert manager.total_calls == 2
    print("✅ 总数配额（第 3 次 denied + 计数）")


def test_quota_concurrent():
    """并发配额：max_concurrent=1 → 活跃槽被占用时新调用 denied。"""
    _, _, _, manager, _ = make_parent(
        llm_factory=lambda: ScriptedLLM([[("text", "完成")]]),
        max_concurrent=1,
    )
    # 手工占用一个并发槽（同步执行下第二个调用发生在第一个完成后——
    # 用占槽模拟 execute_parallel 真实并行窗口）
    manager._active["fake-slot"] = {"loop": None, "context": None, "depth": 1}
    r = manager.run_subagent("任务")
    assert r.status == "denied"
    assert "max_concurrent=1" in r.output
    # 释放槽后恢复可用
    manager._active.pop("fake-slot", None)
    assert manager.run_subagent("任务").status == "ok"
    print("✅ 并发配额（占槽 denied + 释放后恢复）")


def test_quota_zero_unlimited():
    """配额 0 = 不限制（多次调用均 ok）。"""
    usage = Usage(input_tokens=10, output_tokens=5)
    _, _, _, manager, _ = make_parent(
        llm_factory=lambda: ScriptedLLM([[("text", "完成")]], usage),
        max_concurrent=0, max_total=0,
    )
    for i in range(5):
        assert manager.run_subagent(f"任务{i}").status == "ok"
    print("✅ 配额 0 = 不限制")


def test_max_turns_tool_param_unlimited_and_cap():
    """路线 A：工具参数 max_turns 0=不限；max_turns_max 默认不限制；>0 超限拒绝。"""
    usage = Usage(input_tokens=10, output_tokens=5)
    _, _, _, manager, _ = make_parent(
        llm_factory=lambda: ScriptedLLM([[("text", "完成")]], usage),
    )
    assert manager._policy.max_turns_max == 0, manager._policy.max_turns_max
    assert manager.run_subagent("任务", max_turns=0).status == "ok"
    assert manager.run_subagent("任务", max_turns=999).status == "ok"

    _, _, _, capped, _ = make_parent(
        llm_factory=lambda: ScriptedLLM([[("text", "完成")]], usage),
        max_turns_max=5,
    )
    r = capped.run_subagent("任务", max_turns=6)
    assert r.status == "denied" and "超过上限 5" in r.output, r.output
    assert capped.run_subagent("任务", max_turns=0).status == "ok"
    r2 = capped.run_subagent("任务", max_turns=-1)
    assert r2.status == "denied" and ">=0" in r2.output, r2.output
    print("✅ 工具参数 max_turns（0=不限 / 上限缺省不限制 / 超限与负数拒绝）")


def test_quota_denied_soft_failure():
    """超限 denied 不中断父循环：工具结果以结构化 error 呈现（端到端）。"""
    _, _, _, manager, _ = make_parent(
        llm_factory=lambda: ScriptedLLM([[("text", "完成")]]),
        max_total=1,
    )
    # 父循环：第一轮并发调两次 subagent（一次成功一次超限），第二轮收敛
    parent_llm = ScriptedLLM([
        [("tool", {"id": "c1", "name": "subagent", "arguments": {"task": "任务1"}}),
         ("tool", {"id": "c2", "name": "subagent", "arguments": {"task": "任务2"}})],
        [("text", "完成")],
    ])
    loop = manager._deps.parent_loop
    loop.llm = parent_llm

    events = list(loop.run_stream("并发调用"))
    results = [e for e in events if e.type == "tool_result"]
    denied = [e for e in results if "status=\"denied\"" in (e.tool_result or "")]
    assert len(denied) == 1, f"恰有一个超限 denied，实际 {len(denied)}"
    # 父循环未中断（继续收敛到 done）
    assert any(e.type == "done" for e in events)
    print("✅ 超限软失败：denied 结果入上下文，父循环继续")


# ============================================================
# 9. 异步子代理（后台执行——主 agent 等待语义）
# ============================================================

def test_subagent_background():
    """后台子代理：立即返回 task_id → 完成自动注入 → 主 agent 等待后继续。"""
    from deeparche.core.background import BackgroundRunner

    runner = BackgroundRunner()
    usage = Usage(input_tokens=30, output_tokens=10)
    _, _, _, manager, _ = make_parent(
        llm_factory=lambda: ScriptedLLM([[("text", "后台研究完成")]], usage),
        max_total=0,
    )
    _set_deps(manager, background_runner=runner)
    # 子 tracker 捕获（2026-09-14 P9.2——drain_usage 死码已删：后台子代理
    # usage 经内核 usage_sink 进自己的 tracker；测试独占访问）
    trackers: list = []
    _orig_build = manager._phase_build_child

    def _capture(*args, **kw):
        out = _orig_build(*args, **kw)
        trackers.append(out.tracker)  # ChildBuild.tracker（子实例独立记账）
        return out

    manager._phase_build_child = _capture

    # 父 loop：turn1 调 subagent(background=true)；turn2 模型应看到注入的后台结果
    seen = {"injected": False}

    class ParentLLM:
        def __init__(self):
            self.turn = 0

        def stream(self, messages, tools=None, capabilities=None):
            self.turn += 1
            if self.turn == 1:
                yield SE(type="tool_call", tool_call={
                    "id": "c1", "name": "subagent",
                    "arguments": {"task": "研究", "subagent_type": "research", "background": True}})
            else:
                seen["injected"] = "后台研究完成" in str(messages)
                yield SE(type="text", delta="后台子代理完成")
            yield SE(type="done")

    loop = manager._deps.parent_loop
    loop.llm = ParentLLM()
    loop.background_runner = runner

    events = list(loop.run_stream("后台研究"))
    results = [e for e in events if e.type == "tool_result"]
    # 占位结果（立即返回，非阻塞）
    placeholders = [r for r in results if "<background_task" in (r.tool_result or "")]
    assert len(placeholders) == 1, f"应有占位，实际 {len(placeholders)}"
    # 模型第二轮看到注入的 <subagent_result>（done 前等待语义）
    assert seen["injected"], "模型应看到后台子代理完成注入"
    texts = [e.delta for e in events if e.type == "text"]
    assert any("后台子代理完成" in t for t in texts), texts
    # usage 独立记账（2026-09-14 P9.2：drain_usage 死码已删）——子 tracker
    # 累计增长（不跨层汇总：父 loop 无记账挂载）
    assert len(trackers) == 1, f"应捕获后台子代理 tracker: {len(trackers)}"
    assert trackers[0].total.input_tokens == 30
    assert trackers[0].total.output_tokens == 10
    # system 稳定（缓存红线）
    assert loop.context.build_messages()[0]["content"] == "父系统消息（缓存红线锚点）"
    # M1.3b：子代理后台任务不再是 grant=None；必须同时绑定 grant+lease。
    assert runner._tasks, runner._tasks
    assert all(t.grant is not None and t.lease is not None
               for t in runner._tasks.values()), [
        (t.task_id, t.grant, t.lease) for t in runner._tasks.values()]
    print("✅ 异步子代理：占位 → 等待 → 注入 → 主 agent 继续（不空悬；grant/lease）")


# ============================================================
# 10. 异步子代理审批事件通道（2026-08-03——父主线程 tick 弹窗）
# ============================================================

def _wait_pending(manager, timeout=3.0):
    """轮询等待待决审批出现（子代理线程注册有延迟）。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        pending = manager.pending_approvals()
        if pending:
            return pending
        time.sleep(0.05)
    return []


def _make_approval_manager():
    """构建带后台容器 + confirm 规则（shell_execute）的 manager。"""
    import time as _t
    from deeparche.core.background import BackgroundRunner

    runner = BackgroundRunner()
    _, _, _, manager, _ = make_parent(
        llm_factory=lambda: ScriptedLLM([
            [("tool", {"id": "s1", "name": "shell_execute", "arguments": {"command": "echo hi"}})],
            [("text", "命令已执行")],
        ]),
        max_total=0,
        background_runner=runner,
    )
    # make_parent 未接 background_runner——补设（构造签名已支持，测试直接传入）
    return manager, runner


def test_subagent_approval_pending_approve():
    """异步子代理审批：pending 注册 → 父侧 approve → 子代理继续完成。"""
    from deeparche.core.background import BackgroundRunner

    _, _, _, manager, _ = make_parent(
        llm_factory=lambda: ScriptedLLM([
            [("tool", {"id": "s1", "name": "shell_execute", "arguments": {"command": "echo hi"}})],
            [("text", "命令已执行")],
        ]),
        max_total=0,
    )
    runner = BackgroundRunner()
    _set_deps(manager, background_runner=runner)

    manager.run_subagent_background("跑个命令", "all")
    pending = _wait_pending(manager)
    assert pending, "子代理应注册待决审批"
    aid, ev, source = pending[0]
    assert ev.tool_name == "shell_execute"
    assert ev.reason is not None, "审批应带系统原因"
    # 来源标注：agent 标识 + 类型名（用户可知道主代理在调用谁；
    # 新随机 id `sub-<12hex>` 无顺序段——尾部标识为 12hex）
    assert re.fullmatch(
        r"subagent:sub-[0-9a-f]{12}（第 [0-9a-f]{12} 个 agent: all）",
        source), f"来源标注: {source!r}"

    # 父侧 approve（tick 弹窗后调用——测试直接 resolve）
    assert manager.resolve_approval(aid, "approve") is True
    # 防重复弹窗：resolve 已从待决表移除
    assert all(a != aid for a, _ev, _s in manager.pending_approvals())

    # 子代理线程被唤醒并完成（结果注入）
    outs = runner.wait_all()
    assert outs and "命令已执行" in outs[0], outs
    print("✅ 异步子代理审批 approve（pending → resolve → 子代理继续；来源标注）")


def test_subagent_approval_deny():
    """异步子代理审批 deny：工具被拒绝 → 子代理继续收敛。"""
    from deeparche.core.background import BackgroundRunner

    _, _, _, manager, _ = make_parent(
        llm_factory=lambda: ScriptedLLM([
            [("tool", {"id": "s1", "name": "shell_execute", "arguments": {"command": "echo hi"}})],
            [("text", "被拒绝了")],
        ]),
        max_total=0,
    )
    runner = BackgroundRunner()
    _set_deps(manager, background_runner=runner)

    manager.run_subagent_background("跑个命令", "all")
    pending = _wait_pending(manager)
    assert pending, "应有待决审批"
    aid, _ev, _src = pending[0]
    assert manager.resolve_approval(aid, "deny") is True
    outs = runner.wait_all()
    assert outs and "被拒绝了" in outs[0], outs  # 拒绝结果进子上下文，子代理正常收敛
    print("✅ 异步子代理审批 deny（拒绝结果 → 子代理继续）")


def test_subagent_approval_cancel():
    """取消路径：cancel_all_pending 拒绝未决审批——子代理线程不空挂。"""
    from deeparche.core.background import BackgroundRunner

    _, _, _, manager, _ = make_parent(
        llm_factory=lambda: ScriptedLLM([
            [("tool", {"id": "s1", "name": "shell_execute", "arguments": {"command": "echo hi"}})],
            [("text", "取消后继续")],
        ]),
        max_total=0,
    )
    runner = BackgroundRunner()
    _set_deps(manager, background_runner=runner)

    manager.run_subagent_background("跑个命令", "all")
    pending = _wait_pending(manager)
    assert pending, "应有待决审批"
    n = manager.cancel_all_pending()
    assert n >= 1, f"应取消未决审批，实际 {n}"
    assert manager.pending_approvals() == []
    # 子代理线程收到 deny 后继续收敛（不空挂）
    outs = runner.wait_all()
    assert outs, "子代理应完成（不被强制关闭）"
    print("✅ 异步子代理审批取消（拒绝未决 → 子代理不空挂）")


# ============================================================
# 11. 执行模式约束（2026-08-03——execution_mode 三态）
# ============================================================

def test_execution_mode_priority():
    """三层优先级：类型约束 > 模型参数 > 默认同步。"""
    from deeparche.orch.subagent import SubAgentConfig

    auto_cfg = SubAgentConfig(name="a", description="auto")
    sync_cfg = SubAgentConfig(name="s", description="sync", execution_mode="sync")
    async_cfg = SubAgentConfig(name="y", description="async", execution_mode="async")

    # auto：模型决定（None/False → 同步；True → 后台）
    assert auto_cfg.effective_background(None) is False
    assert auto_cfg.effective_background(False) is False
    assert auto_cfg.effective_background(True) is True
    # sync：强制同步（忽略模型 background=true）
    assert sync_cfg.effective_background(True) is False
    assert sync_cfg.effective_background(None) is False
    # async：强制异步（忽略模型 background=false——审批保证）
    assert async_cfg.effective_background(False) is True
    assert async_cfg.effective_background(None) is True
    print("✅ execution_mode 三层优先级（约束 > 模型 > 默认同步）")


def test_execution_mode_parse():
    """预设 execution_mode → SubAgentConfig 透传（含非法回退）。"""
    from pathlib import Path
    import tempfile
    from deeparche.product.orch.agents import load_preset, preset_to_subagent_config

    with tempfile.TemporaryDirectory() as work:
        for name, mode, expected in (("research", "async", "async"),
                                     ("coding", "sync", "sync"),
                                     ("weird", "bogus", "auto"),
                                     ("plain", "", "auto")):
            d = Path(work) / name
            d.mkdir()
            extra = f'execution_mode = "{mode}"\n' if mode else ""
            (d / "agent.toml").write_text(
                f'[agent]\nname = "{name}"\ndescription = "x"\n'
                f'mode = "all"\n{extra}', encoding="utf-8")
            preset = load_preset(d)
            assert preset is not None, name
            cfg = preset_to_subagent_config(preset)
            assert cfg is not None
            assert cfg.execution_mode == expected, (name, cfg.execution_mode)
    print("✅ execution_mode 解析（async/sync/非法回退/缺省）")


def test_execution_mode_tool_effect():
    """工具层约束生效：sync 类型传 background=true 仍同步执行。"""
    from deeparche.core.background import BackgroundRunner
    from deeparche.orch.subagent import SubAgentConfig

    runner = BackgroundRunner()
    _, _, _, manager, _ = make_parent(
        llm_factory=lambda: ScriptedLLM([[("text", "完成")]]),
        max_total=0,
    )
    _set_deps(manager, background_runner=runner)
    from deeparche.product.tools.policy import PolicySpec as _PS

    # 覆盖 research 为 sync 约束
    manager._policy.configs["research"] = SubAgentConfig(
        name="research", description="检索",
        tool_policy=_PS(only_tools=("read",)),
        execution_mode="sync")
    # 工具 fn 直接调用（模型传 background=true——应被 sync 约束忽略 → 同步执行）
    from deeparche.builtin.subagent_tool import register_subagent_tool
    reg = manager._deps.parent_registry
    if not reg.has("subagent"):
        register_subagent_tool(reg, manager)
    result = reg.get("subagent").fn(task="研究", subagent_type="research", background=True)
    # 同步执行：直接返回 <subagent_result>（非占位）
    assert "<subagent_result" in result and "<background_task" not in result, result
    # async 类型：传 background=false 仍后台（占位）
    manager._policy.configs["research"] = SubAgentConfig(
        name="research", description="检索",
        tool_policy=_PS(only_tools=("read",)),
        execution_mode="async")
    result2 = reg.get("subagent").fn(task="研究", subagent_type="research", background=False)
    assert "<background_task" in result2, result2
    runner.wait_all()  # 清理后台任务
    print("✅ 工具层约束生效（sync 忽略 true / async 忽略 false）")


def test_subagent_lifecycle_tools():
    """异步生命周期工具（2026-08-04——对齐 MiMo actor wait/status/cancel）：
    subagent_wait 显式取结果（像同步调用）；status 查询；cancel 软取消。"""
    from deeparche.core.background import BackgroundRunner

    _, _, _, manager, _ = make_parent(
        llm_factory=lambda: ScriptedLLM([[("text", "子代理研究完成")]]),
        max_total=0,
    )
    runner = BackgroundRunner()
    _set_deps(manager, background_runner=runner)
    # 工具已注册（make_parent 的 register_subagent_tool 现在注册 4 个工具）
    reg = manager._deps.parent_registry
    assert reg.has("subagent_wait") and reg.has("subagent_status") and reg.has("subagent_cancel")

    out = reg.get("subagent").fn(task="任务", subagent_type="research",
                                 background=True)
    m = re.search(r'<background_task subagent_id="([^"]+)"', out)
    assert m, out
    sid = m.group(1)
    # 显式等待（像同步调用——取回结果）
    w = reg.get("subagent_wait").fn(subagent_id=sid, timeout_ms=8000)
    assert "子代理研究完成" in w, w
    # 已取走——自动注入不重复（notified）
    outs = runner.wait_all()
    assert not outs or "子代理研究完成" not in "".join(outs), outs
    # 状态查询（始终结构化 JSON）
    s = reg.get("subagent_status").fn(subagent_id=sid)
    detail = json.loads(s)
    assert detail["display_status"] == "completed", detail
    assert "完成" in detail["result_summary"], detail
    # 取消不在名单子代理：可见错误（统一 subagent_id）
    c = reg.get("subagent_cancel").fn(subagent_id="bg-999")
    assert "错误" in c and "不在当前名单" in c, c
    assert "subagent_id" in reg.get("subagent_cancel").parameters["properties"]
    assert "task_id" not in reg.get("subagent_cancel").parameters["properties"]
    assert reg.get("subagent_cancel").parameters["required"] == ["subagent_id"]
    assert "task_id" not in reg.get("subagent_wait").parameters["properties"]
    assert "status" in reg.get("subagent_list").parameters["properties"]
    assert "view" not in reg.get("subagent_list").parameters["properties"]
    # 参数缺失错误路径
    assert "错误" in reg.get("subagent_wait").fn(subagent_id="")
    print("✅ 异步生命周期工具（wait 显式取回 / status / cancel / 错误路径）")


def test_active_concurrent_access_safe():
    """_active 并发读写安全（2026-08-14 生产就绪——统一加锁）。

    背景：插入/删除无锁、list_active 无锁遍历——并发 close() pop 期间
    遍历可 RuntimeError（dictionary changed size during iteration）。
    修复：_active 读写统一 _active_lock（插入/删除/快照/配额长度）。
    """
    import threading

    _, _, _, manager, _ = make_parent(max_total=0)
    loop = manager._deps.parent_loop
    errors = []

    def insert_pop(n):
        try:
            for _ in range(50):
                sid = manager._new_subagent_id()
                with manager._active_lock:
                    manager._active[sid] = {"loop": loop, "context": None,
                                           "depth": 1, "type": "r"}
                with manager._active_lock:
                    manager._active.pop(sid, None)
        except Exception as exc:
            errors.append(exc)

    def iterate():
        try:
            for _ in range(200):
                manager.list_active()  # 无锁遍历回归点
                manager.cancel_all_subagents()  # 快照遍历
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=insert_pop, args=(n,)) for n in range(4)]
    threads += [threading.Thread(target=iterate) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors, f"并发访问不应崩溃: {errors}"
    assert len(manager._active) == 0, "无残留"
    print("✅ _active 并发读写安全（插入/删除/遍历 无竞态崩溃）")


# ============================================================
# 13. 回合结束统一收口（2026-08-18——空悬根治 + 死锁可终止）
# ============================================================

class HangingLLM:
    """LLM 流：首事件后挂起（模拟 LLM 挂起——死锁场景）。

    loop.cancel 置位 TurnToken 后流恢复时立即中断（每事件检查）；
    挂起有界（sleep 3s——对齐客户端超时兜底语义——线程收敛）。
    """

    def __init__(self):
        self.cancelled = False

    def stream(self, messages, tools=None, capabilities=None):
        yield SE(type="text", delta="开始")
        time.sleep(3)  # 模拟 LLM 挂起（有界——真实客户端超时兜底）
        yield SE(type="done", content="完成")


def _wait_active_empty(manager, timeout=6.0):
    """轮询等待活跃子代理清空（级联取消后线程收敛）。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not manager.list_active():
            return True
        time.sleep(0.1)
    return False


def test_finish_subagents_cancel():
    """finish_subagents("cancel")：终止活跃后台子代理（级联 loop.cancel +
    后台软取消）——不空悬（审批/回传不再丢弃）。"""
    from deeparche.core.background import BackgroundRunner
    runner = BackgroundRunner()
    _, _, _, manager, _ = make_parent(
        llm_factory=lambda: HangingLLM(),
        max_total=0,
    )
    _set_deps(manager, background_runner=runner)

    tid = manager.run_subagent_background("卡住任务", "all")
    # 等子代理注册（线程启动——_active 出现）
    deadline = time.time() + 3
    while time.time() < deadline and not manager.list_active():
        time.sleep(0.05)
    assert manager.list_active(), "子代理应已注册"

    # 取消前快照活跃 loop（快速取消后线程可能立即收敛并清空 _active）
    with manager._active_lock:
        loops = [info.get("loop") for info in manager._active.values()]
    assert loops, "活跃表应含子代理 loop"
    # 取消收口：终止全部（级联 loop.cancel——LLM 流恢复即中断）
    outs = manager.finish_subagents("cancel")
    assert outs == []
    # 子代理 loop 已级联取消（死锁可终止——is_cancelled 置位）
    assert all(getattr(l, "is_cancelled", False) for l in loops), \
        "cancel 应级联 loop.cancel"
    # 线程收敛（挂起有界 3s）→ 活跃表清空 + 后台任务软取消
    assert _wait_active_empty(manager), "子代理应终止（不空悬）"
    assert not runner.has_active()
    print("✅ finish_subagents(cancel)：级联终止子代理（死锁可终止——不空悬）")


def test_subagent_manager_concurrent_cancel():
    """OUT-000258：真实 manager N=3 后台子代理并发 cancel + cleanup。"""
    from deeparche.core.background import BackgroundRunner

    runner = BackgroundRunner()
    _, _, context, manager, _ = make_parent(
        llm_factory=lambda: HangingLLM(), max_concurrent=3, max_total=0)
    _set_deps(manager, background_runner=runner)
    for i in range(3):
        manager.run_subagent_background(
            f"卡住任务-{i}", "all", subagent_id=f"worker-{i}")
    deadline = time.time() + 4
    while time.time() < deadline and len(manager.list_active()) < 3:
        time.sleep(0.05)
    assert len(manager.list_active()) == 3, manager.list_active()
    with manager._active_lock:
        loops = [info.get("loop") for info in manager._active.values()]
    assert len(loops) == 3
    outs = manager.finish_subagents("cancel")
    assert outs == []
    assert all(getattr(l, "is_cancelled", False) for l in loops), \
        "N 个子代理 loop 必须全部 cancel"
    assert all(getattr(l.turn_token, "cancelled", False) for l in loops), \
        "每个 child token 必须 cancelled"
    assert _wait_active_empty(manager), "manager 子上下文必须清理完成"
    assert not runner.has_active()
    context.build_request()  # 主上下文无悬空 tool
    assert not any(t.role == "tool" for t in context.turns)
    print("✅ manager N=3 并发 cancel：child token/loop 取消 + cleanup")


def test_cancel_background_cascades_loop():
    """subagent_cancel 工具（cancel_background）：级联中断子代理 loop——
    死锁不再拖占用（此前纯软标记——线程继续跑——占用并发锁）。"""
    from deeparche.core.background import BackgroundRunner
    runner = BackgroundRunner()
    _, _, _, manager, _ = make_parent(
        llm_factory=lambda: HangingLLM(),
        max_total=0,
    )
    _set_deps(manager, background_runner=runner)

    tid = manager.run_subagent_background("卡住任务", "all")
    deadline = time.time() + 3
    while time.time() < deadline and not manager.list_active():
        time.sleep(0.05)
    assert manager.list_active(), "子代理应已注册"

    # 工具层取消（软标记 + 级联 loop.cancel——死锁可终止）
    assert manager.cancel_background(tid) is True
    with manager._active_lock:
        loops = [info.get("loop") for info in manager._active.values()]
    assert loops and all(getattr(l, "is_cancelled", False) for l in loops), \
        "cancel_background 应级联 loop.cancel"
    assert _wait_active_empty(manager), "子代理应收敛（线程结束——释放并发锁）"
    print("✅ cancel_background 级联（死锁可终止——软标记 + loop.cancel）")


def test_finish_subagents_wait():
    """finish_subagents("wait")：正常完成——等待后台子代理回传结果；
    等待被取消（cancel_check）→ 终止剩余（不空悬）。"""
    from deeparche.core.background import BackgroundRunner
    runner = BackgroundRunner()
    _, _, _, manager, _ = make_parent(
        llm_factory=lambda: ScriptedLLM([[("text", "研究完成")]]),
        max_total=0,
    )
    _set_deps(manager, background_runner=runner)

    # ① 正常等待：结果回传
    manager.run_subagent_background("快速任务", "all")
    outs = manager.finish_subagents("wait")
    assert outs and "研究完成" in outs[0], f"应回传子代理结果: {outs}"
    # ② 等待被取消（cancel_check 恒 True——用户 Ctrl+C 等不及）→ 终止剩余
    runner2 = BackgroundRunner()
    manager2, = None,  # placeholder
    from deeparche.core.background import BackgroundRunner as BR
    _, _, _, manager2, _ = make_parent(
        llm_factory=lambda: HangingLLM(),
        max_total=0,
    )
    _set_deps(manager2, background_runner=runner2)
    manager2.run_subagent_background("卡住任务", "all")
    deadline = time.time() + 3
    while time.time() < deadline and not manager2.list_active():
        time.sleep(0.05)
    outs2 = manager2.finish_subagents("wait", cancel_check=lambda: True)
    # 等待中断——内部转 cancel 终止（级联——线程收敛）
    assert _wait_active_empty(manager2), "取消等待应终止子代理（不空悬）"
    print("✅ finish_subagents(wait)：正常回传 + 取消中断→终止（不空悬）")


def test_wait_background_timeout_three_states():
    """wait_background 超时三态（2026-08-18 定稿）：None=配置默认/
    0=无限/-1=兼容 0。此前 `or 1800000` 吞 0、-1 负超时——修复。"""
    from deeparche.core.background import BackgroundRunner
    runner = BackgroundRunner()
    _, _, _, manager, _ = make_parent(
        llm_factory=lambda: ScriptedLLM([[("text", "完成")]]),
        max_total=0,
    )
    _set_deps(manager, background_runner=runner)
    _set_policy(manager, wait_timeout_ms=200)  # 配置默认（测试缩短——快速断言超时）

    # ① None（缺省）→ 配置默认（200ms）→ 慢任务超时（软结果——仍在运行）
    slow_holder = {"run": True}
    tid_slow = runner.submit(lambda: (time.sleep(5), "慢完成")[1], {},
                             cancel_callback=lambda: slow_holder.__setitem__("run", False))
    t0 = time.time()
    out_slow = manager.wait_background(tid_slow, None)
    assert "仍在运行" in out_slow, f"缺省应走配置默认超时: {out_slow}"
    assert time.time() - t0 < 2, "配置默认超时应快速返回"
    runner.cancel(tid_slow)

    # ② 0 → 无限等待（快任务完成返回结果——不超时）
    tid_fast = runner.submit(lambda: (time.sleep(0.3), "快完成")[1], {})
    out_fast = manager.wait_background(tid_fast, 0)
    assert "快完成" in out_fast, f"0=无限应等到完成: {out_fast}"

    # ③ -1 → 兼容映射 0（无限——快任务完成返回）
    tid_fast2 = runner.submit(lambda: (time.sleep(0.3), "快完成2")[1], {})
    out_neg = manager.wait_background(tid_fast2, -1)
    assert "快完成2" in out_neg, f"-1 应映射 0（无限等待）: {out_neg}"
    print("✅ wait_background 超时三态（None=配置默认/0=无限/-1=兼容）")


def test_background_persistent_sid_format():
    """persistent 后台子代理 sid 格式（统一随机 `sub-<12hex>`）：
    预生成 sid 走统一生成器 + reserve_sid，不再走 plain-id/旧 root 前缀序号。"""
    from deeparche.core.background import BackgroundRunner

    class FakeSM:
        """最小会话管理器（load_window 恒 None；save_index 空实现——不验证落盘）。"""

        def load_window(self, sid):
            return None

        def recover_window(self, sid):
            return None

        def reserve_sid(self, sid):
            return True

        def save_index(self, sid, **kw):
            return None

    runner = BackgroundRunner()
    _, _, _, manager, _ = make_parent(
        llm_factory=lambda: ScriptedLLM([[("text", "完成")]]),
        max_total=0,
    )
    _set_deps(manager, background_runner=runner)
    _set_deps(manager, session_mgr=FakeSM())
    # 开启 all 配置持久化（cfg.persistent——do_persist 判定输入）
    manager._policy.configs["all"] = SubAgentConfig(name="all", description="全工具",
                                             persistent=True)
    # 记录 _new_subagent_id 调用（persistent 场景不应走普通格式）
    called = {"n": 0}
    orig_new = manager._new_subagent_id

    def fake_new():
        called["n"] += 1
        return "plain-id-xxx"

    manager._new_subagent_id = fake_new
    ids = []
    try:
        for _ in range(2):
            tid = manager.run_subagent_background("任务", "all", persistent=True)
            deadline = time.time() + 5
            while time.time() < deadline and runner.get(tid).status == "running":
                time.sleep(0.05)
            result = runner.get(tid).result or ""
            assert called["n"] == 0, f"persistent 场景不应走普通 id 生成: {called}"
            assert "plain-id" not in result
            m = re.search(r'session="(sub-[0-9a-f]{12})"', result)
            assert m, f"结果应含 sub-<12hex> 持久 id: {result[:200]}"
            ids.append(m.group(1))
            assert r'status="ok"' in result, result[:200]
        assert ids[0] != ids[1], f"随机 sid 应唯一: {ids}"
    finally:
        manager._new_subagent_id = orig_new
    print("✅ persistent 后台子代理 sid 格式（统一随机 sub-<12hex> 唯一）")


def _fake_uuid_seq(values):
    """确定性 uuid4 替身序列（hex[:12] 为前 12 位，32 位 hex 总长）。"""
    return [type("_U", (), {"hex": f"{v:012x}" + "0" * 20})() for v in values]


def test_new_session_id_unified_generator():
    """统一会话 id 生成器：无前缀 12hex / 安全前缀 / 非法 prefix fail-visible。"""
    from unittest import mock

    from deeparche.orch.session import new_session_id

    u = type("_U", (), {
        "hex": "0123456789abcdef0123456789abcdef"})()
    with mock.patch("deeparche.orch.session.uuid4", return_value=u) as p_uuid:
        assert new_session_id() == "0123456789ab"
        assert new_session_id(prefix="") == "0123456789ab"
        assert new_session_id(prefix="sub-") == "sub-0123456789ab"
        assert new_session_id(prefix="test_1-x") == "test_1-x0123456789ab"
        assert p_uuid.call_count == 4
    # 无前缀随机输出仍 12 位 lowercase hex
    sid = new_session_id()
    assert re.fullmatch(r"[0-9a-f]{12}", sid), sid
    # 非 str → TypeError；非法字符 → ValueError（不静默清理/忽略）
    for bad, exc in ((None, TypeError), (123, TypeError),
                     (b"sub-", TypeError), ("sub/", ValueError),
                     ("sub\\", ValueError), ("sub ", ValueError),
                     (" sub", ValueError), ("sub\n", ValueError),
                     ("sub.", ValueError), ("sub:", ValueError),
                     ("sub x", ValueError)):
        try:
            new_session_id(prefix=bad)
        except exc as e:
            assert "prefix" in str(e), (bad, e)
        else:
            raise AssertionError(f"非法 prefix 应 fail-visible: {bad!r}")
    print("✅ new_session_id(prefix) 安全校验（主会话 12hex 不变 / 非法 fail-visible）")


def test_subagent_id_unified_random_and_allocator_removed():
    """持久/非持久统一 `sub-<12hex>` 随机唯一；旧 allocator 完全移除；
    非持久不落盘/不 reserve/不返回 session。"""
    import shutil
    import tempfile
    from dataclasses import fields
    from unittest import mock

    import deeparche.orch.subagent as subagent_mod
    from deeparche.orch.session import FileSessionStore

    # 旧顺序分配器/字段彻底移除（无残留/dead field/兼容 fallback）
    assert not hasattr(subagent_mod, "_SubAgentIdAllocator")
    assert "id_allocator" not in {f.name for f in fields(SubAgentDeps)}
    manager = make_parent(max_total=0)[3]
    assert not hasattr(manager, "_id_allocator")

    # 非持久：同生成器随机 `sub-<12hex>`；多线程/多次唯一；无 subagent- 前缀
    ids: list[str] = []
    lock = threading.Lock()

    def _gen_np():
        local = [manager._new_subagent_id() for _ in range(50)]
        with lock:
            ids.extend(local)

    threads = [threading.Thread(target=_gen_np) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(ids) == 200 and len(set(ids)) == 200, (len(ids), len(set(ids)))
    assert all(re.fullmatch(r"sub-[0-9a-f]{12}", s) for s in ids), ids[:5]
    assert not any(s.startswith("subagent-") for s in ids)
    other_mgr = make_parent(max_total=0)[3]
    assert other_mgr._new_subagent_id() not in set(ids)

    # 持久：同格式随机 + reserve_sid 并发唯一
    work = tempfile.mkdtemp(prefix="sub_alloc_")
    try:
        sm = FileSessionStore(sessions_dir=Path(work) / "sessions")
        _set_deps(manager, session_mgr=sm, parent_session_id="root-12345678-main")
        pids: list[str] = []

        def _gen_p():
            local = [manager._allocate_subagent_id(None, None, True)
                     for _ in range(10)]
            with lock:
                pids.extend(local)

        threads = [threading.Thread(target=_gen_p) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert len(pids) == 40 and len(set(pids)) == 40, (len(pids), len(set(pids)))
        assert all(re.fullmatch(r"sub-[0-9a-f]{12}", s) for s in pids), pids[:5]
        assert all("root-123" not in s for s in pids), "不得再含 root[:8] 前缀"

        # 非持久真实执行：不落盘 / 不 reserve / 不返回 session 属性
        work2 = tempfile.mkdtemp(prefix="sub_np_")
        try:
            sm2 = FileSessionStore(sessions_dir=Path(work2) / "sessions")
            calls = []
            orig_reserve = sm2.reserve_sid
            sm2.reserve_sid = lambda sid: (calls.append(sid) or orig_reserve(sid))
            _, _, _, mgr2, _ = make_parent(
                llm_factory=lambda: ScriptedLLM([[("text", "完成")]]),
                max_total=0)
            _set_deps(mgr2, session_mgr=sm2)
            mgr2._policy.configs["np"] = SubAgentConfig(
                name="np", description="无状态", persistent=False)
            r = mgr2.run_subagent("无状态任务", "np")
            assert r.status == "ok", r.output
            assert re.fullmatch(r"sub-[0-9a-f]{12}", r.subagent_id), r.subagent_id
            assert not getattr(r, "session_id", ""), "非持久不得回传 session"
            assert calls == [], f"非持久不得 reserve_sid: {calls}"
            assert list(sm2.sessions_dir.glob("*/events.jsonl")) == [], \
                "非持久不得落盘"
            assert not (sm2.sessions_dir / r.subagent_id).exists()
        finally:
            shutil.rmtree(work2, ignore_errors=True)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print("✅ 子代理 id 统一随机 sub-<12hex>（并发唯一/非持久零落盘零 reserve/allocator 已删）")


def test_persistent_id_reserve_retry_and_exhaustion():
    """持久 id 分配：首候选冲突自动重试；8 次耗尽 fail-visible 且无脏数据。"""
    import tempfile
    from pathlib import Path
    from unittest import mock

    from deeparche.orch import subagent as subagent_mod
    from deeparche.orch.session import FileSessionStore

    class FakeSM:
        def __init__(self, answers):
            self.answers = list(answers)
            self.calls = []

        def reserve_sid(self, sid):
            self.calls.append(sid)
            return self.answers.pop(0) if self.answers else False

    _, _, _, manager, _ = make_parent(max_total=0)
    # 候选由统一生成器 uuid4 驱动：sub-000000000001/002/003
    seq = _fake_uuid_seq([1, 2, 3])
    with mock.patch("deeparche.orch.session.uuid4", side_effect=seq):
        sm = FakeSM([False, False, True])
        _set_deps(manager, session_mgr=sm)
        sid = manager._allocate_subagent_id(None, None, True)
    assert sid == "sub-000000000003", sid
    assert sm.calls == [
        "sub-000000000001", "sub-000000000002", "sub-000000000003"], sm.calls
    assert subagent_mod.MAX_ID_ALLOC_ATTEMPTS == 8

    # 8 次全部冲突 → 明确 RuntimeError（无顺序/默认/root fallback；恰 8 次）
    sm_bad = FakeSM([False] * 8)
    _set_deps(manager, session_mgr=sm_bad)
    with mock.patch("deeparche.orch.session.uuid4",
                    side_effect=_fake_uuid_seq(range(1, 20))) as p_uuid:
        try:
            manager._allocate_subagent_id(None, None, True)
        except RuntimeError as exc:
            assert "无法分配唯一子代理会话 id" in str(exc), str(exc)
        else:
            raise AssertionError("reserve 耗尽必须 fail-visible")
    assert len(sm_bad.calls) == 8 and p_uuid.call_count == 8, (
        len(sm_bad.calls), p_uuid.call_count)

    # 完整 run_subagent 耗尽：不写名单/不落盘/不建目标（dirty=0）
    work = Path(tempfile.mkdtemp(prefix="sub_exhaust_"))
    try:
        sm_real = FileSessionStore(sessions_dir=work / "sessions")
        sm_real.reserve_sid = lambda sid: False
        _, _, _, mgr2, _ = make_parent(
            llm_factory=lambda: ScriptedLLM([[("text", "不应执行")]]),
            max_total=0)
        _set_deps(mgr2, session_mgr=sm_real)
        mgr2._policy.configs["x"] = SubAgentConfig(
            name="x", description="持久", persistent=True)
        with mock.patch("deeparche.orch.session.uuid4",
                        side_effect=_fake_uuid_seq(range(1, 20))) as p_uuid2:
            try:
                mgr2.run_subagent("任务", "x")
            except RuntimeError as exc:
                assert "无法分配唯一子代理会话 id" in str(exc), str(exc)
            else:
                raise AssertionError("run_subagent reserve 耗尽必须 fail-visible")
        assert p_uuid2.call_count == 8, p_uuid2.call_count
        roster = mgr2._load_roster()
        assert roster["entries"] == {} and roster["total_calls"] == 0, roster
        assert mgr2.list_active() == []
        assert list(sm_real.sessions_dir.glob("*")) == [], \
            "reserve 耗尽不得写会话目录"
    finally:
        import shutil
        shutil.rmtree(work, ignore_errors=True)
    print("✅ 持久 id reserve 冲突重试成功 / 8 次耗尽 fail-visible 无脏数据")


def test_background_resume_loads_history():
    """后台续接加载历史（2026-08-18 修复——真实测试暴露：续接无记忆）：
    用户显式传 subagent_id（续接）→ fresh_id=False → loaded 分支恢复
    历史消息——子代理上下文含上次会话（记忆恢复——与 /sessions resume 同语义）。
    此前 fresh_id 无条件 True——续接跳过加载——全新上下文——记忆失效。

    验证方式：上下文感知 LLM（读 messages——若含上次 user 任务则"记得"，
    否则"无记忆"）——真验证 loaded 恢复（ScriptedLLM 固定脚本是假阳性）。"""
    from deeparche.core.background import BackgroundRunner

    class ContextAwareLLM:
        """按上下文回复：续接时 messages 含历史 user 任务（≥2 条 user——
        当前任务 + 上次任务）→ "我记得"；首次（仅当前任务）→ "已记住"。
        每个子代理是新实例（llm_factory）——不能用 _turn 计数。"""

        def stream(self, messages, tools=None, capabilities=None):
            user_msgs = [str(m.get("content", "")) for m in messages
                         if m.get("role") == "user"]
            has_history = len(user_msgs) >= 2  # 续接：历史 + 当前任务
            delta = ("我记得：今天天气真好" if has_history
                     else "已记住：今天天气真好")
            yield SE(type="text", delta=delta)
            yield SE(type="done", usage=None)

    runner = BackgroundRunner()
    _, _, _, manager, _ = make_parent(
        llm_factory=lambda: ContextAwareLLM(),
        max_total=0,
    )
    _set_deps(manager, background_runner=runner)
    # P3 2B：子代理持久化走 events.jsonl——用真实 FileSessionStore 验证续接。
    import tempfile as _tf
    from deeparche.orch.session import FileSessionStore
    _work = _tf.mkdtemp(prefix="bg_resume_")
    _set_deps(manager, session_mgr=FileSessionStore(
        sessions_dir=Path(_work) / "sessions"))
    manager._policy.configs["all"] = SubAgentConfig(name="all", description="全工具",
                                             persistent=True)

    # ① 首次（预生成 sid——fresh_id=True——新会话落盘）
    tid1 = manager.run_subagent_background("记住：今天天气真好", "all",
                                           persistent=True)
    deadline = time.time() + 6
    while time.time() < deadline and runner.get(tid1).status == "running":
        time.sleep(0.05)
    r1 = runner.get(tid1).result or ""
    assert 'session="sub-' in r1, f"首次应落盘返回 session: {r1[:150]}"
    assert "已记住" in r1, f"首次执行: {r1[:150]}"
    sid = r1.split('session="')[1].split('"')[0]

    # ② 续接（显式 subagent_id——fresh_id=False——加载历史——记忆恢复）
    # 上下文感知 LLM 读 messages——若 loaded 恢复则含"记住"任务 → "我记得"
    tid2 = manager.run_subagent_background(
        "告诉我你记住的那句话", "all", subagent_id=sid, persistent=True)
    deadline = time.time() + 6
    while time.time() < deadline and runner.get(tid2).status == "running":
        time.sleep(0.05)
    r2 = runner.get(tid2).result or ""
    assert "我记得：今天天气真好" in r2, \
        f"续接应恢复记忆（loaded 历史进子代理上下文）: {r2[:200]}"
    assert "无记忆" not in r2
    print("✅ 后台续接加载历史（上下文感知验证——loaded 历史真实进入子代理上下文）")


def test_subagent_model_override():
    """运行期 subagent model 参数保留（0.50.0 D24：类型配置不再指定模型）：
    参数非 None → 构建独立 LLM（继承父供应商协议/端点/凭证）；None → 继承父。"""
    from deeparche.core.background import BackgroundRunner

    class FakeLLM2:
        """假 LLM（mock 构建产物——避免真实连接）；父 LLM 带假 adapter
        （model 属性——覆盖分支读取用）。"""

        def __init__(self, adapter=None):
            self.adapter = adapter

        def stream(self, messages, tools=None, capabilities=None):
            yield SE(type="done", usage=None)

    runner = BackgroundRunner()
    _, _, _, manager, _ = make_parent(llm_factory=None, max_total=0)
    _set_deps(manager, background_runner=runner)
    # 父 LLM：假实现 + 假 adapter（model=parent-model——覆盖分支对比用；
    # 完整连接字段——覆盖分支读取传给 mock build）
    manager._deps.parent_loop.llm = FakeLLM2(
        adapter=type("A", (), {
            "model": "parent-model", "protocol": "compatible",
            "base_url": "https://x", "api_key": "k",
            "thinking": None, "max_output_tokens": 100, "sampling": None})())

    # ① 运行期 model 参数：build_llm_client 收到目标模型（mock——断言传递）
    calls = []
    import deeparche.orch.providers as prov_mod
    # 2026-10-19 修：原位写的是 `sub_mod.build_llm_client if hasattr(...) else None`
    # ——`sub_mod` 并不导出该名字 ⇒ orig_build 恒为 None，finally 里又把
    # `prov_mod.build_llm_client` 恢复成 None ⇒ **跨文件污染**：后续任何调用
    # `build_llm_client(...)` 的测试都报 'NoneType' object is not callable
    # （实测 test_w02_agent_fields 两项仅在串跑时红）。存档必须取自**被改的那个模块**。
    orig_build = prov_mod.build_llm_client
    prov_mod.build_llm_client = lambda **kw: (calls.append(kw) or FakeLLM2())
    try:
        manager._policy.configs["all"] = SubAgentConfig(
            name="all", description="全工具")
        r1 = manager.run_subagent("任务", "all", model="child-model")
        assert r1.status == "ok", r1.output[:200]
        assert calls and calls[0]["model"] == "child-model", \
            f"build_llm_client 应收到运行期模型: {calls}"
        assert calls[0]["protocol"] == "compatible", "继承父供应商协议"

        # ② 未传 model：不触发构建（calls 不再增长）
        n_before = len(calls)
        r2 = manager.run_subagent("任务", "all")
        assert r2.status == "ok", r2.output[:200]
        assert len(calls) == n_before, "model=None 不应构建新 LLM（继承父）"
    finally:
        prov_mod.build_llm_client = orig_build
    print("✅ 子代理运行期 model 参数（传递/继承父供应商/None 继承父）")


def test_creation_gate_enabled_false():
    """S2 enabled=false：工具在、创建 denied、不建 child/不耗配额；
    既有 child 的 list/cancel_all 管理仍可用（工具调用同拒绝）。"""
    from deeparche.core.errors import PERMISSION_DENIED, ToolError

    loop, registry, ctx, manager, _ = make_parent(
        llm_factory=lambda: ScriptedLLM([[("text", "完成")]]),
        enabled=False)
    assert "subagent" in registry.names, registry.names
    assert "subagent_list" in registry.names, registry.names
    assert manager.total_calls == 0

    r = manager.run_subagent("任务", "research")
    assert r.status == "denied", r.output
    assert "enabled=false" in r.output and "[subagent] enabled" in r.output
    assert manager.total_calls == 0, "denied 不得消耗配额"
    assert not manager.list_active(), "denied 不得建 child"

    # 工具面同样 denied（工具仍存在——schema 不变）
    for _kw in ({}, {"background": True}):
        try:
            registry.get("subagent").fn(
                task="任务", subagent_type="research", **_kw)
        except ToolError as exc:
            assert exc.code == PERMISSION_DENIED, exc
            assert "enabled=false" in str(exc), exc
        else:
            raise AssertionError(
                f"enabled=false 时工具创建调用必须 denied（{_kw}）")
    assert not manager.list_background_tasks(), "denied 不得建后台任务"

    # 既有 child：管理族仍可用（list 看到活跃条目；cancel_all 可执行）
    class _FakeLoop:
        tools = ToolRegistry()

        def cancel(self):
            pass

    manager._active["sub-existing"] = {
        "loop": _FakeLoop(), "context": None, "depth": 1,
        "type": "research", "tracker": None, "sub_manager": None}
    # 管理权威 = 当前名单：既有条目在名单中可见（enabled=false 不影响管理）
    manager.add_roster_entry("sub-existing")
    listed = registry.get("subagent_list").fn()
    assert "sub-existing" in listed, listed
    assert "配额:" in listed, listed
    canceled = registry.get("subagent_cancel_all").fn(scope="active")
    assert "已终止全部活跃子代理" in canceled, canceled
    print("✅ enabled=false（工具在/创建 denied/零配额；既有 child 管理可用）")


def test_creation_gate_max_depth():
    """S2 max_depth：depth>=max_depth 创建 denied（含当前 depth/max_depth）；
    0=不限；拒绝发生在配额之前（total_calls 不增长）。"""
    _, _, _, manager, _ = make_parent(
        llm_factory=lambda: ScriptedLLM([[("text", "完成")]]),
        max_total=10, max_depth=2)
    # depth=0/1 允许；depth=2（=max）拒绝
    assert manager.run_subagent("任务", "research").status == "ok"
    _set_policy(manager, depth=1)
    assert manager.run_subagent("任务", "research").status == "ok"
    _set_policy(manager, depth=2)
    before = manager.total_calls
    r = manager.run_subagent("任务", "research")
    assert r.status == "denied", r.output
    assert "depth=2" in r.output and "max_depth=2" in r.output, r.output
    assert "[subagent] max_depth" in r.output, r.output
    assert manager.total_calls == before, "到顶拒绝不得消耗配额"
    assert not manager.list_active()

    # 0 = 不限：depth=5 仍可创建
    _set_policy(manager, depth=5, max_depth=0)
    assert manager.run_subagent("任务", "research").status == "ok"

    # 负数/非法 policy → fail-visible（构造期）
    for bad in (-1, 1.5, True):
        try:
            SubAgentPolicy(max_depth=bad)
        except ValueError as exc:
            assert "max_depth" in str(exc), exc
        else:
            raise AssertionError(f"max_depth={bad!r} 应 fail-visible")
    print("✅ max_depth 调用闸（0/1/到顶 denied + 0=不限 + 非法 fail-visible）")


def test_tool_schema_stable_across_depth_and_enabled():
    """S2/I4：工具 schema/描述不随 depth 或 enabled 变化（调用闸不是视图）。"""
    import json

    def _schemas(**policy_kw):
        _, registry, _, _, _ = make_parent(**policy_kw)
        raw = [json.dumps(s, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":")) for s in registry.list_schemas()]
        return sorted(raw)

    base = _schemas()
    assert _schemas(depth=3) == base, "depth 不应改变工具 schema"
    assert _schemas(max_depth=0, depth=9) == base, "max_depth 不应改变 schema"
    assert _schemas(enabled=False) == base, "enabled=false 不得删除/改写工具"
    print("✅ 工具 schema 不随 depth/enabled 变化（调用闸语义）")


def test_nested_parallel_via_package_provider():
    """S2：并行嵌套（无 allow_nested）——每个 child 的 provider 绑定自己的
    manager；两个 child 各创建自己的 grandchild，互不串线。"""
    from concurrent.futures import ThreadPoolExecutor

    class NestedLLM:
        def __init__(self, tag: str):
            self.tag = tag
            self._turn = 0

        def stream(self, messages, tools=None, capabilities=None):
            self._turn += 1
            if self._turn == 1:
                yield SE(type="tool_call", tool_call={
                    "id": "t1", "name": "subagent",
                    "arguments": {"task": f"grand-{self.tag}",
                                  "subagent_type": "all"}})
            else:
                yield SE(type="text", delta=f"done-{self.tag}")
            yield SE(type="done", usage=None)

    tags = ["a", "b"]
    import threading as _th
    _lk = _th.Lock()

    def _factory():
        with _lk:
            tag = tags.pop(0)
        return NestedLLM(tag)

    loop, reg, ctx, manager, _ = make_parent(
        llm_factory=_factory, max_total=0, max_depth=3,
        scope_builder=_package_scope_builder())
    manager._policy.configs["all"] = SubAgentConfig(
        name="all", description="全工具")

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(manager.run_subagent, "child-a", "all")
        f2 = pool.submit(manager.run_subagent, "child-b", "all")
        r1, r2 = f1.result(timeout=60), f2.result(timeout=60)
    assert r1.status == "ok", r1.output[:300]
    assert r2.status == "ok", r2.output[:300]
    outs = {r1.output, r2.output}
    assert any("done-a" in o for o in outs), outs
    assert any("done-b" in o for o in outs), outs
    print("✅ 并行嵌套（每 child 独立 provider/manager；无 allow_nested）")


def test_close_recursive_cleanup():
    """close 递归清理（2026-08-19 深度硬闸——审计补覆盖）：子代理关闭时
    终止其嵌套子代理（沿树传播——不空悬——幂等）。**不调 cancel_all_
    background**（共享 runner 误伤自己——2026-08-19 修复）。"""
    from deeparche.core.background import BackgroundRunner
    runner = BackgroundRunner()
    _, _, _, manager, _ = make_parent(
        llm_factory=lambda: ScriptedLLM([[("text", "完成")]]),
        max_total=0,
    )
    _set_deps(manager, background_runner=runner)

    # 构造带嵌套 manager 的活跃条目（模拟嵌套场景——子代理 close 时清理）
    class FakeSubManager:
        def __init__(self):
            self.cancelled_sub = 0
            self.cancelled_bg = 0

        def cancel_all_subagents(self):
            self.cancelled_sub += 1

        def cancel_all_background(self):
            self.cancelled_bg += 1

    fake = FakeSubManager()
    with manager._active_lock:
        manager._active["subagent-999"] = {
            "loop": None, "context": None, "depth": 2,
            "type": "all", "sub_manager": fake}

    manager.close("subagent-999")
    assert fake.cancelled_sub == 1, "close 应终止嵌套子代理"
    assert fake.cancelled_bg == 0, \
        "close 不得调 cancel_all_background（共享 runner 误伤自己——2026-08-19 修复）"
    assert not manager.list_active(), "活跃表应清空"

    # 无嵌套 manager 的条目——close 幂等（不崩）
    with manager._active_lock:
        manager._active["subagent-998"] = {
            "loop": None, "context": None, "depth": 1, "type": "all"}
    manager.close("subagent-998")
    assert not manager.list_active()
    # 不存在的 id——幂等
    manager.close("ghost")
    print("✅ close 递归清理（仅终止嵌套子代理——不误伤共享后台——幂等）")


def test_background_subagent_not_self_cancelled():
    """回归（2026-08-19 真实测试暴露）：后台子代理完成后不得被自己 close
    的递归清理取消——bg-1 正常完成（此前 cancel_all_background 误伤自己
    ——"已由用户取消（会话结束）"）。"""
    from deeparche.core.background import BackgroundRunner

    runner = BackgroundRunner()
    _, _, _, manager, _ = make_parent(
        llm_factory=lambda: ScriptedLLM([[("text", "记住完成")]]),
        max_total=0,
    )
    _set_deps(manager, background_runner=runner)
    manager._policy.configs["all"] = SubAgentConfig(name="all", description="全工具")

    tid = manager.run_subagent_background("记住：测试", "all")
    deadline = time.time() + 8
    while time.time() < deadline and runner.get(tid).status == "running":
        time.sleep(0.05)
    task = runner.get(tid)
    assert task.status == "done", f"子代理应正常完成（不被自己取消）: {task.status} {task.error}"
    assert "记住完成" in (task.result or ""), f"结果应含子代理输出: {task.result}"
    assert "已由用户取消" not in (task.error or ""), "不得误伤自己"
    print("✅ 后台子代理不被自己取消（close 递归清理修复——正常完成）")


def test_allow_model_change_switch():
    """模型选择开关语义（2026-08-19 P3'——申请模式）：全局关闭时
    model/thinking_effort 参数被拒绝（可感知提示——报告关闭字段——模型
    向用户申请开启）；开启后正常执行。

    2026-10-19（用户裁定）：全局开关默认已改 **true**（允许申请）⇒ 本用例的
    拒绝分支须**显式配 `allow_model_change=False`** 才可达。"""
    loop, registry, context, manager, _ = make_parent(
        llm_factory=lambda: ScriptedLLM([[("text", "完成")]]),
        allow_model_change=False,    # 2026-10-19：默认 true ⇒ 显式关才测拒绝分支
    )

    # ① 全局显式关闭：model 参数 → denied（可感知提示——申请）
    r = manager.run_subagent("任务", "research", model="deepseek-v4-pro")
    assert r.status == "denied" and "allow_model_change" in r.output, r.output
    assert "申请" in r.output, r.output

    # ② thinking_effort 参数同样拒绝（一体语义——供应商/模型/思考强度）
    r2 = manager.run_subagent("任务", "research", thinking_effort="high")
    assert r2.status == "denied" and "allow_model_change" in r2.output, r2.output

    # ③ 开启后：正常执行（模型单段——继承父 adapter 同源——父无 adapter
    # 时保持 llm_factory 产物——不崩）
    _set_policy(manager, allow_model_change=True)
    r3 = manager.run_subagent("任务", "research", model="deepseek-v4-pro")
    assert r3.status == "ok", r3.output[:200]
    print("✅ 模型选择开关（关闭拒绝+申请提示/开启生效）")


def test_model_override_dual_segment():
    """model 双段解析（2026-08-19 P3'）：provider/model 跨供应商——未找到
    供应商拒绝（可用列表）/凭证缺失拒绝（环境变量提示）/合法解析（build
    _llm_client 收到 spec 参数——mock 避免真实连接）。"""
    import deeparche.orch.providers as prov_mod
    from deeparche.orch.providers import ProviderSpec

    class FakeLLM:
        def stream(self, messages, tools=None, capabilities=None):
            yield SE(type="text", delta="完成")
            yield SE(type="done", usage=None)

    calls = []
    orig_build = prov_mod.build_llm_client
    prov_mod.build_llm_client = lambda **kw: (calls.append(kw) or FakeLLM())
    try:
        loop, registry, context, manager, _ = make_parent(
            llm_factory=lambda: ScriptedLLM([[("text", "完成")]]))
        _set_policy(manager, allow_model_change=True)
        _set_deps(manager, providers={
            "mock": ProviderSpec(
                id="mock", name="Mock", base_url="https://mock/v1",
                api_key="${MOCK_KEY_NOT_SET}", protocol="compatible",
                models=("mock-1", "mock-2"), default_model="mock-1"),
        })
        # 目标模型配置（2026-08-19 修复断言：模型覆盖参数必须来自目标
        # 模型 [models.*]——不得继承父 adapter 运行值——max_tokens 注入
        # 父 max 导致 API 拒绝——真实测试暴露）
        _set_deps(manager, toml_config={
            "models": {"mock-1": {"max_output_tokens": 8192,
                                  "thinking_efforts": ["low", "high"]}},
        })

        # ① 未找到供应商 → denied（提示可用列表 + model_info 指引）
        r = manager.run_subagent("任务", "research", model="ghost/mock-1")
        assert r.status == "denied" and "未找到供应商" in r.output, r.output

        # ② 凭证缺失 → denied（提示环境变量——安全边界）
        r2 = manager.run_subagent("任务", "research", model="mock/mock-1")
        assert r2.status == "denied" and "凭证缺失" in r2.output, r2.output
        assert "MOCK_KEY_NOT_SET" in r2.output, r2.output

        # ③ 合法（注入凭证）→ build_llm_client 收到 spec 参数（跨供应商）
        import os
        os.environ["MOCK_KEY_NOT_SET"] = "k"
        try:
            r3 = manager.run_subagent("任务", "research", model="mock/mock-1")
            assert r3.status == "ok", r3.output[:200]
            assert calls and calls[-1]["protocol"] == "compatible" \
                and calls[-1]["base_url"] == "https://mock/v1" \
                and calls[-1]["model"] == "mock-1", calls
            # 2026-08-19 修复：max_output_tokens 来自目标模型 [models.*]
            # 配置（8192）——而非父 adapter 运行值（父无 adapter——默认
            # 注入父 max 即 bug——真实测试 max_tokens 393216 传给 mimo）
            assert calls[-1]["max_output_tokens"] == 8192, \
                f"max_output_tokens 应来自目标模型配置: {calls[-1]}"
            # thinking 来自目标模型配置（通配/具体——mock-1 具体节无
            # thinking 键 → 通配默认 true——档位默认 high）
            assert calls[-1]["thinking"] is not None, "thinking 应构造"
        finally:
            del os.environ["MOCK_KEY_NOT_SET"]
    finally:
        prov_mod.build_llm_client = orig_build
    print("✅ model 双段解析（未找到/凭证缺失拒绝——合法解析 spec 参数）")


def test_thinking_effort_reject():
    """thinking_effort 档位拒绝（2026-08-19 P3'——**拒绝+提示重选非降级**——
    避免不可控）：无效档位 → denied + 可用档位提示；有效档位放行。"""
    loop, registry, context, manager, _ = make_parent(
        llm_factory=lambda: ScriptedLLM([[("text", "完成")]]))
    _set_policy(manager, allow_model_change=True)
    _set_deps(manager, toml_config={
        "models": {"*": {"thinking_efforts": ["low", "medium", "high"]}}})

    # ① 无效档位（max 不在 [models.*] 通配档位）→ denied + 可用档位提示
    r = manager.run_subagent("任务", "research", model="mock-x",
                             thinking_effort="max")
    assert r.status == "denied" and "无效" in r.output, r.output
    assert "low/medium/high" in r.output, r.output
    assert "重新选择" in r.output, r.output

    # ② 有效档位 → 放行（单段 model 无父 adapter——保持 llm_factory 产物）
    r2 = manager.run_subagent("任务", "research", model="mock-x",
                              thinking_effort="low")
    assert r2.status == "ok", r2.output[:200]
    print("✅ thinking_effort 档位（无效拒绝+可用提示/有效放行——非降级）")


def test_instance_hooks_chain():
    """hooks 配置链（2026-08-19 P3'——完整实例化——用户语义）：类型 hooks
    （自身定义优先）→ 全局默认（[hooks] paths）→ 无——**不继承父运行值**；
    工具参数 hooks=False 显式关闭。hook 生效经 before_llm_call 修改 messages
    观察（RecordMessagesLLM 记录——真实加载——非 mock）。"""
    import tempfile
    from pathlib import Path

    class RecordLLM:
        """记录每次 LLM 调用的 messages（hook 注入标记可观察）。"""

        def __init__(self):
            self.seen: list[list] = []

        def stream(self, messages, tools=None, capabilities=None):
            self.seen.append(messages)
            yield SE(type="text", delta="完成")
            yield SE(type="done", usage=None)

    work = tempfile.mkdtemp(prefix="hook_")
    try:
        # hook 类必须继承 AgentHook（六方法契约——hooks_loader 显式校验）
        (Path(work) / "type_hook.py").write_text(
            "from deeparche.core.hooks import AgentHook\n"
            "class TypeHook(AgentHook):\n"
            "    def before_llm_call(self, ctx, messages):\n"
            "        return messages + [{'role': 'user', 'content': 'TYPE-HOOK-MARK'}]\n",
            encoding="utf-8")
        (Path(work) / "global_hook.py").write_text(
            "from deeparche.core.hooks import AgentHook\n"
            "class GlobalHook(AgentHook):\n"
            "    def before_llm_call(self, ctx, messages):\n"
            "        return messages + [{'role': 'user', 'content': 'GLOBAL-HOOK-MARK'}]\n",
            encoding="utf-8")
        (Path(work) / "parent_hook.py").write_text(
            "from deeparche.core.hooks import AgentHook\n"
            "class ParentHook(AgentHook):\n"
            "    def before_llm_call(self, ctx, messages):\n"
            "        return messages + [{'role': 'user', 'content': 'PARENT-HOOK-MARK'}]\n",
            encoding="utf-8")

        # 父 loop 带自己的 hook（运行值——验证子代理**不继承**父运行值）
        from deeparche.product.orch.hooks_loader import load_hooks
        parent_hooks = load_hooks(["parent_hook.py:ParentHook"], work)
        registry = ToolRegistry()
        registry.add(name="read", description="读",
                     parameters={"type": "object", "properties": {}},
                     fn=lambda: "x", read_only=True)
        parent_ctx = ContextManager(system_message="父系统")
        parent_loop = AgentLoop(llm=None, context=parent_ctx, tools=registry,
                                hooks=parent_hooks)
        llm_rec = RecordLLM()
        manager = SubAgentManager(
            _deps(parent_loop=parent_loop, parent_registry=registry,
                         llm_factory=lambda: llm_rec, work_dir=work,
                         # hooks 加载回调注入（平台零产品依赖——S3）：产品 hooks_loader
                         hooks_loader=load_hooks),
            SubAgentPolicy(configs={
                "research": SubAgentConfig(name="research", description="检索")}),
        )

        def mark(seen: list) -> str:
            text = "".join(str(m) for m in seen[-1]) if seen else ""
            return text

        # ① 无任何 hooks 配置 → 无标记（不继承父运行值——父有 ParentHook）
        r = manager.run_subagent("任务", "research")
        assert r.status == "ok", r.output[:200]
        assert "PARENT-HOOK-MARK" not in mark(llm_rec.seen), \
            "子代理不得继承父运行值 hooks"
        assert "TYPE-HOOK-MARK" not in mark(llm_rec.seen) \
            and "GLOBAL-HOOK-MARK" not in mark(llm_rec.seen)

        # ② 类型 hooks（自身定义优先于全局）→ TYPE 标记
        llm_rec2 = RecordLLM()
        _set_deps(manager, llm_factory=lambda: llm_rec2)
        manager._policy.configs["research"] = SubAgentConfig(
            name="research", description="检索",
            hooks=["type_hook.py:TypeHook"])
        _set_policy(manager, global_hooks=["global_hook.py:GlobalHook"])
        r2 = manager.run_subagent("任务", "research")
        assert r2.status == "ok", r2.output[:200]
        assert "TYPE-HOOK-MARK" in mark(llm_rec2.seen), "类型 hooks 应生效"
        assert "GLOBAL-HOOK-MARK" not in mark(llm_rec2.seen), \
            "类型 hooks 存在时全局不叠加（自身定义优先）"

        # ③ 无类型 hooks → 全局默认生效
        llm_rec3 = RecordLLM()
        _set_deps(manager, llm_factory=lambda: llm_rec3)
        manager._policy.configs["research"] = SubAgentConfig(name="research",
                                                      description="检索")
        r3 = manager.run_subagent("任务", "research")
        assert r3.status == "ok", r3.output[:200]
        assert "GLOBAL-HOOK-MARK" in mark(llm_rec3.seen), "全局默认应生效"

        # ④ 工具参数 hooks=False → 显式关闭（全局也不加载）
        llm_rec4 = RecordLLM()
        _set_deps(manager, llm_factory=lambda: llm_rec4)
        r4 = manager.run_subagent("任务", "research", hooks=False)
        assert r4.status == "ok", r4.output[:200]
        assert "GLOBAL-HOOK-MARK" not in mark(llm_rec4.seen), \
            "hooks=False 应显式关闭"
    finally:
        import shutil
        shutil.rmtree(work, ignore_errors=True)
    print("✅ hooks 配置链（类型→全局→无/不继承父运行值/显式关闭）")


def test_collect_pending_approvals_recursive():
    """递归审批收集（2026-08-19 P4——嵌套审批可达）：collect_pending_
    approvals 沿树收集全部层 pending——父 tick 不再漏嵌套 manager。"""
    from deeparche.core.background import BackgroundRunner

    runner = BackgroundRunner()
    _, _, _, manager, _ = make_parent(llm_factory=None, max_total=0)
    _set_deps(manager, background_runner=runner)

    # 构造两层嵌套 manager（子 manager 挂父活跃条目——模拟嵌套场景）
    class FakeEvent:
        type = "confirm_request"
        tool_name = "shell_execute"
        tool_arguments = {"command": "x"}

    def make_nested(parent, depth):
        sub_mgr = SubAgentManager(
            _deps(parent_loop=parent._deps.parent_loop,
                         parent_registry=parent._deps.parent_registry),
            SubAgentPolicy(
                configs={"x": SubAgentConfig(name="x", description="x")},
                depth=depth))
        return sub_mgr

    sub1 = make_nested(manager, 1)
    sub2 = make_nested(sub1, 2)
    # S3：整棵树共享 root broker（嵌套 manager 原样继承同一实例）。
    sub1._approval_broker = manager._approval_broker
    sub2._approval_broker = manager._approval_broker
    # 父注册 1 个 pending + 子1 注册 1 个 + 孙2 注册 1 个（broker 单源
    # pending；root 视图全树可达——旧 _pending_approvals 双路径已删除）
    ev = FakeEvent()
    ev.request_id = "req-parent"
    entry1 = manager._approval_broker.register(
        manager=manager, event=ev, subagent_id="subagent-1",
        type_name="x", source="父")
    ev2 = FakeEvent()
    ev2.request_id = "req-child"
    entry2 = manager._approval_broker.register(
        manager=sub1, event=ev2, subagent_id="subagent-2",
        type_name="x", source="子1")
    ev3 = FakeEvent()
    ev3.request_id = "req-grand"
    entry3 = manager._approval_broker.register(
        manager=sub2, event=ev3, subagent_id="subagent-3",
        type_name="x", source="孙2")

    # 父活跃条目挂子 manager（树只读视图的锚点）
    with manager._active_lock:
        manager._active["subagent-1"] = {
            "loop": None, "context": None, "depth": 1,
            "type": "x", "sub_manager": sub1}
    with sub1._active_lock:
        sub1._active["subagent-2"] = {
            "loop": None, "context": None, "depth": 2,
            "type": "x", "sub_manager": sub2}

    collected = manager.collect_pending_approvals()
    # 3 层 pending 全部可达（broker 单源；root 视图全树）
    sources = {c[3] for c in collected}
    assert sources == {"父", "子1", "孙2"}, f"全层待决应可达: {sources}"
    assert len(collected) == 3
    # resolve 用所属 manager（元组首元素）——嵌套 pending 可被正确解决
    for amgr, aid, _ev, _src in collected:
        assert amgr.resolve_approval(aid, "approve") is True, \
            "所属 manager 应能 resolve（父 tick 不再漏嵌套）"
    assert manager.pending_approvals() == [] and sub1.pending_approvals() == [] \
        and sub2.pending_approvals() == [], "全部解决后各层待决清空"
    assert entry1.done.is_set() and entry2.done.is_set() and entry3.done.is_set()
    print("✅ 递归审批收集（broker 单源——全层 pending 可达/所属 manager resolve）")


def test_nested_persistent_session_no_collision():
    """嵌套持久会话 sid 碰撞修复（2026-08-19 真实测试暴露——用户嵌套
    测试报告"子子代理 session 回显父会话"）。

    根因：save 发生在 _drive **之后**——子子代理在父 _drive 期间分配 sid
    时，load() 查不到"已分配未落盘"的父会话——碰撞递增失效——子子代理
    与父共享 sid（随后相互覆盖落盘——用户观察为回显）。
    修复：分配即登记（FileSessionStore.reserve_sid——内存占用表）——子子
    代理回传自己的独立 sid——落盘互不覆盖。"""
    import shutil
    import tempfile
    from pathlib import Path

    from deeparche.orch.session import FileSessionStore

    class NestedLLM2:
        """子代理 LLM：第一轮调 subagent(persistent=true)；后续轮记录
        工具结果（子子代理返回的 session 属性可观察）。"""

        def __init__(self):
            self.tool_results: list[str] = []
            self._turn = 0

        def stream(self, messages, tools=None, capabilities=None):
            self._turn += 1
            for m in messages:
                if m.get("role") == "tool" \
                        and "subagent_result" in str(m.get("content", "")):
                    self.tool_results.append(str(m["content"]))
            if self._turn == 1:
                yield SE(type="tool_call", tool_call={
                    "id": "t1", "name": "subagent",
                    "arguments": {"task": "记住测试句",
                                  "subagent_type": "all",
                                  "persistent": True}})
            else:
                yield SE(type="text", delta="完成")
            yield SE(type="done", usage=None)

    work = tempfile.mkdtemp(prefix="nsess_")
    try:
        sm = FileSessionStore(sessions_dir=Path(work) / "sessions")
        main_sid = "157875cc-main"
        registry = ToolRegistry()
        registry.add(name="read", description="读",
                     parameters={"type": "object", "properties": {}},
                     fn=lambda: "x", read_only=True)
        loop = AgentLoop(llm=None, context=ContextManager("父"), tools=registry)

        child_llm = NestedLLM2()
        mgr = SubAgentManager(
            _deps(parent_loop=loop, parent_registry=registry,
                         llm_factory=lambda: child_llm,
                         session_mgr=sm, parent_session_id=main_sid),
            SubAgentPolicy(
                configs={"all": SubAgentConfig(name="all", description="全工具",
                                               persistent=True)},
                max_total=0),
        )
        from deeparche.builtin.subagent_tool import register_subagent_tool
        _set_deps(mgr, capability_scope_builder=_package_scope_builder())
        register_subagent_tool(registry, mgr)

        r = mgr.run_subagent("嵌套测试", "all", persistent=True)
        assert r.status == "ok", r.output[:200]
        assert r.session_id, "主子代理应回传持久 sid"
        # 子子代理回传自己的 sid（≠ 主子代理——碰撞修复核心断言）
        assert child_llm.tool_results, "子子代理应执行"
        import re
        m = re.search(r'<subagent_result[^>]* session="([^"]+)"',
                      child_llm.tool_results[0])
        assert m, f"子子代理结果应含 session 属性: {child_llm.tool_results[0][:200]}"
        grand_sid = m.group(1)
        assert grand_sid != r.session_id, \
            f"子子代理不得与父共享 sid（碰撞）: {grand_sid} == {r.session_id}"
        assert re.fullmatch(r"sub-[0-9a-f]{12}", r.session_id), r.session_id
        assert re.fullmatch(r"sub-[0-9a-f]{12}", grand_sid), grand_sid
        assert not r.session_id.startswith(f"sub-{main_sid[:8]}-"), \
            "新持久 id 不得再含 root[:8] 前缀/序号"
        # 落盘各自独立（互不覆盖）
        # P3 2B：子代理改走 events.jsonl（load 只读事件真源）。
        assert sm.load_window(r.session_id) is not None, "主子代理会话应落盘"
        assert sm.load_window(grand_sid) is not None, "子子代理会话应落盘"
        # reserve_sid 基本语义：未占用 True/重复 False/落盘后 False
        assert sm.reserve_sid("sub-zzz-1") is True
        assert sm.reserve_sid("sub-zzz-1") is False, "重复登记应 False"
        assert sm.reserve_sid(r.session_id) is False, "已落盘应 False"
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print("✅ 嵌套持久 sid 碰撞修复（分配即登记——子子代理独立 sid——互不覆盖）")


def test_agent_management_tools():
    """智能体管理工具集（2026-08-19 阶段4——用户语义 e/b/批量终止）：
    session_info（查询/检索/所有权拒绝）——list_subagents（active/persistent/
    配额头）——cancel_all_agents（scope 语义）。"""
    import shutil
    import tempfile
    from pathlib import Path

    from deeparche.orch.session import FileSessionStore

    work = tempfile.mkdtemp(prefix="mgmt_")
    try:
        sm = FileSessionStore(sessions_dir=Path(work) / "sessions")
        _, _, _, manager, _ = make_parent(
            llm_factory=lambda: ScriptedLLM([[("text", "完成")]]),
            max_total=0)
        _set_deps(manager, session_mgr=sm)
        _set_deps(manager, parent_session_id="parent-1")

        # ① session_info：不在当前名单 → 明确错误
        out = manager.session_info("sub-none-1")
        assert "不在当前名单" in out, out

        # ② 持久子代理执行后——session_info 查询（元数据 + 消息）
        manager._policy.configs["research"] = SubAgentConfig(
            name="research", description="检索", persistent=True)
        r = manager.run_subagent("记住：机密代号阿尔法")
        assert r.status == "ok" and r.session_id, r.output[:120]
        out2 = manager.session_info(r.session_id)
        assert "research" in out2 and "消息数" in out2, out2
        assert "机密代号" in out2, out2  # 完整消息可见

        # ③ 检索（query 命中）
        out3 = manager.session_info(r.session_id, query="阿尔法")
        assert "机密代号" in out3 and "检索无命中" not in out3, out3
        out4 = manager.session_info(r.session_id, query="不存在的词")
        assert "检索无命中" in out4, out4

        # ④ 无父身份/root/lineage 授权：父会话 id 变化不影响当前名单成员访问；
        #    不在当前名单的另一 manager 不可操作（管理权威=当前名单）
        _set_deps(manager, parent_session_id="other-parent")
        out5 = manager.session_info(r.session_id)
        assert "会话:" in out5 and "会话不存在" not in out5, out5
        other = SubAgentManager(
            _deps(parent_loop=manager._deps.parent_loop,
                  parent_registry=manager._deps.parent_registry,
                  session_mgr=sm, parent_session_id="other-parent"),
            SubAgentPolicy(max_total=0))
        assert "不在当前名单" in other.session_info(r.session_id)

        # ⑤ list_subagents：名单概览（含配额头）
        out6 = manager.list_subagents()
        assert "配额" in out6 and r.session_id in out6, out6
        out7 = manager.list_subagents(status="adopted")
        assert "当前名单为空" in out7 or r.session_id not in out7, out7

        # ⑥ cancel_all_agents：scope 语义
        out8 = manager.cancel_all_agents("background")
        assert "软取消" in out8, out8
        out9 = manager.cancel_all_agents("active")
        assert "终止全部活跃子代理" in out9, out9
        out10 = manager.cancel_all_agents("bad")
        assert "scope" in out10, out10
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print("✅ 管理工具集（会话查询/检索/名单权威/列表/批量终止）")


# ============================================================
# 22. 用户通道注入文案表（D2 2026-10-16——[prompts].inject_messages）
# ============================================================

# 冻结基线（改动前的实跑输出——逐字节断言"未配置即不变"）
_D2_DEFAULT_APPROVAL_TIMEOUT = (
    "[子代理审批超时] 审批等待超时（父代理未处理弹窗）——工具调用被拒绝。"
    "这是可恢复错误：父代理稍后重试即可。")
_D2_DEFAULT_APPROVAL_UNAVAILABLE = (
    "[子代理审批不可用] 子代理审批通道未开启，工具调用被默认拒绝——审批未弹出"
    "（不是用户拒绝）。这是可恢复错误：父代理改用 background=true 调用重试即可"
    "启用审批弹窗。")
_D2_DEFAULT_WAIT_TIMEOUT = (
    "[子代理等待超时] 任务 {task_id} 在 {shown} 内未完成——任务仍在运行"
    "（超时 ≠ 失败）：可再次 subagent_wait（更长 timeout_ms）继续等待，"
    "或 subagent_status 查询；仅确认卡死才 subagent_cancel")
_D2_DEFAULT_BG_STARTED = (
    "子代理后台执行中——完成后结果在后续边界可取回；"
    "若最终答复需要结果先调用 subagent_wait(subagent_id)，不要轮询或重复此任务")


class _StubConfirmSubLoop:
    """`_drive_handle_confirm` 的 loop 侧替身（只记 resolve_confirm 收到的决策）。"""

    def __init__(self):
        self.decisions = []

    def resolve_confirm(self, decision):
        self.decisions.append(decision)


def _d2_confirm_note(manager, *, allow_pending: bool) -> str:
    """驱动 `_drive_handle_confirm` 的"默认拒绝"分支，返回写给模型的那条 note。

    两路：`allow_pending=True` + 审批等待超时（父侧无人处理弹窗）；
    `allow_pending=False`（审批通道未开启的显式防御分支）。两路都只在
    `sync_denied_notes` 落一条说明。
    """
    import types

    from deeparche.orch.subagent import SubAgentDriver, _DriveState

    if allow_pending:
        manager._wait_approval = lambda *a, **k: "timeout"   # 父侧始终不答
    sub_loop = _StubConfirmSubLoop()
    st = _DriveState()
    ev = types.SimpleNamespace(tool_name="shell_execute",
                               tool_arguments={"command": "echo hi"})
    SubAgentDriver._drive_handle_confirm(
        manager, sub_loop, "subagent-1", ev, None, allow_pending, st)
    assert sub_loop.decisions == (["timeout"] if allow_pending else ["deny"]), \
        f"审批终态必须保真（timeout 不降级为 deny）: {sub_loop.decisions}"
    assert len(st.sync_denied_notes) == 1, st.sync_denied_notes
    return st.sync_denied_notes[0]


def test_inject_messages_override_effective():
    """D2（2026-10-16）：`[prompts].inject_messages` 覆盖**生效**（四处文案）。

    覆盖面：子代理审批超时 / 审批不可用（orch/subagent.py）、子代理等待超时
    （orch/subagent_background.py）、后台占位**内部文案**
    （builtin/subagent_tool.py 经 `register_subagent_tool(inject_messages=…)`）。
    判据：**配了就完全接管**——输出逐字等于覆盖值（`{task_id}` / `{shown}`
    等占位符由消费方填充）。
    """
    import re

    from deeparche.core.background import BackgroundRunner

    _, _, _, manager, _ = make_parent(max_total=0)
    runner = BackgroundRunner()
    _set_deps(manager, background_runner=runner)
    _set_policy(
        manager,
        inject_messages={
            "subagent_approval_timeout": "D2-TIMEOUT",
            "subagent_approval_unavailable": "D2-UNAVAILABLE",
            "subagent_wait_timeout": "D2-WAIT[{task_id}]@{shown}",
        },
        wait_timeout_ms=200)   # 缩短超时——超时分支快速可达

    # ① 审批等待超时（父侧无人处理弹窗）
    assert _d2_confirm_note(manager, allow_pending=True) == "D2-TIMEOUT"
    # ② 审批通道未开启（allow_pending=False 的显式防御分支）
    assert _d2_confirm_note(manager, allow_pending=False) == "D2-UNAVAILABLE"

    # ③ 等待超时（慢任务 + 短超时 ⇒ "仍在运行"分支；占位符由消费方填充）
    holder = {"run": True}
    tid = runner.submit(lambda: (time.sleep(5), "慢完成")[1], {},
                        cancel_callback=lambda: holder.__setitem__("run", False))
    assert manager.wait_background(tid, None) == f"D2-WAIT[{tid}]@0s"
    runner.cancel(tid)

    # ④ 后台占位：`<background_task id=…>` 是协议标签（恒由框架生成），
    #    可配的只有内部文案——结构不得因覆盖而改变
    reg = ToolRegistry()
    register_subagent_tool(
        reg, manager,
        inject_messages={"subagent_background_started": "D2-BG[{task_id}]"})
    out = reg.get("subagent").fn(task="研究", subagent_type="research",
                                 background=True)
    m = re.fullmatch(
        r'<background_task subagent_id="([^"]+)">(.*)</background_task>',
        out, re.S)
    assert m, f"标签结构必须保持（协议面不可配）: {out!r}"
    assert m.group(2) == f"D2-BG[{m.group(1)}]", out
    runner.wait_all()
    print("✅ 注入文案覆盖生效（审批超时/审批不可用/等待超时/后台占位内部文案）")


def test_inject_messages_default_bytes_unchanged():
    """D2（2026-10-16）：**未配置**注入表 ⇒ 四处文案与改动前逐字节相同。

    未配置的形态不止"缺字段"：空表 / 键值为空串 / 键值非字符串都必须回落内置
    默认（`inject_text` 的 override 语义——空串不能表达"关闭该段"，与
    `shell_notes` / `global_rules` 同约定）。
    """
    import re

    from deeparche.core.background import BackgroundRunner

    _, _, _, manager, _ = make_parent(max_total=0)
    runner = BackgroundRunner()
    _set_deps(manager, background_runner=runner)
    _set_policy(manager, wait_timeout_ms=200)   # inject_messages 缺省 = None

    assert _d2_confirm_note(manager, allow_pending=True) \
        == _D2_DEFAULT_APPROVAL_TIMEOUT
    assert _d2_confirm_note(manager, allow_pending=False) \
        == _D2_DEFAULT_APPROVAL_UNAVAILABLE

    tid = runner.submit(lambda: (time.sleep(5), "慢完成")[1], {})
    assert manager.wait_background(tid, None) \
        == _D2_DEFAULT_WAIT_TIMEOUT.format(task_id=tid, shown="0s")
    runner.cancel(tid)

    # 后台占位：不传 inject_messages（＝既有调用面）⇒ 与冻结基线逐字节相同
    reg = ToolRegistry()
    register_subagent_tool(reg, manager)
    out = reg.get("subagent").fn(task="研究", subagent_type="research",
                                 background=True)
    m = re.fullmatch(
        r'<background_task subagent_id="([^"]+)">(.*)</background_task>',
        out, re.S)
    assert m, out
    assert m.group(2) == _D2_DEFAULT_BG_STARTED, out
    assert out == (f'<background_task subagent_id="{m.group(1)}">'
                   f"{_D2_DEFAULT_BG_STARTED}</background_task>"), out
    runner.wait_all()

    # 空表 / 空串 / 非字符串 ⇒ 回落内置默认（与"未配置"同字节）
    for _overrides in ({}, {"subagent_approval_timeout": ""},
                       {"subagent_approval_timeout": 123}):
        _set_policy(manager, inject_messages=_overrides)
        assert _d2_confirm_note(manager, allow_pending=True) \
            == _D2_DEFAULT_APPROVAL_TIMEOUT, _overrides
    print("✅ 未配置注入表：四处文案逐字节不变（None/空表/空串/非字符串均回落）")


def test_multiple_subagent_cancel():
    """OUT-000257：N 个子代理 token 同时 cancel，主上下文不悬空。"""
    from deeparche.core.turn_token import TurnToken
    from deeparche.core.context import ContextManager
    from deeparche.core.types import Part, Turn

    parent = TurnToken("parent")
    children = [parent.child() for _ in range(3)]
    for child in children:
        child.cancel("user")
    assert all(c.cancelled for c in children)
    assert not parent.cancelled, "子取消不得反向取消父"
    ctx = ContextManager("S")
    ctx.add_user("u")
    ctx.add_assistant(Turn(role="assistant", parts=[Part(
        type="tool_call", tool_call_id="c1", tool_name="t",
        tool_arguments={})]))
    ctx.add_tool_result("c1", "t", "ok")
    ctx.build_request()
    print("✅ 多子代理 cancel：children 取消、父保持、主上下文合法")


def test_child_cost_identity_and_nested_recursion():
    """阶段3/DEC-000130：child entries 由名单+子会话 cost_data 派生（owner 区分）。"""
    from deeparche.llm.pricing import CostTracker, ModelPricing
    from deeparche.product.orch.cost_view import (
        derive_child_cost, roster_child_cost_rows, subagent_cost_entries,
    )

    def _cost(amount: float):
        p = ModelPricing(input_price=amount, output_price=0.0, symbol="$")
        ct = CostTracker(pricing=p)
        ct.add(Usage(input_tokens=1_000_000), at=1.0)
        return ct.to_dict()

    class _SM:
        def __init__(self, records):
            self._records = records

        def load_window(self, sid):
            return self._records.get(sid)

    # A. 两个兄弟 child：局部 entry_id 相同，但按 owner 加作用域区分。
    sm = _SM({
        "sib-1": {"cost_data": _cost(1.0)},
        "sib-2": {"cost_data": _cost(2.0)},
    })
    roster = [{"subagent_id": "sib-1", "label": "A"},
              {"subagent_id": "sib-2", "label": "B"}]
    siblings = subagent_cost_entries(sm, roster)
    assert len(siblings) == 2, siblings
    assert {e.owner for e in siblings} == {"subagent:sib-1", "subagent:sib-2"}
    assert len({e.entry_id for e in siblings}) == 2, \
        "兄弟 child entry_id 不得因局部序号冲突"
    assert sum(float(e.total.amount) for e in siblings if e.total) == 3.0

    # B. 缺失/legacy/multi-unit/空 structured：partial/unknown，不伪造 0。
    missing = derive_child_cost(None)
    assert missing["cost"] is None and missing["partial"] and missing["unknown"]
    legacy = derive_child_cost({"turn_costs": [{"cost": 0.20}]})
    assert legacy["cost"] is None and legacy["partial"] and legacy["unknown"]
    multi = derive_child_cost({"structured": {"turn_costs": [
        {"total_by_unit": {"USD": "1.00", "EUR": "2.00"}}]}})
    assert multi["cost"] is None and multi["partial"] and multi["unknown"]
    assert multi["unit_costs"] == {"USD": 1.0, "EUR": 2.0}, multi
    empty = derive_child_cost({"structured": {"turn_costs": []}})
    assert empty["cost"] is None and empty["partial"] and empty["unknown"]
    known = derive_child_cost({
        "total": {"input_tokens": 1},
        "structured": {"turn_costs": [
            {"total_by_unit": {"USD": "0.30"}}]}})
    assert known["cost"] == 0.30, known
    assert known["partial"] is False and known["unknown"] is False, known

    # C. 名单+子会话派生行：缺失会话标 partial/unknown；不读旧 sys 事件。
    rows = roster_child_cost_rows(sm, roster + [{"subagent_id": "gone"}])
    by_id = {r["subagent_id"]: r for r in rows}
    assert by_id["sib-1"]["cost"] == 1.0 and not by_id["sib-1"]["partial"]
    assert by_id["gone"]["cost"] is None
    assert by_id["gone"]["partial"] and by_id["gone"]["unknown"]
    assert not hasattr(SubAgentManager, "child_cost_entries"), \
        "旧 sys_subagent_result 消费残留应已移除"
    print("✅ 阶段3：child 独立成本 owner/缺失 partial·unknown/旧 sys 消费残留移除")

# ============================================================
# 23. S3 树可见性 / tree-flat / 控制经直接父
# ============================================================

def _tree_manager(loop, registry, *, sid: str, parent: str, root: str,
                  lineage: tuple, broker, session_mgr=None,
                  configs=None) -> SubAgentManager:
    """构造挂在既有树上的 manager（S3 可见性/控制矩阵用）。"""
    return SubAgentManager(
        _deps(parent_loop=loop, parent_registry=registry,
              session_id=sid, parent_session_id=parent,
              root_session_id=root, lineage=lineage,
              approval_broker=broker, session_mgr=session_mgr),
        SubAgentPolicy(configs=configs or {}, max_total=0))


class _TreeFakeLoop:
    def __init__(self):
        self.tools = ToolRegistry()
        self.cancelled = False

    def cancel(self):
        self.cancelled = True


class _TreeMeta:
    def __init__(self, sid: str, name: str = "", count: int = 0):
        self.session_id = sid
        self.name = name
        self.message_count = count


class _TreeStore:
    """最小 SessionStore：只供 persistent 树视图（list_sessions/load_window）。"""

    def __init__(self, records: dict):
        self._records = records

    def list_sessions(self):
        return [r["meta"] for r in self._records.values()]

    def load_window(self, sid: str):
        return self._records.get(sid)


def _tree_record(sid: str, *, parent: str, root: str, lineage: list,
                 agent: str = "all") -> dict:
    return {
        "meta": _TreeMeta(sid, name=sid, count=1),
        "checkpoint": {
            "agent_type": "subagent", "agent": agent,
            "parent": parent, "root": root, "lineage": lineage,
            "status": "ok",
        },
        "transcript": [],
    }


def test_tree_visibility_tree_flat_and_control():
    """S3：子树只读可见；兄弟不可见；active/persistent 同口径；tree/flat；
    root 对孙代定向操作经直接父（wait/status/cancel/cancel_subagent）。"""
    from deeparche.core.background import BackgroundRunner

    loop, registry, _ctx, root_mgr, _ = make_parent(max_total=0)
    _set_deps(root_mgr, session_id="root", parent_session_id="root",
              root_session_id="root", lineage=())
    broker = root_mgr._approval_broker
    child_a = _tree_manager(loop, registry, sid="child-A", parent="root",
                            root="root", lineage=("root",), broker=broker)
    child_b = _tree_manager(loop, registry, sid="child-B", parent="root",
                            root="root", lineage=("root",), broker=broker)
    grand_a = _tree_manager(loop, registry, sid="grand-A", parent="child-A",
                            root="root", lineage=("root", "child-A"),
                            broker=broker)

    fa1, fa2, fb1, fg = (_TreeFakeLoop(), _TreeFakeLoop(),
                         _TreeFakeLoop(), _TreeFakeLoop())
    root_mgr._active["child-A"] = {
        "loop": fa1, "context": None, "depth": 1, "type": "all",
        "sub_manager": child_a}
    root_mgr._active["child-B"] = {
        "loop": fa2, "context": None, "depth": 1, "type": "all",
        "sub_manager": child_b}
    child_a._active["grand-A"] = {
        "loop": fg, "context": None, "depth": 2, "type": "all",
        "sub_manager": grand_a}
    child_b._active["grand-B"] = {
        "loop": fb1, "context": None, "depth": 2, "type": "all",
        "sub_manager": None}

    # 管理权威 = 当前名单：root 名单可见其成员；子 manager 名单独立隔离
    root_mgr.add_roster_entry("child-A")
    root_mgr.add_roster_entry("child-B", label="分支B")
    child_a.add_roster_entry("grand-A")
    child_b.add_roster_entry("grand-B")

    out_root = root_mgr.list_subagents()
    assert "child-A" in out_root and "child-B" in out_root and "分支B" in out_root, out_root
    assert "grand-A" not in out_root, "名单不跨 manager 共享/不伪造树层级"
    out_a = child_a.list_subagents()
    assert "grand-A" in out_a and "child-B" not in out_a, out_a
    out_b = child_b.list_subagents()
    assert "grand-B" in out_b and "child-A" not in out_b, out_b

    # 管理工具只接受当前名单 id；非成员 fail-visible（无兄弟/父身份授权旁路）
    treg = registry
    st = treg.get("subagent_status").fn(subagent_id="grand-A")
    assert "错误" in st and "不在当前名单" in st, st
    rm = treg.get("subagent_remove").fn(subagent_id="grand-A")
    assert "错误" in rm and "不在当前名单" in rm, rm
    assert "当前名单为空" not in treg.get("subagent_list").fn()
    root_listed = json.loads(
        json.dumps([e for e in root_mgr.subagent_list()["entries"]]))
    assert {e["subagent_id"] for e in root_listed} == {"child-A", "child-B"}

    # 低层后台任务仍按 manager 隔离（兄弟 manager 不可见/操作）
    runner = BackgroundRunner()
    _set_deps(grand_a, background_runner=runner)
    _set_deps(child_b, background_runner=BackgroundRunner())
    gate = threading.Event()
    tid = runner.submit(lambda: (gate.wait(5) and "tree-done"), {})
    try:
        assert "运行中" in root_mgr.status_background(tid), \
            root_mgr.status_background(tid)
        assert "不存在" in child_b.status_background(tid), \
            "兄弟 manager 不得看到/操作其它分支 task"
        wait_out = root_mgr.wait_background(tid, timeout_ms=50)
        assert "未完成" in wait_out, wait_out
        assert root_mgr.cancel_background(tid) is True
        assert "不存在" not in root_mgr.status_background(tid)
    finally:
        gate.set()
        runner.wait_all()
        runner.cancel_all()

    # 定向取消活跃子代理：root -> child-A（直接父）-> grand-A
    assert root_mgr.cancel_subagent("grand-A") is True
    assert fg.cancelled, "direct parent must cancel grandchild loop"
    assert child_b.cancel_subagent("grand-A") is False
    print("✅ 名单可见性（当前名单权威/多 manager 隔离）+ 低层控制经直接父")


class _TreeScriptLLM:
    """无状态 3+ 层脚本：按任务文本决定 subagent/shell；工具结果后收敛。

    同一实例会被嵌套层继承（P3：嵌套 manager 用 parent_loop.llm）——因此
    不能靠轮次计数，必须靠各层自己的消息（任务文本 + tool 结果）。
    """

    def __init__(self, errors: list | None = None, *,
                 fail_level3: bool = False):
        self.errors = errors if errors is not None else []
        self.fail_level3 = fail_level3

    def stream(self, messages, tools=None, capabilities=None):
        text = "\n".join(str(m.get("content") or "") for m in messages)
        task = ""
        for m in reversed(messages):
            if m.get("role") == "user":
                task = str(m.get("content") or "")
                break
        has_tool = any(m.get("role") == "tool" for m in messages)
        if self.fail_level3 and "level3" in task and not has_tool:
            self.errors.append("level3-boom")
            raise RuntimeError("level3-boom")
        if has_tool:
            out = f"done:{task}"
            yield SE(type="text", delta=out)
            yield SE(type="done", content=out)
            return
        if "level3" in task:
            yield SE(type="tool_call", tool_call={
                "id": "t-shell", "name": "shell_execute",
                "arguments": {"command": "echo hi"}})
            yield SE(type="done", usage=None)
        elif "level2" in task:
            yield SE(type="tool_call", tool_call={
                "id": "t-l3", "name": "subagent",
                "arguments": {"task": "level3", "subagent_type": "all"}})
            yield SE(type="done", usage=None)
        elif "level1" in task:
            yield SE(type="tool_call", tool_call={
                "id": "t-l2", "name": "subagent",
                "arguments": {"task": "level2", "subagent_type": "all"}})
            yield SE(type="done", usage=None)
        else:
            out = f"done:{task}"
            yield SE(type="text", delta=out)
            yield SE(type="done", content=out)


def _depth3_manager(wd: str, *, llm, session_mgr=None, approval_timeout_s=None,
                    extra_deps=None):
    loop, reg, _ctx, mgr, calls = make_parent(
        llm_factory=lambda: llm, max_total=0, max_depth=0,
        scope_builder=_package_scope_builder(),
        approval_timeout_s=approval_timeout_s)
    changes = dict(work_dir=wd, session_id="root", parent_session_id="root",
                   root_session_id="root", lineage=(), session_mgr=session_mgr)
    changes.update(extra_deps or {})
    _set_deps(mgr, **changes)
    mgr._policy.configs["all"] = SubAgentConfig(
        name="all", description="全工具", persistent=session_mgr is not None)
    return mgr, calls


def _wait_pending_entries(manager, timeout=20.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        entries = manager._approval_broker.pending_entries(manager)
        if entries:
            return entries
        time.sleep(0.05)
    return []


def _active_chain(root_mgr):
    """取当前 3 层活跃 manager 链（root -> L1 -> L2 -> L3 的创建链）。"""
    chain = []
    mgr = root_mgr
    for _ in range(3):
        with mgr._active_lock:
            items = list(mgr._active.items())
        if not items:
            break
        sid, info = items[0]
        chain.append((mgr, sid, info))
        mgr = info.get("sub_manager")
        if mgr is None:
            break
    return chain


def test_depth3_approval_single_pending_dual_view_terminal():
    """S3：depth3 审批单源——broker 一条 pending；兄弟不可见；port 双视图对齐；
    root 一次 decision、port 一次 terminal；审计 root/origin/lineage。"""
    from deeparche.product.orch.approval import audit_path

    wd = scratch_path("s3_appr_")
    llm = _TreeScriptLLM()
    mgr, calls = _depth3_manager(wd, llm=llm)
    results = []
    th = threading.Thread(
        target=lambda: results.append(mgr.run_subagent("level1", "all")),
        daemon=True)
    th.start()
    entries = _wait_pending_entries(mgr)
    assert len(entries) == 1, f"root broker 必须恰一条 pending: {entries}"
    entry = entries[0]
    aid, ev, source = mgr.pending_approvals()[0]
    assert ev.tool_name == "shell_execute", ev.tool_name
    assert "第" in source and "all" in source, source
    assert entry.request_id and aid == entry.request_id
    assert entry.root_session_id == "root", entry.root_session_id
    assert entry.origin_session_id not in ("", "root"), entry.origin_session_id
    assert len(entry.lineage) == 3, entry.lineage  # root > L1 > L2
    assert entry.lineage[0] == "root"
    assert entry.port is not None and entry.port.list_pending(), \
        "origin port 必须持有同一条请求（双视图对齐）"
    assert [r.request_id for r in entry.port.list_pending()] == [entry.request_id]

    # 兄弟/无关分支不可见（root 可见全树）
    sibling = _tree_manager(mgr._deps.parent_loop, mgr._deps.parent_registry,
                            sid="sibling", parent="root", root="root",
                            lineage=("root",), broker=mgr._approval_broker)
    assert sibling.pending_approvals() == []
    assert sibling.collect_pending_approvals() == []

    assert mgr.resolve_approval(aid, "approve") is True
    assert mgr.resolve_approval(aid, "deny") is False, "首答生效——exactly-once"
    assert mgr.pending_approvals() == []
    assert entry.port.list_pending() == [], "terminal 后 port 视图同步清空"
    th.join(timeout=40)
    assert not th.is_alive(), "审批后整棵调用链应收敛"
    assert results and results[0].status == "ok", results
    assert calls == ["echo hi"], calls
    events = [e for e in entry.port.context.events
              if e.kind == "sys_approval"
              and e.payload.get("request_id") == entry.request_id]
    assert [e.payload["status"] for e in events] == ["requested", "approved"], \
        events
    assert all(e.payload.get("root_session_id") == "root" for e in events)
    assert all(e.payload.get("origin_session_id") == entry.origin_session_id
               for e in events)
    audit = audit_path(wd).read_text(encoding="utf-8", errors="replace")
    assert "root: root" in audit and "lineage:" in audit, audit
    assert "shell_execute" in audit and "approve" in audit, audit
    print("✅ S3 depth3 审批：单 pending/兄弟不可见/双视图/单终态/审计谱系")


def test_depth3_approval_timeout_and_cancel_collect_subtree():
    """S3：depth3 审批 timeout/cancel 经 origin port 收口唯一终态。"""
    wd = scratch_path("s3_appr_to_")
    llm = _TreeScriptLLM()
    mgr, calls = _depth3_manager(wd, llm=llm, approval_timeout_s=1.0)
    result = []
    th = threading.Thread(
        target=lambda: result.append(mgr.run_subagent("level1", "all")),
        daemon=True)
    th.start()
    entries = _wait_pending_entries(mgr, timeout=10)
    assert entries, "depth3 审批应登记"
    entry = entries[0]
    th.join(timeout=40)
    assert not th.is_alive()
    assert calls == [], "超时不得执行工具"
    assert mgr.pending_approvals() == []
    events = [e for e in entry.port.context.events
              if e.kind == "sys_approval"
              and e.payload.get("request_id") == entry.request_id]
    assert [e.payload["status"] for e in events] == ["requested", "timeout"], \
        events
    assert result and result[0].status == "ok", result

    # cancel_all_pending：depth3 pending 被树级收口
    llm2 = _TreeScriptLLM()
    mgr2, calls2 = _depth3_manager(scratch_path("s3_appr_ca_"), llm=llm2)
    th2 = threading.Thread(
        target=lambda: mgr2.run_subagent("level1", "all"), daemon=True)
    th2.start()
    entries2 = _wait_pending_entries(mgr2, timeout=10)
    assert entries2
    entry2 = entries2[0]
    n = mgr2.cancel_all_pending()
    assert n >= 1, n
    assert mgr2.pending_approvals() == []
    th2.join(timeout=40)
    assert not th2.is_alive()
    assert calls2 == [], "取消不得执行工具"
    events2 = [e for e in entry2.port.context.events
               if e.kind == "sys_approval"
               and e.payload.get("request_id") == entry2.request_id]
    assert [e.payload["status"] for e in events2] == ["requested", "cancelled"], \
        events2
    print("✅ S3 depth3 审批 timeout/cancel：origin port 唯一终态、子树收口")


def test_depth3_forced_close_idempotent_and_no_orphans():
    """S3 TreeScope：depth3 强制 close 递归收口；幂等；无活跃/pending 残留。"""
    llm = _TreeScriptLLM()
    mgr, calls = _depth3_manager(scratch_path("s3_close_"), llm=llm)
    results = []
    th = threading.Thread(
        target=lambda: results.append(mgr.run_subagent("level1", "all")),
        daemon=True)
    th.start()
    entries = _wait_pending_entries(mgr)
    assert entries, "close 前应有 depth3 pending"
    chain = _active_chain(mgr)
    assert len(chain) >= 3, f"应捕获 3 层活跃 manager: {chain}"
    mgrs = [c[0] for c in chain]
    mgr.close_all()
    th.join(timeout=40)
    assert not th.is_alive(), "强制 close 后调用链必须收敛"
    assert calls == [], "未批准工具不得执行"
    assert mgr.pending_approvals() == []
    for m in mgrs:
        assert m.list_active() == [], f"{m} 不得留活跃条目"
    # 幂等：重复 close 不抛、不改变状态
    mgr.close_all()
    for m in mgrs:
        m.close_all()
    assert mgr.list_active() == []
    print("✅ S3 TreeScope depth3 强制 close：递归/幂等/无孤儿活跃或 pending")


def test_depth3_cancel_all_tree_cascade():
    """S3：cancel_all(active) 沿树级联（root → L1 → L2 → L3），不绕过父。"""
    llm = _TreeScriptLLM()
    mgr, calls = _depth3_manager(scratch_path("s3_cancel_all_"), llm=llm)
    results = []
    th = threading.Thread(
        target=lambda: results.append(mgr.run_subagent("level1", "all")),
        daemon=True)
    th.start()
    entries = _wait_pending_entries(mgr)
    assert entries
    chain = _active_chain(mgr)
    assert len(chain) >= 3, chain
    mgrs = [c[0] for c in chain]
    out = mgr.cancel_all_agents("active")
    assert "终止" in out, out
    th.join(timeout=40)
    assert not th.is_alive(), "cancel_all 树级联后调用链必须收敛"
    assert calls == [], "未批准工具不得执行"
    assert mgr.pending_approvals() == []
    for m in mgrs:
        assert m.list_active() == [], f"{m} 不得留活跃条目"
    mgr.close_all()
    print("✅ S3 cancel_all 树级联（depth3 全部收口——不绕过父）")


def test_depth3_exception_cleanup():
    """S3：depth3 执行异常被收进结果并完整回收（无活跃/无 pending）。"""
    llm = _TreeScriptLLM(fail_level3=True)
    errors = llm.errors
    mgr, calls = _depth3_manager(scratch_path("s3_exc_"), llm=llm)
    result = mgr.run_subagent("level1", "all")
    assert result.status == "ok", result.output[:300]
    assert errors, "L3 LLM 应抛异常（被 _drive 收进结果）"
    assert calls == []
    assert mgr.pending_approvals() == []
    assert mgr.list_active() == []
    mgr.close_all()  # 幂等
    print("✅ S3 depth3 异常：结果收口 + 无活跃/pending 残留")


def test_tree_scope_close_cleans_mcp_journal_background_processes():
    """S3 TreeScope：close_all 递归收口 MCP teardown/journal/owner 进程/
    background/pending（3 层真实装配对象，不只 fake）。"""
    import deeparche.core.process as process_mod
    from deeparche.orch.session import FileSessionStore

    wd = scratch_path("s3_scope_")
    teardowns: list[str] = []

    def _loader(sub_loop, sub_tools, cfg, *, work_dir):
        def _teardown():
            teardowns.append(str(getattr(sub_loop.context, "session_id", "")
                                 or cfg.name))
        return _teardown

    llm = _TreeScriptLLM()
    _loop, _reg, _ctx, mgr, _calls = make_parent(
        llm_factory=lambda: llm, max_total=0, max_depth=0,
        scope_builder=_package_scope_builder())
    _set_deps(mgr, work_dir=wd, session_id="root", parent_session_id="root",
              root_session_id="root", lineage=(),
              session_mgr=FileSessionStore(sessions_dir=Path(wd) / "sessions"),
              agent_instance_loader=_loader,
              toml_config={"mcp": {"servers": [{"name": "probe"}]}})
    cfg = SubAgentConfig(name="all", description="全工具", persistent=True)
    mgr._policy.configs["all"] = cfg

    c1 = mgr._phase_build_child(
        cfg, llm, False, None, None, subagent_id="sub-l1", persist=True)
    c2 = c1.manager._phase_build_child(
        cfg, llm, False, None, None, subagent_id="sub-l2", persist=True)
    c3 = c2.manager._phase_build_child(
        cfg, llm, False, None, None, subagent_id="sub-l3", persist=True)
    for owner, child, sid, depth in ((mgr, c1, "sub-l1", 1),
                                     (c1.manager, c2, "sub-l2", 2),
                                     (c2.manager, c3, "sub-l3", 3)):
        with owner._active_lock:
            owner._active[sid] = {
                "loop": child.loop, "context": child.context,
                "depth": depth, "type": "all",
                "sub_manager": child.manager,
                "event_journal": child.event_journal, "scope": child.scope}
    # depth3 pending（无 port——close 仍要唤醒/清空）
    fake_ev = type("_Ev", (), {"request_id": "req-scope"})()
    entry = mgr._approval_broker.register(
        manager=c2.manager, event=fake_ev, subagent_id="sub-l3",
        type_name="all", source="scope")
    # background 残留（L2 自己的 runner）
    gate = threading.Event()
    tid = c2.runner.submit(lambda: (gate.wait(5) and "bg"), {})
    assert c2.runner.get(tid) is not None

    owners: list = []
    orig_stop = process_mod.stop_all_processes
    process_mod.stop_all_processes = (
        lambda w, owner=None: owners.append(owner))
    try:
        assert mgr.close_all() == 1
        mgr.close_all()  # 幂等
    finally:
        gate.set()
        c2.runner.cancel_all()
        process_mod.stop_all_processes = orig_stop

    assert entry.done.is_set() and mgr.pending_approvals() == []
    for child in (c1, c2, c3):
        assert child.event_journal is not None
        assert child.event_journal._closed is True, "journal 必须关闭"
        assert child.runner.has_active() is False, "background 必须收口"
    assert len(teardowns) >= 3, f"每层 MCP teardown 必须调用: {teardowns}"
    assert "sub-l1" in owners and "sub-l2" in owners and "sub-l3" in owners, owners
    assert mgr.list_active() == [] and c1.manager.list_active() == [] \
        and c2.manager.list_active() == []
    print("✅ S3 TreeScope close：MCP/journal/background/owner 进程/pending 全收口")


if __name__ == "__main__":
    test_parse_agent_configs_removed()
    test_unknown_type()
    test_child_tools_filter()
    test_management_family_is_package_with_child_manager()
    test_run_subagent_ok()
    test_subagent_tool_roundtrip()
    test_confirm_handler_approve()
    test_confirm_handler_deny()
    test_confirm_default_never_times_out_and_cancel_unblocks()
    test_confirm_explicit_approval_timeout_denies()
    test_cache_safety()
    test_usage_structured_and_independent()
    test_subagent_system_template()
    test_parse_subagent_policy()
    test_quota_total()
    test_quota_concurrent()
    test_quota_zero_unlimited()
    test_max_turns_tool_param_unlimited_and_cap()
    test_quota_denied_soft_failure()
    test_subagent_background()
    test_subagent_approval_pending_approve()
    test_subagent_approval_deny()
    test_subagent_approval_cancel()
    test_execution_mode_priority()
    test_execution_mode_parse()
    test_execution_mode_tool_effect()
    test_subagent_lifecycle_tools()
    test_active_concurrent_access_safe()
    test_finish_subagents_cancel()
    test_subagent_manager_concurrent_cancel()
    test_cancel_background_cascades_loop()
    test_finish_subagents_wait()
    test_wait_background_timeout_three_states()
    test_background_persistent_sid_format()
    test_new_session_id_unified_generator()
    test_subagent_id_unified_random_and_allocator_removed()
    test_persistent_id_reserve_retry_and_exhaustion()
    test_background_resume_loads_history()
    test_subagent_model_override()
    test_creation_gate_enabled_false()
    test_creation_gate_max_depth()
    test_tool_schema_stable_across_depth_and_enabled()
    test_nested_parallel_via_package_provider()
    test_close_recursive_cleanup()
    test_background_subagent_not_self_cancelled()
    test_allow_model_change_switch()
    test_model_override_dual_segment()
    test_thinking_effort_reject()
    test_instance_hooks_chain()
    test_collect_pending_approvals_recursive()
    test_nested_persistent_session_no_collision()
    test_agent_management_tools()
    test_inject_messages_override_effective()
    test_inject_messages_default_bytes_unchanged()
    test_multiple_subagent_cancel()
    test_child_cost_identity_and_nested_recursion()
    test_tree_visibility_tree_flat_and_control()
    test_depth3_approval_single_pending_dual_view_terminal()
    test_depth3_approval_timeout_and_cancel_collect_subtree()
    test_depth3_forced_close_idempotent_and_no_orphans()
    test_depth3_cancel_all_tree_cascade()
    test_depth3_exception_cleanup()
    test_tree_scope_close_cleans_mcp_journal_background_processes()
    print("\n全部子代理测试通过 ✅")
