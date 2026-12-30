#!/usr/bin/env python3
"""子代理 invocation 与审批测试（0.50.0 Phase 4 语义）。

覆盖：
- max_turns：工具参数生效（子循环轮次）、优先级、上限拒绝、非法拒绝
- label：持久会话名、结果信封 label 属性、后台状态展示、非法拒绝
- invocation：only_tools / exclude_tools（缺省≠[]；only=[] 空集；
  exclude 胜出；只收紧子代理自身 effective policy；不存储、不跨 resume）
- 能力底：子代理来自自身 effective config（定义池），父视图不参与
- 审批：由子代理自身 permissions.toml 规则（叠加父 effective mode）决定；
  无 granted / 无 force-ask / 无 checkpoint.tools_grant

运行：python tests/test_subagent_grant.py
"""

import os
import sys
import tempfile
from pathlib import Path

code_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, code_dir)
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402
from deeparche.tests.support.subagent_fixture import with_assembler

from deeparche.core.background import BackgroundRunner  # noqa: E402
from deeparche.core.context import ContextManager  # noqa: E402
from deeparche.core.loop import AgentLoop  # noqa: E402
from deeparche.core.tools import ToolRegistry  # noqa: E402
from deeparche.core.types import StreamEvent  # noqa: E402
from deeparche.orch.session import FileSessionStore  # noqa: E402
from deeparche.orch.subagent import (  # noqa: E402
    SubAgentConfig,
    SubAgentDeps,
    SubAgentManager,
    SubAgentPolicy,
)


class CaptureLLM:
    """记录每轮工具清单；可脚本化首轮工具调用。"""

    def __init__(self, reply="完成", call_tool=None, always_call=False):
        self.reply = reply
        self.call_tool = call_tool
        self.always_call = always_call
        self.calls = 0
        self.seen_tools: list[list[str]] = []

    def stream(self, messages, tools=None, capabilities=None):
        self.calls += 1
        self.seen_tools.append([
            (t.get("name") or (t.get("function") or {}).get("name"))
            for t in (tools or [])])
        if self.call_tool and (self.always_call or self.calls == 1):
            yield StreamEvent(type="tool_call", tool_call={
                "id": f"c{self.calls}", "type": "function",
                "name": self.call_tool,
                # 参数逐次不同——避免触发 loop 死循环检测（doom loop）
                "arguments": '{"n": %d}' % self.calls})
            yield StreamEvent(type="done")
        else:
            yield StreamEvent(type="text", delta=self.reply)
            yield StreamEvent(type="done", content=self.reply)


def _set_deps(manager, **changes):
    """R4-2：frozen deps 派生（测试配置变更——replace 只改差异字段）。"""
    from dataclasses import replace
    manager._deps = replace(manager._deps, **changes)


def _make_manager(work: Path, parent_id: str, configs: dict, llm,
                  base_checker=None, tools=("tool_a", "tool_b"),
                  definition_pool=None, **mgr_kw):
    sm = FileSessionStore(sessions_dir=work / "sessions")
    pool = definition_pool
    if pool is None:
        pool = ToolRegistry()

        def _mk(name):
            def _fn(**kw):
                return f"{name}-ok"
            _fn.__name__ = name
            return _fn

        for name in tools:
            pool.add(name=name, description=name,
                     parameters={"type": "object", "properties": {}},
                     fn=_mk(name))
    parent_view = pool
    loop = AgentLoop(llm=llm, context=ContextManager(system_message="父 system"),
                     tools=parent_view, safety_checker=base_checker)
    # R4-2：Deps/Policy 两对象构造（mgr_kw 余项为 Policy 字段）
    deps = with_assembler(
        parent_loop=loop, parent_registry=parent_view,
        definition_pool=pool, session_mgr=sm, parent_session_id=parent_id,
        background_runner=mgr_kw.pop("background_runner", None),
        work_dir=str(work))
    mgr = SubAgentManager(deps, SubAgentPolicy(configs=configs, **mgr_kw))
    return mgr, sm, pool


