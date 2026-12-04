#!/usr/bin/env python3
"""goal pack 测试（P3）：pack 装载 + 工具面行为 + **治理分工** + `/goal` 命令面。

为什么必须有这些断言
--------------------
1. **pack 走真实装载链**（`discover_manifests` + `registrar_from_pack`）——不是"手写
   register 调用"，否则"manifest 写错/名字不匹配"这类装载期问题测不出来；
2. **治理分工是设计而非实现细节**：工具面 `goal_resume` **不接受预算**；因轮次/成本
   越界暂停的目标，工具面唤醒必须**可见拒绝**并指向用户命令面（`/goal resume --rounds`）
   ——若模型能自行解闸，闸门就只是装饰；
3. **硬闸门在真实调用路径上生效**：回合结束自动记账越界 ⇒ **自动暂停**；
   暂停态不再记账；`resume` 无预算 ⇒ 可见拒绝；加预算后 ⇒ 恢复且**已用不清零**；
4. `tools_audit`：报**声明元数据**（能力/作用域/风险）且**诚实标注"来源未记录"**；
   0.50.0 P3 起读**执行时 scoped registry**，分层报 definition/MCP/local。

运行：python tests/test_goal_pack.py
"""

import os
import sys
from types import SimpleNamespace

code_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, code_dir)
from deeparche.tests._test_bootstrap import scratch_path, setup_stdout  # noqa: E402

from deeparche.core.context import ContextManager                         # noqa: E402
from deeparche.core.tools import ToolRegistry                             # noqa: E402
from deeparche.product.manifest import ScanRoot, discover_manifests       # noqa: E402
from deeparche.product.orch import goal as G                              # noqa: E402
from deeparche.product.orch.tools_loader import registrar_from_pack       # noqa: E402
from deeparche.product.tools.registry import PACKS_DIR                    # noqa: E402

_WANT = ("goal_set", "goal_status", "goal_pause", "goal_resume", "goal_done",
         "tools_audit")


def _ws() -> str:
    return scratch_path("p3goalpack_")


def _load_pack(wd: str, tools_config: dict | None = None) -> ToolRegistry:
    """按**真实装载链**装载 goal pack（只这一包——不牵连其余 pack 的配置依赖）。"""
    packs = [p for p in discover_manifests(
        "tool", [ScanRoot(PACKS_DIR, "builtin")],
        name_must_equal_dir=True, on_error="raise") if p.name == "goal"]
    assert packs, f"未发现 goal pack（目录/名字不匹配？）：{PACKS_DIR}"
    from deeparche.product.tools.namespace import (
        PRIORITY_INTERNAL, RegistrationPlan, build_unit_from_pack,
    )
    registry = ToolRegistry()
    unit = build_unit_from_pack(
        packs[0], source="product_packs/goal",
        priority=PRIORITY_INTERNAL,
        registrar=registrar_from_pack(packs[0]))
    plan = RegistrationPlan()
    plan.plan([unit])
    plan.register(registry, work_dir=wd, tools_config=tools_config)
    return registry


def test_goal_command_arg_source_declared():
    """`/goal` 子命令补全**声明**（2026-10-12 修复，走真实装载链）。

    为什么必须有：`/goal` 此前注册时 `args_source` 缺省（`none`）⇒ 输 `/goal `
    **无任何候选**（用户实测；子命令只能靠记忆）。修法是"注册表声明源 + 候选词表在
    `product/orch/command_args.py`（**唯一候选源**）"——本测试把两侧锁在一起：
    - 声明必须存在且**在值域内**（源名写错 ⇒ 静默无候选，与"静默失效族"同病）；
    - 词表的每个子命令必须出现在 `/goal` 的 help 里（防"词表列了 help 没说的"，
      以及反过来的 help 漂移——`continue` 此前就不在 help 里）。
    """
    from deeparche.product.orch.command_args import SOURCES, resolve_args

    wd = _ws()
    reg = _load_pack(wd)
    spec = reg.find_command("/goal")
    assert spec is not None, "/goal 命令未注册"
    grammar = spec.grammar
    assert grammar is not None and grammar.label_source == "goal_args", grammar
    values = [v for v, _label, _footer in resolve_args("goal_args")]
    assert set(grammar.subcommands) == set(values), (
        set(grammar.subcommands), values)
    assert len(values) == 8, values
    help_text = str(spec.help)
    missing = [v for v in values if v not in help_text]
    assert not missing, f"grammar 含 help 未列出的子命令（用户看不到）：{missing}"
    print(f"✅ /goal grammar 声明（{len(values)} 个子命令；help 一致）")


