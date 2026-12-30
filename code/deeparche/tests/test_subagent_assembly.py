"""P3 子代理装配统一测试（T1–T12）。

测试先行（P3 指令）：T1/T4 于 2A 落地；T2/T3 于 2B；T6/T7/T8 于 2C；
T5 于 2D；T9–T12 于 Phase D（续接 from_window/from_unbounded + 生产
from_events 守卫）。全部已落地并常绿。

运行：python tests/test_subagent_assembly.py
"""

import contextlib
import hashlib
import inspect
import json
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

from deeparche.core.context import ContextManager  # noqa: E402
from deeparche.core.loop import AgentLoop  # noqa: E402
from deeparche.core.tools import ToolRegistry  # noqa: E402
from deeparche.core.types import StreamEvent as SE  # noqa: E402
from deeparche.orch.subagent import (  # noqa: E402
    SubAgentAssemblyPayload,
    SubAgentConfig,
    SubAgentDeps,
    SubAgentFactory,
    SubAgentManager,
    SubAgentPolicy,
)
from deeparche.product.orch.assembly import (  # noqa: E402
    ProductSessionAssembler,
)


# ---------------------------------------------------------------- 工具

class DummyLLM:
    class adapter:
        model = "m"
        thinking = None
        max_output_tokens = None
    read_timeout = 120.0
    max_retries = 3

    def stream(self, messages, tools=None, capabilities=None):
        yield SE(type="text", delta="完成")
        yield SE(type="done", content="完成")


class SpyAssembler:
    """记录 build(spec)，并委托真实产品装配器。"""

    def __init__(self):
        self.specs = []
        self.bundles = []
        self.scope_checks = []
        self.inner = ProductSessionAssembler()

    def build(self, spec):
        bundle = self.inner.build(spec)
        # 子运行收口会 close 子 scope（资源清空）；在交付时记录所有权绑定。
        self.scope_checks.append({
            "model_calls": (
                bundle.scope.require("model_calls") is bundle.model_calls),
            "call_grants": (
                bundle.scope.require("call_grants")
                is bundle.tools.grant_registry),
        })
        self.specs.append(spec)
        self.bundles.append(bundle)
        return bundle


def _package_scope_builder(work_dir: str):
    """builtin:subagent 包接线（late-bound provider——与产品同构）。"""
    from deeparche.product.orch.app import register_subagent_tool
    from deeparche.product.tools.capability_set import CapabilitySetBuilder

    def _builder(cfg, policy, source, *, subagent_manager=None):
        builder = CapabilitySetBuilder(
            source, work_dir=work_dir, tools_config={},
            subagent_tool_register=lambda reg, mgr: register_subagent_tool(
                reg, mgr, {}, {}, {}),
            subagent_manager=subagent_manager)
        return builder.build(
            cfg, policy, base=source, load_preset_tools=False).registry

    return _builder


def _parent(assembler, *, work_dir=None, session_mgr=None,
            tool_register=None, configs=None, policy_prompts=None,
            toml_config=None, child_tools_assembler=None,
            scope_builder=None):
    reg = ToolRegistry()
    reg.add(name="file_read", description="read",
            parameters={"type": "object",
                        "properties": {"path": {"type": "string"}},
                        "required": ["path"]},
            fn=lambda path: "x")
    reg.add(name="shell_execute", description="shell",
            parameters={"type": "object",
                        "properties": {"command": {"type": "string"}},
                        "required": ["command"]},
            fn=lambda command: "x")
    loop = AgentLoop(llm=DummyLLM(), context=ContextManager("parent"),
                     tools=reg)
    policy = SubAgentPolicy(
        configs=configs or {"x": SubAgentConfig(name="x", description="固定测试类型")},
        global_prompts=policy_prompts or {
            "subagent_system_template": "你是 {name}。任务：{description}"})
    from deeparche.orch.scope import SessionScope
    parent_scope = SessionScope(session_id="parent-sid-1234")
    deps = SubAgentDeps(
        parent_loop=loop, parent_registry=reg,
        parent_session_id="parent-sid-1234", scope=parent_scope,
        work_dir=str(work_dir or tempfile.mkdtemp(prefix="p3_asm_")),
        session_mgr=session_mgr, assembler=assembler,
        tool_register=tool_register, toml_config=toml_config or {},
        capability_scope_builder=(
            scope_builder or (_package_scope_builder(
                str(work_dir or tempfile.mkdtemp(prefix="p3_pkg_")))
                if assembler is not None else None)),
        child_tools_assembler=child_tools_assembler)
    return loop, reg, SubAgentManager(deps, policy)