def test_max_turns_param_and_precedence():
    """max_turns 工具参数生效且优先于类型/全局配置。"""
    work = Path(tempfile.mkdtemp(prefix="sub_turns_"))
    llm1 = CaptureLLM(call_tool="tool_a", always_call=True)
    mgr, _, _ = _make_manager(work, "p1", {
        "x": SubAgentConfig(name="x", description="d", max_turns=7)},
        llm1, global_max_turns=10)
    result = mgr.run_subagent("任务", max_turns=2)
    # 持续工具调用 → 轮次耗尽（loop 以 Max turns 截断——状态非 denied 即可）
    assert result.status in ("ok", "error"), result.output
    assert "Max turns (2) reached" in result.output, result.output
    assert llm1.calls == 2, f"max_turns=2 应恰好 2 次 LLM 调用，实际 {llm1.calls}"
    # 不传 → 类型配置 7
    llm2 = CaptureLLM(call_tool="tool_a", always_call=True)
    mgr2, _, _ = _make_manager(work, "p1", {
        "x": SubAgentConfig(name="x", description="d", max_turns=7)},
        llm2, global_max_turns=10)
    mgr2.run_subagent("任务")
    assert llm2.calls == 7, f"类型配置 7 应生效，实际 {llm2.calls}"
    print("✅ max_turns 参数（优先于类型/全局——轮次精确）")


def test_max_turns_limit_and_invalid():
    """max_turns 上限与非法值拒绝（可感知提示）。"""
    work = Path(tempfile.mkdtemp(prefix="sub_turns2_"))
    mgr, _, _ = _make_manager(work, "p1", {
        "x": SubAgentConfig(name="x", description="d")},
        CaptureLLM(), max_turns_max=5)
    r1 = mgr.run_subagent("任务", max_turns=6)
    assert r1.status == "denied" and "超过上限 5" in r1.output, r1.output
    r2 = mgr.run_subagent("任务", max_turns=0)
    assert r2.status == "ok", r2.output          # 路线 A：0 = 不限制
    r3 = mgr.run_subagent("任务", max_turns=-1)
    assert r3.status == "denied" and "max_turns 非法" in r3.output, r3.output
    r4 = mgr.run_subagent("任务", max_turns="abc")
    assert r4.status == "denied", r4.output
    print("✅ max_turns 上限/非法（0=不限制 / 超限与负数拒绝）")


def test_label_session_and_envelope():
    """label：持久会话名 + 结果信封 label 属性；非法拒绝。"""
    work = Path(tempfile.mkdtemp(prefix="sub_label_"))
    mgr, sm, _ = _make_manager(work, "p1", {
        "x": SubAgentConfig(name="x", description="d", persistent=True)},
        CaptureLLM())
    result = mgr.run_subagent("任务", label="调研-登录模块")
    assert result.status == "ok", result.output
    assert result.label == "调研-登录模块"
    env = mgr.format_result(result)
    assert 'label="调研-登录模块"' in env, env
    saved = sm.load_window(result.subagent_id)
    assert saved is not None, "持久会话应落盘"
    # 阶段1：label 与 session meta.name 解耦（只写名单标签，不作会话名）
    assert saved["meta"].name != "调研-登录模块", saved["meta"]
    assert result.subagent_id in {
        e["subagent_id"] for e in mgr.subagent_list()["entries"]}
    entry = next(e for e in mgr.subagent_list()["entries"]
                 if e["subagent_id"] == result.subagent_id)
    assert entry["label"] == "调研-登录模块", entry
    # 非法：>128 / 控制字符拒绝；空/纯空白规整为无标签（不写标签）
    r1 = mgr.run_subagent("任务", label="x" * 129)
    assert r1.status == "denied" and "label 非法" in r1.output, r1.output
    r2 = mgr.run_subagent("任务", label="  ")
    assert r2.status == "ok" and r2.label is None, r2.output
    r3 = mgr.run_subagent("任务", label="bad\nlabel")
    assert r3.status == "denied", r3.output
    print("✅ label（名单标签解耦 + 信封属性 + 合法边界/非法拒绝）")