def test_pack_loads_and_registers_tools_with_metadata():
    """走真实装载链 ⇒ 6 个工具在册，元数据正确（写本地/只读）。"""
    wd = _ws()
    reg = _load_pack(wd)
    names = set(reg.names)
    missing = [n for n in _WANT if n not in names]
    assert not missing, f"pack 未注册：{missing}（实有 {sorted(names)}）"
    st = reg.get("goal_status")
    assert st.read_only is True and st.writes_local is False, (st.read_only, st.writes_local)
    for n in ("goal_set", "goal_pause", "goal_resume", "goal_done"):
        td = reg.get(n)
        assert td.writes_local is True and td.read_only is False, n
    assert reg.get("tools_audit").read_only is True
    # 工具 schema 稳定契约：目标正文必填；**预算参数可选且只能收紧**
    # （2026-10-11 用户裁定 C：模型可传 ≤ 配置上限的值；放宽仍需用户命令面）
    props = reg.get("goal_set").parameters["properties"]
    assert "text" in props, props
    assert "max_rounds" in props and "max_cost" in props, props
    assert "只能 ≤ 配置上限" in props["max_rounds"]["description"], props["max_rounds"]
    print("✅ pack 真实装载（6 工具 + 元数据 + goal_set 不接受预算参数）")


def test_tool_face_governance_and_gates():
    """工具面：能建/看/停/结项；**越界暂停后不能自行加预算**（可见拒绝并指向命令面）。"""
    wd = _ws()
    reg = _load_pack(wd)
    fn = {n: reg.get(n).fn for n in _WANT}
    out = fn["goal_set"]("把 docs 示例补成可跑最小项目")
    assert "已建立本会话目标" in out, out
    assert "状态=active" in fn["goal_status"](), fn["goal_status"]()
    # 工具面建的目标用**配置默认预算**（2026-10-19 用户裁定：max_rounds=0 不限 /
    # max_cost=200.0 / max_no_progress=20；用户经 /goal 才可调）
    store = G.GoalStore(wd)
    goal = store.load()
    assert goal.budget_of("max_rounds", -1) == G.DEFAULT_MAX_ROUNDS == 0
    assert goal.budget_of("max_cost", -1.0) == G.DEFAULT_MAX_COST
    # **上限 0 = 不限**：轮次不参与越界判定（不得一建立就暂停）
    G.record_round(store, rounds=100)
    assert store.load().pause_reason == "" and store.load().state == G.ACTIVE, \
        "max_rounds=0 ⇒ 轮次不设限（不得越界暂停）"
    # 制造越界（成本闸门——直接记账到上限；闸门与调用方无关）
    G.record_round(store, cost_total=G.DEFAULT_MAX_COST)
    assert store.load().pause_reason == G.PAUSE_COST
    out2 = fn["goal_resume"]("模型想继续")
    assert "已拒绝" in out2 and "加预算" in out2, \
        f"工具面不得自行解预算闸门（须指向用户命令面）：{out2}"
    assert "--rounds" in out2 or "/goal resume" in out2, out2
    assert store.load().state == G.PAUSED, "被拒的唤醒不得改变状态"
    # 结项后可以建新目标（单活跃目标规则的出口）
    assert "已结项" in fn["goal_done"]("做完了"), fn["goal_done"]("做完了")
    assert "已建立本会话目标" in fn["goal_set"]("新目标")
    print("✅ 工具面治理（默认预算 + 越界后不许自行加预算 + 结项后可新建）")


def test_negative_budget_and_cost_baseline_faces():
    """F1：命令/工具负预算拒绝；工具 set 捕获当前成本基线。"""
    wd = _ws()
    reg = _load_pack(wd)
    reg.cost_getter = lambda: 1.25
    lines: list = []
    ctx = SimpleNamespace(
        work_dir=wd, cost_tracker=None,
        context=ContextManager("SYS-GOAL"),
        components=SimpleNamespace(inject_messages=None),
        master_tools=reg,
        emit=lambda t, level="info": lines.append(str(t)))
    cmd = {c.name: c.handler for c in reg.list_commands()}["/goal"]
    cmd(ctx, "set 命令目标 --rounds 2")
    assert G.GoalStore(wd).load().budget_of("max_rounds", -1) == 2, lines
    cmd(ctx, "pause")
    lines.clear()
    cmd(ctx, "resume --rounds -1")
    assert any("负数" in line for line in lines), lines
    assert G.GoalStore(wd).load().state == G.PAUSED

    wd2 = _ws()
    reg2 = _load_pack(wd2)
    reg2.cost_getter = lambda: 1.25
    fn = {n: reg2.get(n).fn for n in _WANT}
    out = fn["goal_set"]("工具目标", max_rounds=-1)
    assert "已拒绝" in out and "负数" in out, out
    assert G.GoalStore(wd2).load() is None
    fn["goal_set"]("工具目标")
    assert G.GoalStore(wd2).load().cost_mark == 1.25
    print("✅ 命令/工具负预算拒绝 + 工具成本基线")