def _schemas_sha(tools) -> str:
    raw = [json.dumps(s, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")) for s in tools.list_schemas()]
    raw.sort()
    return hashlib.sha256("\n".join(raw).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- T1

def test_t1_assembly_goes_through_injected_assembler():
    """T1：子代理创建必须经注入的 SessionAssembler（非同源手工装配）。"""
    spy = SpyAssembler()
    loop, reg, mgr = _parent(spy)
    result = mgr.run_subagent("任务", "x")
    assert result.status == "ok", result.output
    assert len(spy.specs) == 1, f"应恰好一次 assembler.build：{len(spy.specs)}"
    spec = spy.specs[0]
    assert spec.session_kind == "subagent"
    assert spec.session_id, "子代理 spec 必须有本实例 session_id"
    assert spec.parent_session_id == "parent-sid-1234"
    assert isinstance(spec.payload, SubAgentAssemblyPayload)
    assert spec.payload.llm is not None
    bundle = spy.bundles[0]
    assert bundle.context is not None and bundle.loop is not None
    assert bundle.context is not loop.context, "子上下文必须独立（父零触碰）"
    assert bundle.loop is not loop, "子循环必须独立（父零触碰）"
    # M1.1：子 scope parent 链 + 独立 model_calls（交付时绑定；收口后 scope
    # 已 close 清空资源，关闭行为与幂等由 S3 TreeScope 验收覆盖）
    assert bundle.scope is not None and bundle.scope.parent is mgr._deps.scope
    assert bundle.model_calls is not None
    assert spy.scope_checks == [{"model_calls": True, "call_grants": True}], (
        spy.scope_checks)
    assert bundle.scope.closed is True, "子运行收口必须 close 子 scope"
    assert bundle.scope.get("model_calls") is None
    assert bundle.scope.get("call_grants") is None

    # 机械装配不得回流 orch factory（源码守卫——防"双路维护"复活）
    src = inspect.getsource(SubAgentFactory._phase_build_child)
    for banned in ("ContextManager(", "build_loop(", "BackgroundRunner(",
                   "CostTracker(", "ToolRegistry("):
        assert banned not in src, f"factory 不应再手工装配：{banned}"
    print("✅ T1 同源装配（注入 assembler + factory 无手工装配）")


def test_t1_missing_assembler_fails_visible():
    """T1b：assembler 缺失 ⇒ fail-visible（禁止手工装配回退）。"""
    _, _, mgr = _parent(None)
    try:
        mgr.run_subagent("任务", "x")
    except ValueError as exc:
        assert "装配器缺失" in str(exc), str(exc)
    else:
        raise AssertionError("assembler 缺失必须显式失败（禁止回退手工装配）")
    print("✅ T1b assembler 缺失 fail-visible")


# ---------------------------------------------------------------- T4

#: 2A 迁移前（手工装配基线，2026-10-22 捕获）——必须逐字节不变。
GOLDEN_SYSTEM_SHA = (
    "59196686300ec91d064aa411a04af2475c2c12afcf8a39e5d7f0489c57178caa")
#: S2（2026-11-30）：子 scoped 能力面新增 builtin:subagent 管理族 +
#: builtin:model_info（管理族由包注册，不再 hard_exclude/tool_register 补回）；
#: 这是声明的能力面变化，system 字节仍零漂移。
#: S3（2026-11-30）：管理族 schema 声明增加 subagent_list.view（tree/flat）
#: 与 subagent_cancel.subagent_id（定向取消）；system 字节仍零漂移。
#: P5（2026-12-02）：subagent_steer 描述改为“仍在运行且尚未结束 / 下一次
#: 模型轮次 / 没有下一轮可见失败”，tools schema 声明变化（system 仍零漂移）。
#: 阶段4（状态描述移除旧 task_id 字样）：子工具 schema 哈希更新。
GOLDEN_TOOLS_SHA = (
    "54e5611710c0f9ab54e75ea9903f13d8369cf4e21cf77dc9694f2d4363195738")


def test_t4_child_prefix_zero_drift():
    """T4：2A 迁移不得改变子代理 system/tools 字节（缓存红线）。"""
    _, _, mgr = _parent(ProductSessionAssembler())
    child = mgr._phase_build_child(
        mgr._policy.configs["x"], DummyLLM(), False, None, None,
        max_turns=None, subagent_id="sub-test")
    system_sha = hashlib.sha256(child.system.encode("utf-8")).hexdigest()
    tools_sha = _schemas_sha(child.tools)
    assert system_sha == GOLDEN_SYSTEM_SHA, (
        f"子 system 字节漂移：{system_sha}\n{child.system!r}")
    assert tools_sha == GOLDEN_TOOLS_SHA, f"子工具 schema 漂移：{tools_sha}"
    print("✅ T4 子代理前缀零漂移（system + tools schema）")


def test_parallel_child_assembly_no_dach_tool_race():
    """S1：64 线程并行子实例装配——`_dach_tool_`/helpers 竞态守卫。

    两个工具包各自带同名顶层 helper `helpers`（不同 MARK），entry 内
    `from helpers import MARK`。并行装配时：旧 loader 无锁删除
    `sys.modules['_dach_tool_…']` / 抢占全局 sys.path 窗口 ⇒ KeyError 或
    跨包 helper 污染。修复后加载窗口串行 + 包级指纹缓存，所有子实例工具
    必须返回各自正确值。守卫不得靠重试或单线程化通过。
    """
    from dataclasses import replace
    from types import SimpleNamespace

    from deeparche.tests.support.subagent_fixture import (
        make_agent_instance_loader,
    )

    work = Path(tempfile.mkdtemp(prefix="p3_race_"))
    manifests: list[Path] = []
    for tag in ("a", "b"):
        d = work / "tools" / f"pack_{tag}"
        d.mkdir(parents=True)
        (d / "helpers.py").write_text(f'MARK = "{tag}"\n', encoding="utf-8")
        (d / "entry.py").write_text(
            "import time\n"
            "time.sleep(0.002)\n"
            "from helpers import MARK\n\n"
            "def register(registry, *, work_dir, tools_config=None):\n"
            f"    registry.add(name=\"tool_{tag}\", description=\"probe {tag}\",\n"
            "                 parameters={\"type\": \"object\", \"properties\": {}},\n"
            "                 fn=lambda: MARK)\n",
            encoding="utf-8")
        (d / "tool.toml").write_text(
            "[tool]\n"
            f"name = \"pack_{tag}\"\n"
            "prefix = false\n"
            f"tools = [\"tool_{tag}\"]\n"
            "commands = []\n"
            "config_requires = []\n"
            "entry = \"entry.py:register\"\n"
            "enabled = true\n"
            f"description = \"race probe {tag}\"\n",
            encoding="utf-8")
        manifests.append(d / "tool.toml")

    cfg = SubAgentConfig(
        name="racer", description="race probe", persistent=False,
        base_dir=str(work), tools=[str(m) for m in manifests])
    _, _, mgr = _parent(ProductSessionAssembler(), work_dir=str(work),
                        configs={"racer": cfg})
    cfg_ns = SimpleNamespace(
        work_dir=str(work), toml_config={}, tools_cfg={},
        mcp_manager_factory=None, mcp_server_builder=None,
        skill_tool_register=None, skill_manager=None)
    mgr._deps = replace(
        mgr._deps,
        agent_instance_loader=make_agent_instance_loader(cfg_ns, None))

    def _one(i: int):
        child = mgr._phase_build_child(
            cfg, DummyLLM(), False, None, None,
            subagent_id=f"sub-race-{i}")
        try:
            a = child.tools.get("tool_a")
            b = child.tools.get("tool_b")
            if a is None or b is None:
                raise AssertionError(f"工具缺失: {child.tools.names}")
            return (a.fn(), b.fn())
        finally:
            child.scope.close()

    threads, rounds = 64, 6
    failures: list[str] = []
    for _round in range(rounds):
        with ThreadPoolExecutor(max_workers=threads) as pool:
            futures = [pool.submit(_one, i) for i in range(threads)]
            for fut in futures:
                try:
                    got = fut.result()
                except BaseException as exc:  # noqa: BLE001
                    failures.append(f"{type(exc).__name__}: {exc}")
                    continue
                if got != ("a", "b"):
                    failures.append(f"helper 跨包污染: {got!r}")
    assert not failures, (
        f"并行子实例装配失败 {len(failures)}/{threads * rounds}：{failures[:5]}")
    print(f"✅ S1 并行子实例装配（{threads} 线程 × {rounds} 轮无竞态）")


# ---------------------------------------------------------------- 待落地

def _store(tmp):
    from deeparche.orch.session import FileSessionStore
    return FileSessionStore(sessions_dir=Path(tmp) / "sessions")


def test_t2_child_event_journal_isolated():
    """T2：子代理独立 `<sub_sid>/events.jsonl`（父事件流零污染）。"""
    from deeparche.orch.event_journal import events_path, load_events
    tmp = tempfile.mkdtemp(prefix="p3_t2_")
    sm = _store(tmp)
    loop, reg, mgr = _parent(ProductSessionAssembler(),
                             work_dir=tmp, session_mgr=sm)
    r1 = mgr.run_subagent("任务一", "x", persistent=True)
    r2 = mgr.run_subagent("任务二", "x", persistent=True)
    assert r1.status == "ok" and r2.status == "ok", (r1.output, r2.output)
    sids = [r1.session_id, r2.session_id]
    assert all(sids) and sids[0] != sids[1], sids
    for sid in sids:
        p = events_path(sm.sessions_dir, sid)
        assert p.is_file(), f"缺少子事件日志 {p}"
        evs, _half = load_events(sm.sessions_dir, sid)
        assert evs and evs[0].get("seq") == 1, f"{sid} 首事件 seq != 1"
        assert any(e.get("kind") == "epoch" for e in evs), f"{sid} 缺 epoch"
    # 父事件流零污染：父无 journal，子事件不落父路径
    assert not events_path(sm.sessions_dir, "parent-sid-1234").is_file()
    _parent_events = list(loop.context.events)
    # 阶段1：不再向父事件流发射 sys_subagent_result（父事件流零新增）
    assert not any(e.kind == "sys_subagent_result" for e in _parent_events), \
        [e.kind for e in _parent_events]
    assert not any(e.kind == "turn" for e in _parent_events), "子内容不得污染父"
    print("✅ T2 子代理独立 events.jsonl（首 seq=1 + 父零新增/零污染）")


def test_t3_resume_from_events_only():
    """T3：续接只从 events 重放（历史恢复 + 无重复 epoch + 不读 legacy）。"""
    from deeparche.orch.event_journal import load_events
    tmp = tempfile.mkdtemp(prefix="p3_t3_")
    sm = _store(tmp)
    seen: list[list[str]] = []

    class HistoryLLM(DummyLLM):
        def stream(self, messages, tools=None, capabilities=None):
            seen.append([str(m.get("content") or "") for m in messages
                         if m.get("role") == "user"])
            yield SE(type="text", delta="ok")
            yield SE(type="done", content="ok")

    loop, reg, mgr = _parent(ProductSessionAssembler(),
                             work_dir=tmp, session_mgr=sm)
    loop.llm = HistoryLLM()
    r1 = mgr.run_subagent("记住代号 Zeta", "x", persistent=True)
    assert r1.status == "ok" and r1.session_id, r1.output
    sid = r1.session_id

    # 证明续接不走 legacy manifest：一旦被调用即失败
    def _no_legacy(_sid):
        raise AssertionError("续接不得读 legacy manifest（P3 2B 后只读 events）")
    sm.load_legacy_manifest = _no_legacy  # retired-symbol-allow（负向断言）
    r2 = mgr.run_subagent("代号是什么", "x", subagent_id=sid, persistent=True)
    assert r2.status == "ok", r2.output
    assert any("记住代号 Zeta" in c for msgs in seen for c in msgs), seen
    evs, _half = load_events(sm.sessions_dir, sid)
    epochs = [e for e in evs if e.get("kind") == "epoch"]
    assert len(epochs) == 1, f"续接不应重复 epoch：{len(epochs)}"
    print("✅ T3 续接只读 events（历史恢复 + 无重复 epoch + 无 legacy 读取）")


def test_persistent_id_stable_across_subagent_resume():
    """RES-094：子代理续接与主会话共用 persistent 恢复——id 不漂移。"""
    tmp = tempfile.mkdtemp(prefix="p3_pid_")
    sm = _store(tmp)
    captured: list[list[dict]] = []
    loop, _reg, mgr = _parent(ProductSessionAssembler(),
                              work_dir=tmp, session_mgr=sm)
    r1 = mgr.run_subagent("任务一", "x", persistent=True)
    assert r1.status == "ok" and r1.session_id, r1.output
    sid = r1.session_id
    saved = sm.load_window(sid)
    assert saved is not None
    checkpoint = dict(saved.get("checkpoint") or {})
    checkpoint["persistent"] = [
        {"id": "abcdef123456", "level": "user", "text": "用户注记",
         "managed_by": "goal:g1"},
        {"level": "system", "text": "缺 id 注记"},
        {"id": "corrupt", "level": "user", "text": "坏 id 注记"},
    ]
    assert sm.update_checkpoint(sid, checkpoint)

    class CaptureLLM(DummyLLM):
        def stream(self, messages, tools=None, capabilities=None):
            info = mgr._active.get(sid)
            if info is not None:
                captured.append(info["context"].list_persistent())
            yield SE(type="text", delta="完成")
            yield SE(type="done", content="完成")

    loop.llm = CaptureLLM()
    r2 = mgr.run_subagent("任务二", "x", subagent_id=sid, persistent=True)
    assert r2.status == "ok", r2.output
    assert captured, "子代理续接未捕获到子上下文"
    assert [p["text"] for p in captured[0]] == [
        "用户注记", "缺 id 注记", "坏 id 注记"], captured[0]
    entries = {p["text"]: p for p in captured[0]}
    assert entries["用户注记"]["id"] == "abcdef123456", entries
    assert entries["用户注记"]["level"] == "user", entries
    assert entries["用户注记"]["managed_by"] == "goal:g1", entries
    for text in ("缺 id 注记", "坏 id 注记"):
        rid = entries[text]["id"]
        assert len(rid) == 12 and all(c in "0123456789abcdef"
                                      for c in rid), entries
    assert entries["坏 id 注记"]["id"] != "corrupt", entries
    print("✅ RES-094：子代理续接 persistent id 稳定（缺/坏 id 重生成）")


def test_t5_f3_child_tool_surface_preserves_parent_tools():
    """T5：F3 修复——父视图非产品工具保留 + 产品同名子实例覆盖。"""
    from deeparche.orch.subagent import build_child_tools
    calls = {}

    def child_assembler(registry, *, session_id="", context=None):
        calls["sid"] = session_id
        registry.add(name="todo", description="todo-child",
                     parameters={"type": "object", "properties": {}},
                     fn=lambda: f"child:{session_id}")

    loop, reg, mgr = _parent(ProductSessionAssembler(),
                             child_tools_assembler=child_assembler)
    reg.add(name="user_custom_tool", description="user",
            parameters={"type": "object", "properties": {}}, fn=lambda: "u")
    reg.add(name="todo", description="todo-parent",
            parameters={"type": "object", "properties": {}}, fn=lambda: "p")
    tools = build_child_tools(
        mgr._deps, mgr._policy.configs["x"], None,
        session_id="sub-t5", context=ContextManager("c"))
    names = tools.names
    assert "user_custom_tool" in names, "父视图用户工具不得丢失（F3）"
    assert "todo" in names, names
    assert calls.get("sid") == "sub-t5", calls
    assert tools.get("todo").fn() == "child:sub-t5", "产品工具须重注册为子实例绑定"
    print("✅ T5 F3 工具面（父视图工具保留 + 产品同名子实例覆盖）")


def test_t6_nested_identity_and_fail_closed_authorization():
    """T6：嵌套 parent/root/lineage + prompts 下传 + 兄弟 fail-closed。"""
    from deeparche.orch.event_journal import load_events
    from deeparche.builtin.subagent_tool import register_subagent_tool
    tmp = tempfile.mkdtemp(prefix="p3_t6_")
    sm = _store(tmp)

    class NestedLLM(DummyLLM):
        def __init__(self, left=1):
            self._left = left

        def stream(self, messages, tools=None, capabilities=None):
            if self._left > 0:
                self._left -= 1
                yield SE(type="tool_call", tool_call={
                    "id": "t1", "name": "subagent",
                    "arguments": {"task": "grand", "subagent_type": "x",
                                  "persistent": True}})
                yield SE(type="done", usage=None)
            else:
                yield SE(type="text", delta="done")
                yield SE(type="done", content="done")

    loop, reg, mgr = _parent(
        ProductSessionAssembler(), work_dir=tmp, session_mgr=sm,
        configs={"x": SubAgentConfig(
            name="x", description="子类型", persistent=True,
            prompts={"subagent_system_template":
                     "CHILD-ONLY {name} {description}"})},
        policy_prompts={"subagent_system_template":
                        "ROOT-ONLY {name} {description}"})
    loop.llm = NestedLLM(1)
    r1 = mgr.run_subagent("child", "x", persistent=True)
    assert r1.status == "ok" and r1.session_id, r1.output
    child_sid = r1.session_id
    grand_sid = ""
    for meta in sm.list_sessions():
        sid = getattr(meta, "session_id", "")
        if sid and sid != child_sid and str(sid).startswith("sub-"):
            grand_sid = sid
    assert grand_sid, "孙会话应落盘"
    g = sm.load_window(grand_sid)
    cp = (g or {}).get("checkpoint") or {}
    assert cp.get("parent") == child_sid, cp
    assert cp.get("root") == "parent-sid-1234", cp
    assert list(cp.get("lineage") or []) == ["parent-sid-1234", child_sid], cp
    evs, _h = load_events(sm.sessions_dir, grand_sid)
    epoch = next(e for e in evs if e.get("kind") == "epoch")
    assert "CHILD-ONLY" in str((epoch.get("payload") or {}).get("system")), \
        "孙 system 应使用子实例生效 prompts（D2）"

    # 无父/root/lineage 授权：管理权威 = 当前名单成员
    sibling = SubAgentManager(
        SubAgentDeps(session_mgr=sm, session_id="sibling-sid",
                     parent_session_id="parent-sid-1234"),
        SubAgentPolicy(configs={}))
    info = sibling.session_info(grand_sid)
    assert "不在当前名单" in info, info
    # 纳入自己名单后即可只读查看（不按父/root/lineage 拒绝）
    sibling.add_roster_entry(grand_sid)
    info2 = sibling.session_info(grand_sid)
    assert "会话:" in info2 and "不在当前名单" not in info2, info2
    # 根 manager 当前名单不含孙会话（名单按 manager/scope 隔离）→ 不可操作
    root_info = mgr.session_info(grand_sid)
    assert "不在当前名单" in root_info, root_info
    print("✅ T6 嵌套身份（审计 parent/root/lineage + prompts 下传 + 当前名单权威）")


def test_management_family_comes_from_package():
    """S2：管理族随 builtin:subagent 包出现（不再被 exclusion/补回控制）。

    - 默认（包准入）⇒ subagent 管理族 + model_info 都在；
    - child 自己的 manager 已构造（provider 绑定），无 allow_nested 参数。
    """
    loop, reg, mgr = _parent(ProductSessionAssembler())
    child = mgr._phase_build_child(
        mgr._policy.configs["x"], DummyLLM(), False, None, None,
        max_turns=None, subagent_id="sub-pkg")
    for name in ("subagent", "subagent_wait", "subagent_list",
                 "subagent_cancel_all", "subagent_steer"):
        assert name in child.tools.names, (name, child.tools.names)
    assert "model_info" in child.tools.names, child.tools.names
    assert child.manager is not None, "每个 child 都有独立 manager"
    print("✅ 管理族随 builtin:subagent 包（含 model_info；child manager 独立）")


def test_global_mcp_calls_child_instance_loader():
    """P1-2：全局 MCP 存在 ⇒ 子实例 loader 必须被调用（即使类型级为空）。"""
    from dataclasses import replace
    seen = {}

    def _loader(loop, registry, cfg, *, work_dir):
        seen["called"] = True
        return None

    _, _, mgr = _parent(
        ProductSessionAssembler(),
        toml_config={"mcp": {"servers": [{"name": "global-probe"}]}})
    mgr._deps = replace(mgr._deps, agent_instance_loader=_loader)
    child = mgr._phase_build_child(
        mgr._policy.configs["x"], DummyLLM(), False, None, None,
        max_turns=None, subagent_id="sub-global-mcp")
    assert seen.get("called"), "全局 MCP 存在时必须调用子实例 loader"
    assert child.tools is not None
    print("✅ 全局 MCP ⇒ 子实例 loader（类型级为空也触发）")


def test_t7_child_compaction_window():
    """T7：子代理模型覆盖后压缩窗口随实际模型（D4）。"""
    from deeparche.core.compaction import CompactionPolicy
    loop, _, mgr = _parent(
        ProductSessionAssembler(),
        toml_config={"models": {"small-model": {"context_window": 32000}}})
    loop.compaction = CompactionPolicy(max_tokens=200000)
    child = mgr._phase_build_child(
        mgr._policy.configs["x"], DummyLLM(), False, None, "small-model",
        max_turns=None, subagent_id="sub-t7")
    assert child.loop.compaction is not None
    assert child.loop.compaction.max_tokens == 32000, \
        child.loop.compaction.max_tokens
    print("✅ T7 压缩窗口随子模型（D4）")


def test_t8_child_loop_config_parity():
    """T8：子 loop 配置级参数与主装配同源（D7）。"""
    from types import SimpleNamespace
    asm = ProductSessionAssembler()
    asm.bind_main_runtime(SimpleNamespace(
        max_parallel_tools=7, turn_notice_every=33,
        max_turns_warn_ahead=5, recycle_max_per_turn=9))
    _, _, mgr = _parent(asm)
    child = mgr._phase_build_child(
        mgr._policy.configs["x"], DummyLLM(), False, None, None,
        max_turns=None, subagent_id="sub-t8")
    loop = child.loop
    assert loop.max_parallel_tools == 7, loop.max_parallel_tools
    assert loop._turn_notice_every == 33, loop._turn_notice_every
    assert loop._max_turns_warn_ahead == 5, loop._max_turns_warn_ahead
    assert loop.recycle_max_per_turn == 9, loop.recycle_max_per_turn
    assert loop.recycle_enabled is True
    print("✅ T8 子 loop 配置对等（D7）")


# ---------------------------------------------------------------- T9–T12

class RecordingLLM(DummyLLM):
    """记录每次请求 messages（子代理续接字节/工具配对证据）。"""

    def __init__(self):
        self.calls: list[list[dict]] = []

    def stream(self, messages, tools=None, capabilities=None):
        self.calls.append([dict(m) for m in messages])
        yield SE(type="text", delta="完成")
        yield SE(type="done", content="完成")


def _no_entry(name):
    def _boom(cls, *args, **kwargs):
        raise AssertionError(
            f"生产子代理续接不得调用 ContextManager.{name}")
    return classmethod(_boom)


class _PatchedEntries:
    """临时替换 ContextManager 恢复入口（证明具体分支被使用）。"""

    def __init__(self, *names):
        self._names = names
        self._orig: dict = {}

    def __enter__(self):
        for name in self._names:
            self._orig[name] = ContextManager.__dict__[name]
            setattr(ContextManager, name, _no_entry(name))
        return self

    def __exit__(self, *exc):
        for name, descriptor in self._orig.items():
            setattr(ContextManager, name, descriptor)
        return False


@contextlib.contextmanager
def _no_load_events():
    """全量读取守卫：`load_events` 一经调用立即失败。"""
    import deeparche.orch.event_journal as journal_mod

    original = journal_mod.load_events

    def _boom(*args, **kwargs):
        raise AssertionError("子代理续接调用了 load_events（全量读取）")

    journal_mod.load_events = _boom
    try:
        yield
    finally:
        journal_mod.load_events = original


def _write_child_session(sm, sid: str, *, pairs: int = 64,
                         compact_at: int = 60, compact: bool = True) -> dict:
    """写真实 events.jsonl 子会话（含所有权字段）；返回黄金快照。"""
    from deeparche.orch.event_journal import EventJournal
    from deeparche.core.types import Part, Turn, Usage
    from deeparche.tests.support.context_fixture import prompt_spec_dict

    ctx = ContextManager("SYS")
    journal = EventJournal(sm.sessions_dir, sid)
    ctx.attach_event_journal(journal)
    ctx.ensure_epoch("SYS", [])
    user_ids: list[str] = []
    for i in range(pairs):
        ctx.add_user(f"u{i}")
        user_ids.append(str(ctx.turns[-1].event_id))
        ctx.add_assistant(
            Turn(role="assistant", parts=[Part(type="text", text=f"a{i}")]),
            usage=Usage(input_tokens=100 + i, output_tokens=1))
    ctx.build_request(mark_sent=True)
    ctx.mark_delivered()
    if compact:
        # 工具配对留在尾页：压缩后仍必须在模型 bytes 中成对出现。
        ctx.add_user("tool-request")
        ctx.add_assistant(Turn(role="assistant", parts=[Part(
            type="tool_call", tool_call_id="call-gold",
            tool_name="file_read", tool_arguments={"path": "x"})]))
        ctx.add_tool_result("call-gold", "file_read", "contents")
        ctx.add_assistant(Turn(role="assistant",
                               parts=[Part(type="text", text="tool-done")]))
        ctx.apply_compaction({
            "summary": "SUM", "source": "model", "index": 3,
            "tail_start_id": user_ids[compact_at],
            "pinned_ids": [user_ids[0]], "prefix_ids": [],
        })
    golden = json.dumps(ctx.build_messages(mark_sent=False),
                        ensure_ascii=False, sort_keys=True,
                        separators=(",", ":"))
    ledger = ctx.export_usage()
    ctx.flush_event_journal()
    full_events = list(journal.iter_events())
    journal.close()
    sm.save_index(
        sid, system_prompt="SYS",
        system_spec=prompt_spec_dict("SYS"), cost_data={},
        checkpoint={
            "usage_ledger": ledger,
            "agent_type": "subagent",
            "parent": "parent-sid-1234",
        },
        message_count=0, count_is_estimate=False)
    return {"bytes": golden, "events": full_events, "context": ctx}


def _expected_with_task(golden_bytes: str, task: str) -> list[dict]:
    expected = json.loads(golden_bytes)
    expected.append({"role": "user", "content": task})
    return expected


def test_t9_windowed_restore_uses_from_window():
    """T9：windowed 续接走 from_window；模型 bytes/工具配对/有界窗口不变。"""
    tmp = tempfile.mkdtemp(prefix="p3_t9_")
    sm = _store(tmp)
    sid = "sub-t9-window"
    golden = _write_child_session(sm, sid)
    loaded = sm.load_window(sid)
    assert loaded is not None and loaded.get("context_window"), loaded
    assert len(loaded["events"]) < len(golden["events"]), \
        "窗口化加载必须少于全量事件"

    rec = RecordingLLM()
    spy = SpyAssembler()
    loop, _, mgr = _parent(spy, work_dir=tmp, session_mgr=sm)
    loop.llm = rec
    task = "续接任务"
    with _no_load_events(), _PatchedEntries("from_events", "from_unbounded"):
        r = mgr.run_subagent(task, "x", subagent_id=sid, persistent=True)
    assert r.status == "ok", r.output
    assert rec.calls, "子代理未发出模型请求"
    assert rec.calls[0] == _expected_with_task(golden["bytes"], task), \
        "windowed 续接模型 bytes 漂移"
    tool_idx = next(i for i, m in enumerate(rec.calls[0])
                    if m.get("tool_calls"))
    paired = rec.calls[0][tool_idx + 1]
    assert paired.get("role") == "tool", paired
    assert paired.get("tool_call_id") == "call-gold", paired
    ctx = spy.bundles[0].context
    assert ctx.context_window is not None, "windowed 续接必须保留窗口"
    assert len(ctx.events) < len(golden["events"]), \
        "窗口外历史不得回读进模型上下文"
    print("✅ T9 windowed 续接：from_window + bytes/工具配对一致")


def test_t10_unbounded_restore_uses_from_unbounded():
    """T10：无窗口续接走 from_unbounded；模型 bytes 与全量一致。"""
    tmp = tempfile.mkdtemp(prefix="p3_t10_")
    sm = _store(tmp)
    sid = "sub-t10-unbounded"
    golden = _write_child_session(sm, sid, pairs=4, compact=False)
    loaded = sm.load_window(sid)
    assert loaded is not None and loaded.get("unbounded") is True, loaded
    assert "context_window" not in loaded

    rec = RecordingLLM()
    spy = SpyAssembler()
    loop, _, mgr = _parent(spy, work_dir=tmp, session_mgr=sm)
    loop.llm = rec
    task = "全量续接"
    with _no_load_events(), _PatchedEntries("from_events", "from_window"):
        r = mgr.run_subagent(task, "x", subagent_id=sid, persistent=True)
    assert r.status == "ok", r.output
    assert rec.calls[0] == _expected_with_task(golden["bytes"], task), \
        "unbounded 续接模型 bytes 漂移"
    ctx = spy.bundles[0].context
    assert ctx.context_window is None, "无窗口会话必须保持 UNBOUNDED"
    print("✅ T10 unbounded 续接：from_unbounded + 全量 bytes 一致")


def test_t11_restore_missing_window_schema_fails_visible():
    """T11：有 compaction 无 window ⇒ 续接 fail-visible（不静默回退全量）。"""
    from deeparche.core.context import KIND_COMPACTION
    from deeparche.core.event_window import ContextWindowError
    from deeparche.core.types import Part, Turn
    from deeparche.orch.event_journal import EventJournal

    tmp = tempfile.mkdtemp(prefix="p3_t11_")
    sm = _store(tmp)
    sid = "sub-t11-bad"
    ctx = ContextManager("SYS")
    journal = EventJournal(sm.sessions_dir, sid)
    ctx.attach_event_journal(journal)
    ctx.ensure_epoch("SYS", [])
    ctx.add_user("u0")
    ctx.add_assistant(Turn(role="assistant",
                           parts=[Part(type="text", text="a0")]))
    ctx.append_control(KIND_COMPACTION, {
        "summary": "old", "source": "model", "index": 1,
        "tail_start_id": None, "pinned_ids": [], "prefix_ids": [],
    }, critical=True)
    ctx.flush_event_journal()
    journal.close()
    from deeparche.tests.support.context_fixture import prompt_spec_dict
    sm.save_index(
        sid, system_prompt="SYS",
        system_spec=prompt_spec_dict("SYS"), cost_data={},
        checkpoint={"agent_type": "subagent",
                    "parent": "parent-sid-1234"},
        message_count=0, count_is_estimate=False)

    _, _, mgr = _parent(ProductSessionAssembler(),
                        work_dir=tmp, session_mgr=sm)
    try:
        mgr.run_subagent("续接", "x", subagent_id=sid, persistent=True)
    except ContextWindowError as exc:
        assert ("sys_context_window" in str(exc)
                or "schema" in str(exc)), exc
    else:
        raise AssertionError("缺 window schema 必须 fail-visible")
    print("✅ T11 缺 window schema：续接 fail-visible")


def test_t12_production_from_events_guard_negative_control():
    """T12：生产 `ContextManager.from_events` 守卫非空转（负向控制）。"""
    from deeparche.scripts import check_transcript_paths as guard
    from deeparche.tests._test_bootstrap import scratch_path

    assert guard._scan_production_from_events(
        "probe.py", 'ContextManager.from_events("S", [])'), "调用未被识别"
    assert guard._scan_production_from_events(
        "probe.py",
        "from deeparche.core.context import from_events"), "导入未被识别"
    assert not guard._scan_production_from_events(
        "probe.py", "TimelineIndex.from_events(events)"), \
        "TimelineIndex.from_events 不属于禁令"
    assert not guard._scan_production_from_events(
        "probe.py", 'ContextManager.from_unbounded("S", [])')

    root = Path(scratch_path("dach_from_events_probe_"))
    probe = root / "probe.py"
    probe.write_text(
        'import deeparche.core.context as ctx\n'
        'ctx.ContextManager.from_events("S", [])\n',
        encoding="utf-8")
    assert guard.check_no_production_from_events([probe]) == 1, \
        "守卫未拦截生产 from_events（空转）"
    clean = root / "clean.py"
    clean.write_text(
        'ContextManager.from_window("S", [], {})\n', encoding="utf-8")
    assert guard.check_no_production_from_events([clean]) == 0
    assert guard.check_no_production_from_events() == 0, \
        "真实生产树仍存在 from_events"
    print("✅ T12 生产 from_events 守卫：负向控制 + 真实树 0 命中")


def test_r2_child_nested_live_sink_and_start_meta():
    """R2：嵌套 child 启动即注册 live feed sink；启动最小 meta/index 完整。"""
    from dataclasses import replace
    from deeparche.orch.event_journal import load_events

    class _Sink:
        def __init__(self) -> None:
            self.registered: list = []
            self.unregistered: list = []

        def register(self, feed, *, work_dir, owner="subagent"):
            self.registered.append((feed, work_dir, owner))
            return True

        def unregister(self, feed):
            self.unregistered.append(feed)
            return True

    class NestedLLM(DummyLLM):
        def __init__(self, left=1):
            self._left = left

        def stream(self, messages, tools=None, capabilities=None):
            if self._left > 0:
                self._left -= 1
                yield SE(type="tool_call", tool_call={
                    "id": "t1", "name": "subagent",
                    "arguments": {"task": "grand", "subagent_type": "x",
                                  "persistent": True}})
                yield SE(type="done", usage=None)
            else:
                yield SE(type="text", delta="done")
                yield SE(type="done", content="done")

    tmp = tempfile.mkdtemp(prefix="p3_r2_nested_")
    sm = _store(tmp)
    loop, reg, mgr = _parent(
        ProductSessionAssembler(), work_dir=tmp, session_mgr=sm,
        configs={"x": SubAgentConfig(
            name="x", description="子类型", persistent=True)})
    sink = _Sink()
    mgr._deps = replace(mgr._deps, live_feed_sink=sink)
    loop.llm = NestedLLM(1)
    r1 = mgr.run_subagent("child", "x", persistent=True)
    assert r1.status == "ok" and r1.session_id, r1.output
    assert len(sink.registered) == 2, sink.registered
    sids = {str(feed.session_id) for feed, _wd, _o in sink.registered}
    assert len(sids) == 2 and str(r1.session_id) in sids, sids
    assert all(owner == "subagent" and str(wd)
               for _feed, wd, owner in sink.registered)
    assert len(sink.unregistered) == 2, sink.unregistered
    assert all(feed.closed for feed, _wd, _o in sink.registered)
    for sid in sids:
        saved = sm.load_window(sid)
        assert saved is not None, f"缺启动/最终 meta: {sid}"
        cp = saved["checkpoint"]
        assert cp.get("status") == "ok", cp
        assert cp.get("agent_type") == "subagent", cp
        assert saved.get("system_spec") is not None
        evs, _h = load_events(sm.sessions_dir, sid)
        assert evs and evs[0].get("seq") == 1, evs[:2]
        assert evs[0].get("kind") == "sys_subagent_start", evs[0]
    grand_sid = next(sid for sid in sids if sid != str(r1.session_id))
    gcp = sm.load_window(grand_sid)["checkpoint"]
    assert gcp.get("parent") == r1.session_id, gcp
    assert gcp.get("root") == "parent-sid-1234", gcp
    assert list(gcp.get("lineage") or []) == [
        "parent-sid-1234", r1.session_id], gcp
    print("✅ R2 嵌套 child live sink 注册/注销 + 启动 meta/index"
          "（parent/root/lineage + sys_subagent_start seq=1）")


def test_t2_nested_child_turn_status_monotonic():
    """2.3：嵌套父子取消（cancel_subagent 级联）双方 child feed 均单调
    running→retiring→settled；settled 唯一、durable cancelled、不倒退。"""
    import threading
    import time
    from dataclasses import replace

    class _Sink:
        def __init__(self):
            self.registered = []
            self.unregistered = []
            self.events_by_sid = {}
            self._threads = []

        def register(self, feed, *, work_dir, owner="subagent"):
            self.registered.append((feed, work_dir, owner))
            sid = str(feed.session_id)
            bucket = []
            self.events_by_sid[sid] = bucket
            sub = feed.subscribe(after_live_seq=0)

            def _drain(sub_ref=sub, bucket_ref=bucket):
                while True:
                    ev = sub_ref.next_event()
                    if ev is None:
                        break
                    bucket_ref.append(ev)

            th = threading.Thread(target=_drain, daemon=True)
            self._threads.append(th)
            th.start()
            return True

        def unregister(self, feed):
            self.unregistered.append(feed)
            return True

        def wait_drained(self, timeout=5.0):
            for th in self._threads:
                th.join(timeout=timeout)
                assert not th.is_alive(), "live feed drain 线程未收敛"

    inner_started = threading.Event()
    release = threading.Event()

    class TreeHangLLM(DummyLLM):
        def stream(self, messages, tools=None, capabilities=None):
            task = ""
            has_tool = False
            for m in messages:
                if m.get("role") == "user":
                    task = str(m.get("content") or "")
                elif m.get("role") == "tool":
                    has_tool = True
            if "inner" in task:
                inner_started.set()
                release.wait(timeout=15.0)
                yield SE(type="text", delta="inner-done")
                yield SE(type="done", content="inner-done")
                return
            if has_tool:
                yield SE(type="text", delta="outer-done")
                yield SE(type="done", content="outer-done")
                return
            yield SE(type="tool_call", tool_call={
                "id": "n1", "name": "subagent",
                "arguments": {"task": "inner-task", "subagent_type": "x",
                              "persistent": True}})
            yield SE(type="done", usage=None)

    tmp = tempfile.mkdtemp(prefix="p3_t2_nested_")
    sm = _store(tmp)
    loop, reg, mgr = _parent(
        ProductSessionAssembler(), work_dir=tmp, session_mgr=sm,
        configs={"x": SubAgentConfig(
            name="x", description="嵌套", persistent=True)})
    sink = _Sink()
    mgr._deps = replace(mgr._deps, live_feed_sink=sink)
    loop.llm = TreeHangLLM()
    box = {}

    def _run():
        try:
            box["result"] = mgr.run_subagent("outer-task", "x",
                                             persistent=True)
        except Exception as exc:                      # noqa: BLE001
            box["exc"] = exc

    th = threading.Thread(target=_run, daemon=True)
    th.start()
    assert inner_started.wait(timeout=15.0), "嵌套子代理未启动"
    deadline = time.time() + 8.0
    while time.time() < deadline and len(sink.events_by_sid) < 2:
        time.sleep(0.02)
    with mgr._active_lock:
        sid_outer = next(iter(mgr._active))
        child_mgr = mgr._active[sid_outer].get("sub_manager")
    assert child_mgr is not None
    with child_mgr._active_lock:
        sid_inner = next(iter(child_mgr._active))
    assert sid_outer in sink.events_by_sid and sid_inner in sink.events_by_sid, \
        sink.events_by_sid
    assert mgr.cancel_subagent(sid_outer) is True
    deadline = time.time() + 5.0
    while time.time() < deadline and not all(
            any(e.ephemeral and e.kind == "turn_status"
                and e.payload.get("state") == "retiring"
                for e in list(sink.events_by_sid.get(s, [])))
            for s in (sid_outer, sid_inner)):
        time.sleep(0.02)
    release.set()
    th.join(timeout=20.0)
    assert not th.is_alive()
    assert "exc" not in box, box.get("exc")
    assert box["result"].status == "cancelled", box["result"]
    sink.wait_drained()
    for sid in (sid_outer, sid_inner):
        payloads = [dict(e.payload) for e in sink.events_by_sid[sid]
                    if e.ephemeral and e.kind == "turn_status"]
        states = [p.get("state") for p in payloads]
        assert states == ["running", "retiring", "settled"], \
            (sid, states, payloads)
        settled = [p for p in payloads if p.get("state") == "settled"]
        assert len(settled) == 1, payloads
        assert settled[0].get("status") == "cancelled"
        assert settled[0].get("cancelled") is True
        assert sm.load_window(sid)["checkpoint"].get("status") == "cancelled"
    assert len(sink.unregistered) == 2, sink.unregistered
    print("✅ 2.3 嵌套级联取消：父子 child feed 均 running→retiring→settled"
          "（settled 唯一、durable cancelled）")


def main() -> None:
    fns = [
        test_t1_assembly_goes_through_injected_assembler,
        test_t1_missing_assembler_fails_visible,
        test_t4_child_prefix_zero_drift,
        test_parallel_child_assembly_no_dach_tool_race,
        test_t2_child_event_journal_isolated,
        test_t3_resume_from_events_only,
        test_persistent_id_stable_across_subagent_resume,
        test_t5_f3_child_tool_surface_preserves_parent_tools,
        test_t6_nested_identity_and_fail_closed_authorization,
        test_management_family_comes_from_package,
        test_global_mcp_calls_child_instance_loader,
        test_t7_child_compaction_window,
        test_t8_child_loop_config_parity,
        test_t9_windowed_restore_uses_from_window,
        test_t10_unbounded_restore_uses_from_unbounded,
        test_t11_restore_missing_window_schema_fails_visible,
        test_t12_production_from_events_guard_negative_control,
        test_parent_cost_view_derived_no_double_count,
        test_parent_cost_dedupes_result_events,
        test_parent_cost_view_legacy_multi_and_partial,
        test_empty_own_cost_view_and_display,
        test_r2_child_nested_live_sink_and_start_meta,
        test_t2_nested_child_turn_status_monotonic,
    ]
    failed = 0
    for fn in fns:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"❌ {fn.__name__} 失败: {exc}")
    if failed:
        print(f"\nP3 装配测试: {len(fns) - failed}/{len(fns)} 通过，{failed} 失败")
        sys.exit(1)
    print("\nP3 装配测试通过 ✅（T1–T12 全部落地）")


def test_parent_cost_view_derived_no_double_count():
    """DEC-000130：父 /cost 仅自身；旧 sys_subagent_result 合并视图已移除。"""
    from types import SimpleNamespace
    from deeparche.core.context import ContextManager
    from deeparche.product.orch.actions.session import cmd_cost
    import deeparche.product.orch.cost_view as cost_view

    assert not hasattr(cost_view, "derive_parent_cost"), \
        "旧 sys_subagent_result 父派生视图应已移除"
    assert not hasattr(cost_view, "sys_subagent_result")
    ctx = ContextManager("SYS")
    ctx.ensure_epoch("SYS", [])
    # 旧事件仍存在于历史中：成本命令不得读取/合并
    ctx.append_control("sys_subagent_result", {
        "child_scope_id": "scope-a", "session_id": "child-a",
        "status": "ok", "usage": {"input_tokens": 4, "output_tokens": 1},
        "cost": {"structured": {"turn_costs": [
            {"total_by_unit": {"USD": "0.20"}}]}},
    }, critical=True)
    out: list[str] = []
    fake = SimpleNamespace(
        cost_tracker=SimpleNamespace(
            format_full=lambda **kw: "  OWN-COST-ONLY"),
        components=SimpleNamespace(compaction=None),
        subagent_mgr=None, session_mgr=None,
        current_session_id="parent", context=ctx,
        emit=lambda text, level="info": out.append(text))
    cmd_cost(fake, "")
    text = "\n".join(out)
    assert "OWN-COST-ONLY" in text, text
    assert "父成本派生" not in text and "自身+子" not in text, text
    assert "子代理（独立记账）" not in text
    print("✅ DEC-000130：父 /cost 仅自身（旧 sys 合并视图移除/不读取）")

def test_parent_cost_dedupes_result_events():
    """DEC-000130：/cost 子代理成本由名单+子会话 cost_data 独立分列（不并入父 total）。"""
    from types import SimpleNamespace
    from deeparche.product.orch.actions.session import cmd_cost

    child_cost = {
        "total": {"input_tokens": 4, "output_tokens": 1},
        "structured": {"turn_costs": [
            {"total_by_unit": {"USD": "0.20"}}]},
    }
    records = {"child-a": {"cost_data": child_cost}}
    backend = SimpleNamespace(roster_entries=lambda _sid: [
        {"subagent_id": "child-a", "label": "子A", "status": "completed"}])
    mgr = SimpleNamespace(_product_subagent_backend=backend)
    out: list[str] = []
    fake = SimpleNamespace(
        cost_tracker=SimpleNamespace(
            format_full=lambda **kw: "  OWN-COST-ONLY"),
        components=SimpleNamespace(compaction=None),
        subagent_mgr=mgr,
        session_mgr=SimpleNamespace(
            load_window=lambda sid: records.get(sid)),
        current_session_id="parent",
        emit=lambda text, level="info": out.append(text))
    cmd_cost(fake, "")
    text = "\n".join(out)
    assert "OWN-COST-ONLY" in text, text
    assert "子代理（独立记账）" in text and "child-a" in text, text
    assert "子A" in text and "0.200000" in text, text
    assert "4 in / 1 out" in text and "partial" not in text \
        and "unknown" not in text, text
    assert "父成本派生" not in text and "自身+子" not in text, text
    print("✅ DEC-000130：子代理独立成本分列（名单+子会话 cost_data；不并父 total）")

def test_parent_cost_view_legacy_multi_and_partial():
    """DEC-000130：child legacy/multi/缺失不伪造 0；/cost 独立行保留标记。"""
    from types import SimpleNamespace
    from deeparche.product.orch.cost_view import (
        derive_child_cost, roster_child_cost_rows,
    )
    from deeparche.product.orch.actions.session import cmd_cost

    def _child_cost(cost, usage=True):
        d = {"structured": cost} if cost is not None else {}
        if usage:
            d["total"] = {"input_tokens": 1, "output_tokens": 0}
        return d

    records = {
        "legacy": {"cost_data": _child_cost(None)},
        "multi": {"cost_data": _child_cost({
            "turn_costs": [{"total_by_unit": {
                "USD": "1.00", "EUR": "2.00"}}]})},
        "known": {"cost_data": _child_cost({
            "turn_costs": [{"total_by_unit": {"USD": "0.30"}}]})},
        "missing": None,   # 子会话缺失
    }
    records["legacy"]["cost_data"] = {
        "total": {"input_tokens": 1},
        "turn_costs": [{"cost": 0.20}],   # legacy 无 structured
    }
    roster = [{"subagent_id": k} for k in
              ("legacy", "multi", "known", "missing")]
    sm = SimpleNamespace(load_window=lambda sid: records.get(sid))
    rows = {r["subagent_id"]: r for r in roster_child_cost_rows(sm, roster)}
    assert rows["legacy"]["cost"] is None
    assert rows["legacy"]["partial"] and rows["legacy"]["unknown"]
    assert rows["multi"]["cost"] is None
    assert rows["multi"]["unit_costs"] == {"USD": 1.0, "EUR": 2.0}
    assert rows["multi"]["partial"] and rows["multi"]["unknown"]
    assert rows["known"]["cost"] == 0.30
    assert rows["missing"]["cost"] is None
    assert rows["missing"]["partial"] and rows["missing"]["unknown"]
    # 空/缺失单独验证
    assert derive_child_cost(None)["cost"] is None
    assert derive_child_cost({"structured": {"turn_costs": []}})["partial"]

    backend = SimpleNamespace(roster_entries=lambda _sid: roster)
    out: list[str] = []
    fake = SimpleNamespace(
        cost_tracker=SimpleNamespace(
            format_full=lambda **kw: "  cost"),
        components=SimpleNamespace(compaction=None),
        subagent_mgr=SimpleNamespace(_product_subagent_backend=backend),
        session_mgr=sm, current_session_id="parent",
        emit=lambda text, level="info": out.append(text))
    cmd_cost(fake, "")
    text = "\n".join(out)
    assert "父成本派生" not in text, text
    assert text.count("子代理（独立记账）") == 4, text
    assert "legacy" in text and "multi" in text and "known" in text, text
    assert "0.300000" in text and "units=" in text and "—" in text, text
    assert "[partial/unknown]" in text, text
    assert "1 in / 0 out" in text, text
    print("✅ DEC-000130：legacy/multi/缺失 child 独立行 partial/unknown（不伪造 0）")

def test_empty_own_cost_view_and_display():
    """DEC-000130：空 own 不打印子代理/合并行；child 缺失/legacy/空 partial/unknown。"""
    from types import SimpleNamespace
    from deeparche.product.orch.cost_view import derive_child_cost
    from deeparche.product.orch.actions.session import cmd_cost

    out: list[str] = []
    fake = SimpleNamespace(
        cost_tracker=SimpleNamespace(
            format_full=lambda **kw: "  OWN-EMPTY"),
        components=SimpleNamespace(compaction=None),
        subagent_mgr=None, session_mgr=None,
        current_session_id="parent",
        emit=lambda text, level="info": out.append(text))
    cmd_cost(fake, "")
    text = "\n".join(out)
    assert "OWN-EMPTY" in text
    assert "父成本派生" not in text and "子代理（独立记账）" not in text

    known_child = {"total": {"input_tokens": 1},
                   "structured": {"turn_costs": [
                       {"total_by_unit": {"USD": "0.20"}}]}}
    known = derive_child_cost(known_child)
    assert known["cost"] == 0.20 and not known["partial"] \
        and not known["unknown"], known
    legacy = derive_child_cost({
        "total": {"input_tokens": 1},
        "turn_costs": [{"cost": 0.20}]})
    assert legacy["cost"] is None and legacy["partial"] and legacy["unknown"]
    empty_child = derive_child_cost({"structured": {"turn_costs": []}})
    assert empty_child["cost"] is None and empty_child["partial"] \
        and empty_child["unknown"]

    # 已知 child 独立行：0.200000 且无 partial/unknown 标记
    backend = SimpleNamespace(roster_entries=lambda _sid: [
        {"subagent_id": "child"}])
    known_out: list[str] = []
    known_fake = SimpleNamespace(
        cost_tracker=SimpleNamespace(format_full=lambda **kw: "  OWN-EMPTY"),
        components=SimpleNamespace(compaction=None),
        subagent_mgr=SimpleNamespace(_product_subagent_backend=backend),
        session_mgr=SimpleNamespace(load_window=lambda sid: {
            "cost_data": known_child} if sid == "child" else None),
        current_session_id="parent",
        emit=lambda text, level="info": known_out.append(text))
    cmd_cost(known_fake, "")
    known_text = "\n".join(known_out)
    assert "子代理（独立记账）" in known_text and "0.200000" in known_text, \
        known_text
    assert "partial" not in known_text and "unknown" not in known_text, \
        known_text
    assert "父成本派生" not in known_text, known_text
    print("✅ DEC-000130：空 own 不误报；已知 child 独立行 0.200000；legacy/空 partial/unknown")

if __name__ == "__main__":
    main()