def test_label_background_status():
    """label：后台状态展示 [标签] 前缀 + 后台结果信封带 label。"""
    work = Path(tempfile.mkdtemp(prefix="sub_label_bg_"))
    runner = BackgroundRunner()
    mgr, _, _ = _make_manager(work, "p1", {
        "x": SubAgentConfig(name="x", description="d")},
        CaptureLLM(reply="后台完成"), background_runner=runner)
    task_id = mgr.run_subagent_background("任务", label="后台-标签A")
    out = mgr.wait_background(task_id, timeout_ms=10000)
    assert 'label="后台-标签A"' in out, out
    status = mgr.status_background(task_id)
    assert "[后台-标签A]" in status, status
    print("✅ label 后台（状态前缀 + 结果信封）")


def _child_seen(work: Path, name: str, *, only_tools=None,
                exclude_tools=None, policy=None, tools=("tool_a", "tool_b")):
    llm = CaptureLLM()
    mgr, _, _ = _make_manager(work, "p1", {
        "x": SubAgentConfig(name="x", description="d", tool_policy=policy)},
        llm, tools=tools)
    r = mgr.run_subagent("任务", only_tools=only_tools,
                         exclude_tools=exclude_tools)
    assert r.status == "ok", r.output
    return set(llm.seen_tools[0])


def test_invocation_default_only_empty_and_exclude():
    """invocation：缺省不窄化；only=[] 空集；exclude 胜出；只收紧。"""
    work = Path(tempfile.mkdtemp(prefix="sub_inv_"))
    seen = _child_seen(work, "缺省")
    assert seen == {"tool_a", "tool_b"}, seen
    seen = _child_seen(work, "only-empty", only_tools=[])
    assert seen == set(), f"only_tools=[] 必须是空集: {seen}"
    seen = _child_seen(work, "only-a", only_tools=["tool_a"])
    assert seen == {"tool_a"}, seen
    seen = _child_seen(work, "exclude-a", exclude_tools=["tool_a"])
    assert seen == {"tool_b"}, seen
    seen = _child_seen(work, "exclude-empty", exclude_tools=[])
    assert seen == {"tool_a", "tool_b"}, seen
    # exclude 胜出：only 与 exclude 同时命中 → 不出现
    seen = _child_seen(work, "exclude-wins",
                       only_tools=["tool_a"], exclude_tools=["tool_a"])
    assert seen == set(), f"exclude 必须胜出: {seen}"
    print("✅ invocation（缺省不窄化 / only=[] 空集 / exclude 胜出）")


def test_invocation_only_tightens_own_policy():
    """invocation 只能收紧子代理自身 effective policy（不能新增）。"""
    from deeparche.product.tools.policy import PolicySpec

    work = Path(tempfile.mkdtemp(prefix="sub_inv_own_"))
    seen = _child_seen(
        work, "own-only",
        only_tools=["tool_b"], policy=PolicySpec(only_tools=("tool_a",)))
    assert seen == set(), f"不能越过类型策略新增工具: {seen}"
    seen = _child_seen(
        work, "own-narrow",
        only_tools=["tool_a"], policy=PolicySpec(only_tools=("tool_a",)))
    assert seen == {"tool_a"}, seen
    # 类型 exclude 优先于 invocation only
    seen = _child_seen(
        work, "own-exclude",
        only_tools=["tool_a"], policy=PolicySpec(exclude_tools=("tool_a",)))
    assert seen == set(), f"类型 exclude 必须胜出: {seen}"
    print("✅ invocation 与自身 policy 合并（only 交集 / exclude 胜出）")