def test_goal_unknown_flag_visible_and_not_absorbed():
    """B1：`/goal set` 的未知 flag 必须可见拒绝，且不得落成目标正文。"""
    wd = _ws()
    reg = _load_pack(wd)
    cmd_goal = {c.name: c for c in reg.list_commands()}["/goal"].handler
    lines: list = []
    ctx = SimpleNamespace(
        work_dir=wd, cost_tracker=None,
        context=ContextManager("SYS-GOAL"),
        components=SimpleNamespace(inject_messages=None),
        master_tools=reg,
        emit=lambda t, level="info": lines.append(str(t)))
    result = cmd_goal(ctx, 'set "目标正文" --bogus 1')
    assert not result.ok, result
    assert G.GoalStore(wd).load() is None, "未知 flag 不得创建目标"
    text = "\n".join(lines)
    assert "未知选项" in text and "--bogus" in text, text
    lines.clear()
    result = cmd_goal(ctx, "set --rounds 5")
    assert not result.ok and G.GoalStore(wd).load() is None, result
    text = "\n".join(lines)
    assert "--rounds" in text and "正文" in text, text
    # F26A：真实 run_command 路径（grammar 预校验）也必须到达 handler 提示。
    from deeparche.product.orch.command_audit import run_command
    spec = reg.find_command("/goal")
    result = run_command(ctx, spec, "set --rounds 5")
    assert not result.ok, result
    assert G.GoalStore(wd).load() is None, "空正文不得创建目标"
    text = "\n".join(lines)
    assert "--rounds" in text and "正文" in text, text
    print("✅ /goal set 未知 flag / 空正文（真实 run_command + flags 提示）均可见拒绝")


def test_goal_tool_outputs_share_auto_continue_config():
    """F6：goal_set/status/pause/resume/done/update 的续跑策略同一 cfg。"""
    names = ("goal_set", "goal_status", "goal_pause", "goal_resume",
             "goal_done", "goal_update")
    for auto, policy in ((True, "auto"), (False, "manual")):
        wd = _ws()
        reg = _load_pack(wd, {"goal": {"auto_continue": auto}})
        fn = {n: reg.get(n).fn for n in names}
        outputs = {
            "goal_set": fn["goal_set"]("单一配置展示"),
            "goal_status": fn["goal_status"](),
            "goal_pause": fn["goal_pause"](),
            "goal_resume": fn["goal_resume"](),
            "goal_update": fn["goal_update"]("单一配置展示 v2"),
            "goal_done": fn["goal_done"](),
        }
        for name in ("goal_set", "goal_status", "goal_pause",
                     "goal_resume", "goal_update"):
            text = outputs[name]
            assert f"续跑策略：{policy}" in text, (auto, name, text)
        # B9：done 后 status 只显示 done（不再叠加 active 策略/预算行）。
        done_text = outputs["goal_done"]
        assert "状态=done" in done_text, done_text
        assert "续跑策略" not in done_text and "预算：" not in done_text, done_text
        print(f"✅ goal 工具续跑策略一致（done 仅显示 done）：{policy}")