def test_invocation_validation():
    """invocation 参数非法值可感知拒绝；空数组合法。"""
    work = Path(tempfile.mkdtemp(prefix="sub_inv_bad_"))
    mgr, _, _ = _make_manager(work, "p1", {
        "x": SubAgentConfig(name="x", description="d")}, CaptureLLM())
    r1 = mgr.run_subagent("任务", only_tools="tool_a")
    assert r1.status == "denied" and "only_tools 非法" in r1.output, r1.output
    r2 = mgr.run_subagent("任务", exclude_tools="tool_a")
    assert r2.status == "denied" and "exclude_tools 非法" in r2.output, r2.output
    r3 = mgr.run_subagent("任务", only_tools=[""])
    assert r3.status == "denied" and "空工具名" in r3.output, r3.output
    r4 = mgr.run_subagent("任务", only_tools=[])
    assert r4.status == "ok", r4.output
    print("✅ invocation 非法值拒绝（空数组合法）")


def test_child_capability_from_definition_pool_not_parent_view():
    """子代理能力来自定义池 + 自身 policy；父当前视图不参与。"""
    work = Path(tempfile.mkdtemp(prefix="sub_inv_pool_"))
    pool = ToolRegistry()
    for name in ("tool_a", "tool_b"):
        pool.add(name=name, description=name,
                 parameters={"type": "object", "properties": {}},
                 fn=lambda **kw: "ok")
    # 父当前视图只剩 tool_a（模拟已收窄的父视图）
    parent_view = pool.clone(allow={"tool_a"})
    sm = FileSessionStore(sessions_dir=work / "sessions")
    loop = AgentLoop(llm=CaptureLLM(), context=ContextManager("父"),
                     tools=parent_view)
    deps = with_assembler(
        parent_loop=loop, parent_registry=parent_view,
        definition_pool=pool, session_mgr=sm, parent_session_id="p1",
        work_dir=str(work))
    mgr = SubAgentManager(deps, SubAgentPolicy(configs={
        "x": SubAgentConfig(name="x", description="d"),
        "y": SubAgentConfig(name="y", description="d",
                            tool_policy={"only_tools": ["tool_b"]}),
    }))
    names = set(mgr._build_child_tools(mgr.resolve("x")).names)
    assert names == {"tool_a", "tool_b"}, (
        f"子代理能力不得被父视图裁剪: {names}")
    names = set(mgr._build_child_tools(mgr.resolve("y")).names)
    assert names == {"tool_b"}, f"子代理自身 policy 应生效: {names}"
    print("✅ 子能力来自定义池 + 自身 policy（父视图不参与）")


def test_child_scope_builder_source_is_definition_pool():
    """scoped builder 收到定义池（父当前视图不收窄子能力）。"""
    work = Path(tempfile.mkdtemp(prefix="sub_inv_scoped_"))
    pool = ToolRegistry()
    for name in ("tool_a", "tool_b"):
        pool.add(name=name, description=name,
                 parameters={"type": "object", "properties": {}},
                 fn=lambda **kw: "ok")
    parent_view = pool.clone(allow={"tool_a"})
    seen: dict = {}

    def _scope_builder(cfg, policy, source, *, subagent_manager=None):
        seen["names"] = set(source.names)
        return source.clone(allow={"tool_b"})

    sm = FileSessionStore(sessions_dir=work / "sessions")
    loop = AgentLoop(llm=CaptureLLM(), context=ContextManager("父"),
                     tools=parent_view)
    deps = with_assembler(
        parent_loop=loop, parent_registry=parent_view,
        definition_pool=pool, capability_scope_builder=_scope_builder,
        session_mgr=sm, parent_session_id="p1", work_dir=str(work))
    mgr = SubAgentManager(deps, SubAgentPolicy(configs={
        "x": SubAgentConfig(name="x", description="d")}))
    names = set(mgr._build_child_tools(mgr.resolve("x")).names)
    assert seen["names"] == {"tool_a", "tool_b"}, (
        f"builder 能力底必须是定义池，不是父视图: {seen['names']}")
    assert names == {"tool_b"}, names
    print("✅ scoped builder 源 = 定义池（父视图不裁剪）")


def test_legacy_three_arg_scope_builder_fails_visible():
    """旧三参 scope_builder 必须 TypeError（0 兼容——不得静默退化）。

    S2 契约唯一：`scope_builder(cfg, policy, source, *, subagent_manager=...)`。
    旧三参 builder 不得再得到“不物化管理族”的第二行为。
    """
    work = Path(tempfile.mkdtemp(prefix="sub_inv_legacy_"))
    pool = ToolRegistry()
    pool.add(name="tool_a", description="tool_a",
             parameters={"type": "object", "properties": {}},
             fn=lambda **kw: "ok")
    loop = AgentLoop(llm=CaptureLLM(), context=ContextManager("父"),
                     tools=pool)

    def _legacy_builder(cfg, policy, source):
        return source.clone()

    deps = with_assembler(
        parent_loop=loop, parent_registry=pool, definition_pool=pool,
        capability_scope_builder=_legacy_builder,
        session_mgr=FileSessionStore(sessions_dir=work / "sessions"),
        parent_session_id="p1", work_dir=str(work))
    mgr = SubAgentManager(deps, SubAgentPolicy(configs={
        "x": SubAgentConfig(name="x", description="d")}))
    try:
        mgr._build_child_tools(mgr.resolve("x"))
    except TypeError as exc:
        assert "subagent_manager" in str(exc), exc
    else:
        raise AssertionError(
            "旧三参 scope_builder 必须 TypeError fail-visible，"
            "不得静默退化为“不物化管理族”")
    print("✅ 旧三参 scope_builder fail-visible（TypeError）")


def test_invocation_not_persisted_across_resume():
    """invocation 不落盘、不跨 resume；checkpoint 无 tools_grant。"""
    work = Path(tempfile.mkdtemp(prefix="sub_inv_persist_"))
    llm1 = CaptureLLM()
    mgr, sm, pool = _make_manager(work, "p1", {
        "x": SubAgentConfig(name="x", description="d", persistent=True)}, llm1)
    r1 = mgr.run_subagent("任务", only_tools=["tool_a"])
    assert r1.status == "ok", r1.output
    saved = sm.load_window(r1.subagent_id)
    assert "tools_grant" not in (saved.get("checkpoint") or {}), \
        saved.get("checkpoint")
    info = mgr.session_info(r1.subagent_id)
    assert "授权工具" not in info, info
    # 续接不重新传参 → 回到子代理自身 effective config（全量）
    llm2 = CaptureLLM()
    mgr2, _, _ = _make_manager(work, "p1", {
        "x": SubAgentConfig(name="x", description="d", persistent=True)}, llm2,
        definition_pool=pool)
    _set_deps(mgr2, session_mgr=sm)
    r2 = mgr2.run_subagent("继续", subagent_id=r1.subagent_id)
    assert r2.status == "ok", r2.output
    assert set(llm2.seen_tools[0]) == {"tool_a", "tool_b"}, (
        f"resume 不得继承上次 invocation 收窄: {llm2.seen_tools[0]}")
    print("✅ invocation 不落盘/不跨 resume（无 tools_grant）")


def _install_child_approval(mgr, mode, *, work_dir=None,
                            policy_getter=None):
    """测试内注入真实 product child checker + 父 effective mode。"""
    from dataclasses import replace
    from deeparche.product.orch.approval import make_child_checker

    child_wd = str(work_dir or mgr._deps.work_dir)
    mode_getter = policy_getter or (lambda: (mode, "test"))

    def _builder(wd, _getter):
        return make_child_checker(
            wd, mode, include_user=False,
            parent_policy_getter=mode_getter)

    mgr._deps = replace(
        mgr._deps,
        parent_approval_mode=mode,
        parent_approval_source="test",
        approval_work_dir=child_wd,
        approval_parent_work_dir=str(mgr._deps.work_dir),
        approval_policy_getter=mode_getter,
        approval_checker_builder=_builder,
    )