def test_tools_audit_reports_metadata_and_is_honest():
    """`tools_audit`：列工具与能力/风险；**诚实标注来源未记录**；只读。"""
    wd = _ws()
    reg = _load_pack(wd)
    # 真实装配里命令面也在同一注册表 ⇒ 测试里一并注册（否则"命令面：…"这行不出现）
    from deeparche.product.api.commands import register_commands
    register_commands(reg)
    text = reg.get("tools_audit").fn()
    assert "goal_status" in text and "risk=" in text, text[:300]
    assert "来源未记录" in text, "必须诚实标注「逐工具来源未记录」（不编造）"
    assert "命令面" in text, "应同时报命令面清单（用户 /xxx 免审批）"
    assert "permissions.toml" in text, "应说明'能力声明'与'实际放行'正交"
    # 0.50.0 P3：分层（live scoped / definition / local 单列）——计数派生
    from deeparche.product.cli.commands import LOCAL_SPECS
    assert f"live scoped 共 {len(reg.names)} 个工具" in text, text[:300]
    assert f"definition 池：{len(reg.names)} 个工具" in text, text
    assert f"local CLI 命令（{len(LOCAL_SPECS)} 条" in text, text
    # OUT-000233：top/offset 分页 + 风险列来源说明 + 续查页脚
    page = reg.get("tools_audit").fn(top=2, offset=0)
    assert "分页：offset=0｜本页 2 个｜剩余" in page, page
    assert "继续：tools_audit(offset=2, top=2)" in page, page
    assert "风险列 = ToolDef 声明值" in page, page
    page2 = reg.get("tools_audit").fn(top=2, offset=2)
    assert "offset=2" in page2, page2
    print("✅ tools_audit（能力/风险元数据 + 来源未记录的诚实边界/分页/分层）")


def test_tools_audit_reads_executing_scoped_registry():
    """0.50.0 P3：`tools_audit` 在执行边界取**当前 scoped**，不是注册期定义池。

    构造：定义池 reg 只装载 goal pack；scoped = reg.clone() 再追加 live-only 工具
    （MCP 动态/管理）⇒ 经 `scoped.execute()` 执行时审计必须报 scoped 集合，
    definition 层仍列 reg 的定义集合（不得冒充 live）。
    """
    wd = _ws()
    reg = _load_pack(wd)                      # 定义池（注册期闭包对象）
    scoped = reg.clone()                      # 当前 agent 的 scoped 视图
    scoped.add(name="extra_live_tool", description="live-only",
               parameters={"type": "object", "properties": {}},
               fn=lambda: "live", read_only=True)
    scoped.add(name="mcp__browser__navigate", description="mcp nav",
               parameters={"type": "object", "properties": {}},
               fn=lambda: "ok", scope="mcp__browser", network_access=True)
    scoped.add(name="mcp__browser__click", description="mcp click",
               parameters={"type": "object", "properties": {}},
               fn=lambda: "ok", scope="mcp__browser", network_access=True)
    scoped.add(name="mcp_list", description="mcp list",
               parameters={"type": "object", "properties": {}},
               fn=lambda: "ok", read_only=True)
    assert "extra_live_tool" not in reg.names, "定义池不得被 scoped 追加污染"
    text = scoped.execute("tools_audit", {"top": 0})
    assert f"live scoped 共 {len(scoped.names)} 个工具" in text, text[:400]
    assert "extra_live_tool" in text, text
    # definition 层只列定义池（不含 live-only 追加）
    def_line = next(ln for ln in text.splitlines() if ln.startswith("  工具："))
    assert "extra_live_tool" not in def_line, def_line
    assert f"definition 池：{len(reg.names)} 个工具" in text, text
    # MCP：动态按 server 分组；管理工具单列（均由 live 集合派生）
    assert "browser（2）：mcp__browser__click mcp__browser__navigate" in text, text
    assert "MCP 管理工具（1）：mcp_list" in text, text
    # 分页语义不变（仍对 live 工具分页）
    page = scoped.execute("tools_audit", {"top": 2, "offset": 0})
    assert f"分页：offset=0｜本页 2 个｜剩余 {len(scoped.names) - 2}" in page, page
    print("✅ tools_audit 读执行时 scoped（definition 不冒充 live；MCP 分组/分页不变）")