def test_child_checker_no_granted_and_builder_signature():
    """无 granted：builder 只收两参；无 builder 时沿用父 checker（不 force-ask）。"""
    work = Path(tempfile.mkdtemp(prefix="sub_chk_sig_"))
    seen: dict = {}

    def base(action, resources):
        return "allow", "默认放行"

    mgr, _, _ = _make_manager(work, "p1", {
        "x": SubAgentConfig(name="x", description="d")},
        CaptureLLM(), base_checker=base)
    assert mgr._build_child_checker() is base, "无 builder 应沿用父 checker"
    assert mgr._build_child_checker()("tool_a", []) == ("allow", "默认放行")

    def _builder(wd, getter):
        seen["wd"] = wd
        seen["getter"] = getter
        return lambda action, resources: ("ask", "child-rule")

    from dataclasses import replace
    mgr._deps = replace(
        mgr._deps, approval_work_dir=str(work),
        approval_policy_getter=lambda: ("manual", "test"),
        approval_checker_builder=_builder)
    chk = mgr._build_child_checker()
    assert chk("tool_a", []) == ("ask", "child-rule")
    assert seen["wd"] == str(work) and callable(seen["getter"]), seen
    print("✅ 子 checker：builder(wd,getter) / 无 granted / 无 force-ask")


def test_child_approval_policy_inheritance():
    """P7.7：父 effective mode 继承；审批由父/子规则共同决定。"""
    import warnings
    from deeparche.core.permission import Resource
    from deeparche.tests._config_fixture import write_config
    from deeparche.product.orch import approval_modes as modes

    work = Path(tempfile.mkdtemp(prefix="sub_grant_policy_"))
    child = work / "child"
    child.mkdir()
    mgr, _, _ = _make_manager(work, "p1", {
        "x": SubAgentConfig(name="x", description="d")}, CaptureLLM())
    try:
        _install_child_approval(mgr, "full", work_dir=child)
        chk = mgr._build_child_checker()
        assert chk("tool_a", [])[0] == "allow", chk("tool_a", [])

        _install_child_approval(mgr, "manual", work_dir=child)
        chk = mgr._build_child_checker()
        assert chk("tool_a", [])[0] == "ask", chk("tool_a", [])

        _install_child_approval(mgr, "reviewer", work_dir=child)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            chk = mgr._build_child_checker()
            assert chk("tool_a", [])[0] != "allow", chk("tool_a", [])

        _install_child_approval(mgr, None, work_dir=child)
        chk = mgr._build_child_checker()
        assert chk("tool_a", [])[0] == "ask", chk("tool_a", [])

        # 子 workdir 的 deny 规则必须生效（父 full 也不拆护栏）。
        write_config(child, "permissions.toml",
                     "[approval]\ntool_confirmation=false\n"
                     "[permissions]\nrules = [\n"
                     '  { action = "tool_a", resource = "tool:tool_a", '
                     'effect = "deny" },\n]\n')
        _install_child_approval(mgr, "full", work_dir=child)
        chk = mgr._build_child_checker()
        d, r = chk("tool_a", [Resource("tool", "tool_a")])
        assert d == "deny", (d, r)

        # 父 manual + 子 workdir 尝试 full 覆盖：不得放宽。
        write_config(child, "permissions.toml", "[approval]\ntool_confirmation=true\n")
        modes.set_mode(str(child), modes.MODE_FULL)
        _install_child_approval(mgr, "manual", work_dir=child)
        chk = mgr._build_child_checker()
        assert chk("tool_a", [])[0] == "ask", chk("tool_a", [])

        # /approval mode full 的父覆盖：会话策略源为 override，子继承 full。
        modes.set_mode(str(work), modes.MODE_FULL)
        parent_mode, parent_source = modes.session_policy(str(work))
        assert parent_mode == "full" and parent_source == "override", (
            parent_mode, parent_source)
        _install_child_approval(mgr, parent_mode, work_dir=child)
        chk = mgr._build_child_checker()
        assert chk("tool_a", [])[0] == "allow", chk("tool_a", [])
    finally:
        modes.clear_mode(str(work))
        modes.clear_mode(str(child))
    print("✅ P7.7：full/manual/reviewer/unknown/deny/子 workdir/父 full 覆盖")


def test_child_workdir_deny_real_manager():
    """真实 SubAgentManager 装配下，子 workdir deny 生效（无 invocation）。"""
    from deeparche.tests._config_fixture import write_config

    work = Path(tempfile.mkdtemp(prefix="sub_grant_child_deny_"))
    child = work / "child"
    child.mkdir()
    write_config(child, "permissions.toml",
                 "[approval]\ntool_confirmation=false\n"
                 "[permissions]\nrules = [\n"
                 '  { action = "tool_a", resource = "tool:tool_a", '
                 'effect = "deny" },\n]\n')
    executed: list[str] = []
    reg = ToolRegistry()
    reg.add(name="tool_a", description="a",
            parameters={"type": "object", "properties": {}},
            fn=lambda **kw: (executed.append("a"), "a-ok")[1])
    sm = FileSessionStore(sessions_dir=work / "sessions")
    loop = AgentLoop(llm=CaptureLLM(call_tool="tool_a"),
                     context=ContextManager(system_message="s"),
                     tools=reg, safety_checker=lambda a, r: ("allow", "base"))
    mgr = SubAgentManager(
        with_assembler(parent_loop=loop, parent_registry=reg,
                       definition_pool=reg,
                       session_mgr=sm, parent_session_id="p1"),
        SubAgentPolicy(configs={"x": SubAgentConfig(name="x", description="d")}))
    _install_child_approval(mgr, "full", work_dir=child)
    r = mgr.run_subagent("任务")
    assert r.status == "ok", r.output
    assert executed == [], f"子 workdir deny 不应执行: {executed}"
    print("✅ 真实 SubAgentManager/assembly 子 workdir deny")


def test_child_approval_ask_executes_when_approved():
    """审批来自子代理自身规则：manual 规则 ask → 批准执行 / 拒绝不执行。"""
    from deeparche.tests._config_fixture import write_config

    work = Path(tempfile.mkdtemp(prefix="sub_child_ask_"))
    child = work / "child"
    child.mkdir()
    write_config(child, "permissions.toml", "[approval]\ntool_confirmation=true\n")
    executed: list[str] = []
    reg = ToolRegistry()
    reg.add(name="tool_a", description="a",
            parameters={"type": "object", "properties": {}},
            fn=lambda **kw: (executed.append("a"), "a-ok")[1])
    sm = FileSessionStore(sessions_dir=work / "sessions")
    loop = AgentLoop(llm=CaptureLLM(call_tool="tool_a"),
                     context=ContextManager(system_message="s"),
                     tools=reg, safety_checker=lambda a, r: ("allow", "base"))
    mgr = SubAgentManager(
        with_assembler(parent_loop=loop, parent_registry=reg,
                       definition_pool=reg,
                       session_mgr=sm, parent_session_id="p1"),
        SubAgentPolicy(configs={"x": SubAgentConfig(name="x", description="d")}))
    _install_child_approval(mgr, "full", work_dir=child)
    r = mgr.run_subagent("任务", confirm_handler=lambda ev: "approve")
    assert r.status == "ok", r.output
    assert executed == ["a"], f"批准后应执行一次: {executed}"
    executed.clear()
    loop2 = AgentLoop(llm=CaptureLLM(call_tool="tool_a"),
                      context=ContextManager(system_message="s"),
                      tools=reg, safety_checker=lambda a, r: ("allow", "base"))
    mgr2 = SubAgentManager(
        with_assembler(parent_loop=loop2, parent_registry=reg,
                       definition_pool=reg,
                       session_mgr=sm, parent_session_id="p1"),
        SubAgentPolicy(configs={"x": SubAgentConfig(name="x", description="d")}))
    _install_child_approval(mgr2, "full", work_dir=child)
    r2 = mgr2.run_subagent("任务", confirm_handler=lambda ev: "deny")
    assert r2.status == "ok", r2.output
    assert executed == [], f"拒绝后不应执行: {executed}"
    print("✅ 子代理自身规则 ask（批准执行 / 拒绝不执行）")