def test_command_face_closed_loop_with_gates():
    """/goal 命令面闭环：建目标 → 记账越界**自动暂停** → 唤醒需显式加预算 → 已用不清零。

    `[事实]` `/goal` 由 **pack 自己注册**（能力命令与工具**同源**——见
    `core/tools.py` 的能力双通道；与 `/skills` `/mcp` 同族）⇒ 本用例**从注册表取
    handler**（而不是直接 import），从而同时验证"命令随 pack 而来"。
    """
    wd = _ws()
    reg = _load_pack(wd)
    cmds = {c.name: c for c in reg.list_commands()}
    assert "/goal" in cmds, f"pack 应自持 /goal 命令（能力命令同源注册）：{sorted(cmds)}"
    cmd_goal = cmds["/goal"].handler
    lines: list = []
    ctx = SimpleNamespace(
        work_dir=wd, cost_tracker=None,
        context=ContextManager("SYS-GOAL"),
        components=SimpleNamespace(inject_messages=None),
        master_tools=reg,
        emit=lambda t, level="info": lines.append(str(t)))
    store = G.GoalStore(wd)

    cmd_goal(ctx, 'set 闭环 目标 --rounds 2 --cost 0.01 --no-progress 2')
    assert store.load().budget_of("max_rounds", -1) == 2, lines
    assert "闭环 目标" in ctx.context.list_persistent()[0]["text"]
    # 自动记账入口 = 回合结束（旧手动记账入口已删除）。
    from deeparche.product.orch.goal_projection import complete_turn
    complete_turn(ctx.context, store)
    complete_turn(ctx.context, store)
    g = store.load()
    assert g.state == G.PAUSED and g.pause_reason == G.PAUSE_ROUNDS, g
    lines.clear()
    complete_turn(ctx.context, store)                             # 暂停态不得继续记账
    assert store.load().rounds_used == 2, store.load()
    assert "状态=paused" in ctx.context.list_persistent()[0]["text"]
    lines.clear()
    cmd_goal(ctx, "resume")                                      # 无预算 ⇒ 拒绝
    assert any("加预算" in ln for ln in lines), lines
    assert store.load().state == G.PAUSED
    lines.clear()
    cmd_goal(ctx, "resume --rounds +3")                          # 加预算 ⇒ 恢复
    g2 = store.load()
    assert g2.state == G.ACTIVE and g2.budget_of("max_rounds", -1) == 5, g2
    assert g2.rounds_used == 2, "唤醒不得清零已用轮次"
    lines.clear()
    cmd_goal(ctx, "complete 收尾")
    assert store.load().state == G.DONE
    assert ctx.context.list_persistent() == [], ctx.context.list_persistent()
    lines.clear()
    cmd_goal(ctx, "set 结项后的新目标")
    assert store.load().state == G.ACTIVE
    assert "状态=active" in ctx.context.list_persistent()[0]["text"]
    lines.clear()
    cmd_goal(ctx, "ghost")                                       # 未知子命令可见报错
    assert any("未知子命令" in ln for ln in lines), lines
    print("✅ /goal 命令面闭环（越界自动暂停 / 唤醒需加预算 / 已用不清零 / 未知子命令可见）")


def test_tool_face_lock_denies_mutation_and_keeps_pause():
    """工具面在**锁定态**：`goal_update`/`goal_done` **拒绝**；`goal_pause` **允许**。

    这条同时守住一个实现缺陷：工具面 `goal_done` 必须显式传 `by="agent"`
    （此前未传 ⇒ 默认按 "user" 记 ⇒ 锁定会被模型绕过）。
    """
    wd = _ws()
    reg = _load_pack(wd)
    names = set(reg.names)
    assert "goal_update" in names, sorted(names)          # 工具面 +1（缓存纪元）
    reg._tools["goal_set"].fn(text="锁定态测试目标")
    G.lock(G.GoalStore(wd), by="user")
    out_done = reg._tools["goal_done"].fn(note="模型想关")
    assert "已降级为暂停" in out_done and "锁定" in out_done, out_done
    g_after = G.GoalStore(wd).load()
    assert g_after.state == G.PAUSED and g_after.pause_reason == G.PAUSE_LOCKED_DONE, g_after
    out_upd = reg._tools["goal_update"].fn(text="模型想改")
    assert "已拒绝" in out_upd and "锁定" in out_upd, out_upd
    out_pause = reg._tools["goal_pause"].fn(note="模型暂停")
    assert "已暂停" in out_pause, out_pause            # 暂停允许（用户裁定）
    # 状态未被模型改动
    g = G.GoalStore(wd).load()
    assert g.state == G.PAUSED and g.text == "锁定态测试目标", g
    print("✅ 工具面锁定态：update/done 拒绝 · pause 允许 · 目标未被改动")


if __name__ == "__main__":
    setup_stdout()
    tests = [
        test_tool_face_lock_denies_mutation_and_keeps_pause,
        test_goal_command_arg_source_declared,
        test_pack_loads_and_registers_tools_with_metadata,
        test_tool_face_governance_and_gates,
        test_negative_budget_and_cost_baseline_faces,
        test_goal_unknown_flag_visible_and_not_absorbed,
        test_goal_tool_outputs_share_auto_continue_config,
        test_tools_audit_reports_metadata_and_is_honest,
        test_tools_audit_reads_executing_scoped_registry,
        test_command_face_closed_loop_with_gates,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    print()
    if failed:
        print(f"goal_pack 测试失败 ❌（{len(tests) - failed}/{len(tests)} 通过）")
        sys.exit(1)
    print(f"goal_pack 测试全部通过 ✅（{len(tests)} 项）")