def test_approval_pending_policy_is_live():
    """P7.7b：requested/terminal 审计字段在事件时读取当前策略。"""
    from deeparche.product.orch.approval_pending import ScopedApprovalPending

    work = Path(tempfile.mkdtemp(prefix="sub_grant_live_audit_"))
    ctx = ContextManager("SYS")
    ctx.ensure_epoch("SYS", [])
    state = {"mode": "full", "source": "override"}

    def _policy():
        return {"effective_mode": state["mode"],
                "approval_source": state["source"],
                "parent_session_id": "p-live", "scope_id": "child-live"}

    pending = ScopedApprovalPending(
        session_id="child-live", work_dir=str(work), context=ctx,
        policy_getter=_policy)
    try:
        ticket = pending.request(
            session_id="child-live", call_id="c1", tool_name="tool_a",
            args={}, requester="sub", reason="test", kind="tool")
        req_ev = [e for e in ctx.events if e.kind == "sys_approval"][-1]
        assert req_ev.payload["effective_mode"] == "full", req_ev.payload
        state["mode"] = "manual"
        state["source"] = "config"
        pending.resolve(ticket, "approve")
        term_ev = [e for e in ctx.events if e.kind == "sys_approval"][-1]
        assert term_ev.payload["effective_mode"] == "manual", term_ev.payload
        assert term_ev.payload["approval_source"] == "config", term_ev.payload
        assert term_ev.payload["parent_session_id"] == "p-live"
        assert term_ev.payload["scope_id"] == "child-live"
    finally:
        pending.close()
    print("✅ P7.7b：requested/terminal 审计字段实时读取")


def test_approval_audit_fields_and_model_bytes():
    """P7.7：sys_approval 审计字段可读；模型 bytes 不变。"""
    from deeparche.product.orch.approval_pending import ScopedApprovalPending

    work = Path(tempfile.mkdtemp(prefix="sub_grant_audit_"))
    ctx = ContextManager("SYS")
    ctx.ensure_epoch("SYS", [])
    ctx.add_user("u")
    before = ctx.build_messages(mark_sent=False)
    pending = ScopedApprovalPending(
        session_id="child-s1", work_dir=str(work), context=ctx,
        effective_mode="manual", approval_source="parent",
        parent_session_id="parent-s1", scope_id="child-s1")
    try:
        pending.request(session_id="child-s1", call_id="c1",
                        tool_name="tool_a", args={"x": 1},
                        requester="sub", reason="test", kind="tool")
        ev = [e for e in ctx.events if e.kind == "sys_approval"][-1]
        p = ev.payload
        assert p["effective_mode"] == "manual", p
        assert p["approval_source"] == "parent", p
        assert p["parent_session_id"] == "parent-s1", p
        assert p["scope_id"] == "child-s1", p
        assert ctx.build_messages(mark_sent=False) == before, \
            "审批审计字段改变了模型字节"
    finally:
        pending.close()
    print("✅ P7.7：sys_approval effective_mode/source/parent/scope；模型 bytes 不变")


if __name__ == "__main__":
    setup_stdout()
    for fn in (test_max_turns_param_and_precedence,
               test_max_turns_limit_and_invalid,
               test_label_session_and_envelope,
               test_label_background_status,
               test_invocation_default_only_empty_and_exclude,
               test_invocation_only_tightens_own_policy,
               test_invocation_validation,
               test_child_capability_from_definition_pool_not_parent_view,
               test_child_scope_builder_source_is_definition_pool,
               test_legacy_three_arg_scope_builder_fails_visible,
               test_invocation_not_persisted_across_resume,
               test_child_checker_no_granted_and_builder_signature,
               test_child_approval_policy_inheritance,
               test_child_workdir_deny_real_manager,
               test_child_approval_ask_executes_when_approved,
               test_approval_pending_policy_is_live,
               test_approval_audit_fields_and_model_bytes):
        fn()
    print("子代理 invocation/审批测试全部通过 ✅")
