"""goal —— 会话级目标 pack（P3，产品层工具面）。

定位（与相邻能力的边界）
------------------------
- **状态机在 `product/orch/goal.py`**（单一实现：三条硬闸门 / 单活跃目标 /
  唤醒不绕预算 / 原子落盘）；本文件只做**工具面**（模型可见的工具 schema + 薄壳）；
- **预算是用户的上限**：工具面 `goal_set` 预算参数**只能传收紧值**、`goal_resume`
  **不接受**预算增量——放宽预算只能由用户经 `/goal set --rounds/--cost` 与
  `/goal resume --rounds +N/--cost +M` 给出。否则模型可以给自己放宽闸门
  （那会让"防成本爆炸"变成装饰）。
- **续跑（2026-10-11 用户裁定）**：本包**做"会话内回合间自动续跑"**——它是 goal 的本意能力
  （与"会话外自启"= 已撤销的 supervisor 是**两件事**，见
  `.tasks/DONE/认知修正-goal续跑与supervisor边界-20261011.md`）。实现方式 = 把本包注册为
  **续跑来源**（`goal_continuation.py`）到通用入口 `product/orch/continuation.py`；
  判断与渲染**全在本包内**，CLI/REPL 不认识 goal（不为某功能单开实现）。
  唤醒（`/goal resume`）仍由用户驱动。

契约（产品 pack 通道——与其余 pack 同款）::

    register(registry, *, work_dir) -> None     # work_dir = 装配期工作目录

**状态落点**（2026-10-13 校准）：`<sessions_dir>/<session_id>/.state/goal.json` ——
**会话级**，由 `product/orch/session_store.py` 的旁路产物名册按目录整体携带
（`/sessions resume` 恢复 · `/sessions fork` 复制 · `/sessions delete` 一并清除）。
旧工作区级落点 `<work_dir>/.deeparche/goal.json` **已废弃**（R4 裁定，不做旧版本兼容）。

缓存红线：description/schema 为稳定契约（无版本号/无动态数量）。
"""

from __future__ import annotations

from goal_cmd import cmd_goal          # 包内跨模块裸名导入（包目录临时入 sys.path——
                                        # 与 config_info/entry.py:22 同款约定）
import goal_continuation as _gcont     # 同上（**必须模块级**：裸名窗口只在加载期存在，
                                        # `register()` 运行时窗口已关 ⇒ 局部导入会失败）

from deeparche.core.tools import CommandDef
from deeparche.product.orch import goal as G
from deeparche.product.orch.goal_lifecycle import GoalLifecycle


def register(registry, *, work_dir: str,
             tools_config: dict | None = None) -> None:
    """注册 goal 工具（6 个：状态机 5 + harness 工具审计 1）。"""

    def _lifecycle() -> GoalLifecycle:
        """单一生命周期入口；context/cost 从注册表延迟读取。"""
        return GoalLifecycle.for_tool(registry, work_dir, tools_config)

    # ---- 状态机工具（薄壳：错误一律**可见**返回，不抛给模型看栈）----

    def goal_set(text: str, max_rounds: int = 0, max_cost: float = 0.0,
                 max_no_progress: int = 0) -> str:
        """建立目标。**预算可选**——但模型只能传**收紧**值（≤ 配置 `[tools.goal]` 上限）。

        省略/0 = 取配置默认（`[tools.goal].max_rounds/max_cost/max_no_progress`）；
        传超过配置上限的值 ⇒ **可见拒绝**（放宽预算请由用户 `/goal set …`）。
        """
        life = _lifecycle()
        try:
            g = life.set(
                text, by="agent", max_rounds=(max_rounds or None),
                max_cost=(max_cost or None),
                max_no_progress=(max_no_progress or None))
        except G.GoalError as exc:
            return f"已拒绝：{exc}"
        return ("已建立本会话目标（未传的预算取配置默认 `[tools.goal]`；模型**只能收紧**，"
                f"放宽请用户 `/goal set`）：\n"
                f"{G.describe(g, cfg=life.store.goal_cfg)}")

    def goal_status() -> str:
        try:
            store = _lifecycle().store
            g = store.load()
        except G.GoalError as exc:
            return f"目标状态不可读：{exc}"
        return G.describe(g, cfg=store.goal_cfg)

    def goal_pause(note: str = "") -> str:
        life = _lifecycle()
        try:
            g = life.pause(reason=G.PAUSE_MANUAL, note=note, by="agent")
        except G.GoalError as exc:
            return f"已拒绝：{exc}"
        return f"已暂停：\n{G.describe(g, cfg=life.store.goal_cfg)}"

    def goal_resume(note: str = "") -> str:
        """唤醒（**工具面不能加预算**——预算只能由用户经 `/goal resume --rounds/--cost` 给）。"""
        life = _lifecycle()
        try:
            g = life.resume(by="agent", note=note)
        except G.GoalError as exc:
            hint = ("　提示：因轮次/成本越界暂停的目标**只能由用户**加预算后继续："
                    "`/goal resume --rounds +N` / `--cost +M`（模型不得自行放宽上限）")
            return f"已拒绝：{exc}\n{hint}" if "加预算" in str(exc) else f"已拒绝：{exc}"
        return f"已唤醒（用户授权范围内的继续）：\n{G.describe(g, cfg=life.store.goal_cfg)}"

    def goal_done(note: str = "") -> str:
        """结项（关闭目标）。**锁定态 ⇒ 降级为暂停**（用户 2026-10-11 裁定）。

        为什么不是"可见拒绝"：锁定后模型不得关闭目标，但反复拒绝没有意义 ⇒ 降级为
        **暂停**（本就是允许动作、零消耗），把结项决定交回用户（`/goal unlock` 后可结项）。
        """
        life = _lifecycle()
        try:
            g = life.request_finish(by="agent", note=note)
        except G.GoalError as exc:
            return f"已拒绝：{exc}"
        if g.state == G.PAUSED and g.pause_reason == G.PAUSE_LOCKED_DONE:
            return ("目标已被用户锁定 ⇒ 模型不能结项——**已降级为暂停**"
                    "（决定权交回用户：`/goal unlock` 后可用 `/goal complete` 结项）：\n"
                    f"{G.describe(g, cfg=life.store.goal_cfg)}")
        return f"已结项：\n{G.describe(g, cfg=life.store.goal_cfg)}"

    def goal_update(text: str, note: str = "") -> str:
        """修改目标**正文**（实现过程微调）。

        边界（2026-10-11 用户裁定）：
        - **锁定态 ⇒ 可见拒绝**（模型不得修改锁定目标）；
        - **只能改正文**——预算仍属用户（本工具不提供预算参数）；
        - 已结项 / 空正文 / 与当前一致 ⇒ 可见拒绝。
        """
        life = _lifecycle()
        try:
            g = life.update_text(text, by="agent", note=note)
        except G.GoalError as exc:
            return f"已拒绝：{exc}"
        return f"已修改目标正文：\n{G.describe(g, cfg=life.store.goal_cfg)}"

    def tools_audit(top: int | None = None, offset: int = 0) -> str:
        """harness **工具审计**（用户/模型查看"有哪些工具、各自能做什么、风险多高"）。

        `[诚实边界]` 现状**未逐工具记录来源**（`ToolDef` 无 origin 字段）⇒ 本审计只报
        **声明元数据**（scope / 只读·写本地·网络·执行 / 风险等级）与命令面清单，
        不编造"这个工具是谁注册的"（要真来源需给 `ToolDef` 加字段，属另立小项）。

        2026-11-13（OUT-000233）：分页——默认页大小来自 `[tools.goal].audit_page_size`
        （ToolLimits 单源）；header 给总量/本页/剩余，footer 给继续调用。

        0.50.0 P3（OUT-000530）：**读取当前 scoped registry**（执行边界经
        `core.tools.get_executing_registry()` 晚绑定），不再把注册期闭包捕获的
        定义池冒充 live 能力面。分层输出：live scoped 工具/命令（分页/风险列语义
        不变）、definition 池（诊断）、MCP 动态/管理工具（按 server 分组）、
        local CLI 命令（呈现层单列，不混算）；计数全部由实际集合派生。
        """
        from deeparche.builtin.limits import ToolLimits, resolve_limit
        from deeparche.core.tools import get_executing_registry

        # 执行时晚绑定：当前 agent 状态重建出的 scoped registry。
        # 直接调用 fn()（单元/第三方）没有执行边界 ⇒ 回退本注册表（测试路径）。
        live = get_executing_registry()
        if live is None:
            live = registry
        names = sorted(live.names)
        total = len(names)
        cmds = sorted(c.name for c in live.list_commands())
        _goal_cfg = (tools_config or {}).get("goal") or {}
        page_size = int(resolve_limit(
            _goal_cfg.get("audit_page_size"),
            ToolLimits().tools_audit_page_size))
        page_top = int(resolve_limit(top, page_size))
        page_offset = max(0, int(offset or 0))
        page = (names[page_offset:page_offset + page_top] if page_top
                else names[page_offset:])
        lines = [f"工具审计：live scoped 共 {total} 个工具（模型可见面）+ "
                 f"{len(cmds)} 个命令（用户面 /xxx，免审批）",
                 "风险列 = ToolDef 声明值（实际放行由 permissions.toml 决策链"
                 "（含审批）决定——两者正交）",
                 "（逐工具**来源未记录**——下表是各工具自己声明的能力与风险）"]
        if page_top or page_offset:
            remaining = max(0, total - page_offset - len(page))
            lines.append(f"分页：offset={page_offset}｜本页 {len(page)} 个｜剩余 {remaining}")
        for name in page:
            td = live.get(name)
            if td is None:
                continue
            caps = [label for attr, label in (
                ("read_only", "只读"), ("writes_local", "写本地"),
                ("network_access", "网络"), ("executes_code", "执行代码"))
                if getattr(td, attr, False)]
            lines.append(f"  [{getattr(td, 'scope', 'global'):<7}] {name:<34} "
                         f"{'/'.join(caps) or '-':<20} risk={getattr(td, 'risk_level', '?')}")
        remaining = max(0, total - page_offset - len(page))
        if remaining:
            lines.append(f"  …（继续：tools_audit(offset={page_offset + len(page)},"
                         f" top={page_top or 0})）")
        if cmds:
            lines.append("命令面：" + " ".join(cmds))

        # ---- definition 池（诊断；不是 live 能力面）----
        definition = registry
        def_names = sorted(definition.names)
        def_cmds = sorted(c.name for c in definition.list_commands())
        lines.append(f"definition 池：{len(def_names)} 个工具 / {len(def_cmds)} 个命令"
                     "（诊断；不是 live 能力面）")
        lines.append("  工具：" + (" ".join(def_names) if def_names else "（无）"))
        if def_cmds:
            lines.append("  命令：" + " ".join(def_cmds))

        # ---- MCP：动态工具按 server 分组；管理工具单列 ----
        from deeparche.builtin.registry import BUILTIN_PACKAGE_BY_NAME
        mcp_spec = BUILTIN_PACKAGE_BY_NAME.get("mcp")
        mcp_management = set(getattr(mcp_spec, "tools", ()) or ())
        by_server: dict[str, list[str]] = {}
        management: list[str] = []
        for name in names:
            td = live.get(name)
            scope = str(getattr(td, "scope", "") or "")
            if name.startswith("mcp__") and scope.startswith("mcp__"):
                by_server.setdefault(scope[len("mcp__"):], []).append(name)
            elif name in mcp_management:
                management.append(name)
        if by_server:
            lines.append(f"MCP：{len(by_server)} 个 server 的动态工具：")
            for server in sorted(by_server):
                tools = by_server[server]
                lines.append(f"  {server}（{len(tools)}）：" + " ".join(tools))
        if management:
            lines.append(f"MCP 管理工具（{len(management)}）："
                         + " ".join(sorted(management)))

        # ---- local CLI 命令/别名（呈现层单列，不混算）----
        # 只读展示清单（`LOCAL_SPECS` 是 CLI 单源；服务面也可查看其存在性）；
        # 不注册、不执行、不参与 [tools.policy] 与能力面计数。
        try:
            from deeparche.product.cli.commands import LOCAL_SPECS
        except Exception:                                    # noqa: BLE001
            LOCAL_SPECS = {}
        if LOCAL_SPECS:
            lines.append(f"local CLI 命令（{len(LOCAL_SPECS)} 条；仅 CLI，单列不混算）：")
            for name in sorted(LOCAL_SPECS):
                lines.append(f"  {name:<10} {LOCAL_SPECS[name].help}")
        return "\n".join(lines)

    registry.add(
        name="goal_set",
        description="建立**本会话的目标**（状态机；同一时刻仅 1 个活跃目标）。"
                    "预算可选：**只能传收紧值**（≤ 配置 `[tools.goal]` 上限；超过即拒绝；"
                    "配置为 0 时该键**无上限**，可传任意值）——"
                    "放宽预算请由用户 `/goal set --rounds/--cost`。"
                    "状态属**本会话**（随会话保存：`/sessions resume` 恢复、`/sessions fork` 复制；"
                    "`/new` 开新会话 ⇒ 无目标）。",
        parameters={"type": "object",
                    "properties": {"text": {"type": "string",
                                            "description": "目标正文（模型自己写的目标）"},
                                   "max_rounds": {"type": "integer",
                                                  "description": "轮次上限（可选；只能 ≤ 配置上限，配置为 0 则无上限）"},
                                   "max_cost": {"type": "number",
                                                "description": "成本上限（可选；只能 ≤ 配置上限，配置为 0 则无上限）"},
                                   "max_no_progress": {"type": "integer",
                                                       "description": "连续无进展上限（可选；只能 ≤ 配置上限，配置为 0 则无上限）"}},
                    "required": ["text"]},
        fn=goal_set, writes_local=True, risk_level="low")
    registry.add(
        name="goal_status",
        description="查看**本会话目标**当前状态（状态/预算/已用轮次与成本/连续无进展/"
                    "最近唤醒记录；越界时给出续跑指引）。",
        parameters={"type": "object", "properties": {}},
        fn=goal_status, read_only=True, risk_level="low")
    registry.add(
        name="goal_pause",
        description="**暂停**本会话目标（此后不记回合；继续需唤醒）。",
        parameters={"type": "object",
                    "properties": {"note": {"type": "string", "description": "暂停原因（可选）"}}},
        fn=goal_pause, writes_local=True, risk_level="low")
    registry.add(
        name="goal_resume",
        description="**唤醒**本会话目标（仅对暂停态有效）。因轮次/成本越界自动暂停的目标"
                    "**需用户加预算**（`/goal resume --rounds +N/--cost +M`）——本工具"
                    "不接受预算，避免模型自行放宽上限。",
        parameters={"type": "object",
                    "properties": {"note": {"type": "string", "description": "唤醒说明（可选）"}}},
        fn=goal_resume, writes_local=True, risk_level="low")
    registry.add(
        name="goal_done",
        description="**结项**本会话目标（此后不再有「待唤醒」语义；可再建新目标）。"
                    "**目标被用户锁定时**：不结项，而是**降级为暂停**（把决定权交回用户）。",
        parameters={"type": "object",
                    "properties": {"note": {"type": "string", "description": "结项说明（可选）"}}},
        fn=goal_done, writes_local=True, risk_level="low")
    registry.add(
        name="goal_update",
        description="**修改**本会话目标正文（实现过程微调）。**锁定态 ⇒ 拒绝**"
                    "（用户 `/goal lock` 之后，模型不得修改/变更/关闭目标；"
                    "**暂停与继续推进不受限**）。只能改正文——**预算属用户**"
                    "（本工具不接受预算参数）。",
        parameters={"type": "object",
                    "properties": {"text": {"type": "string", "description": "新的目标正文"},
                                   "note": {"type": "string", "description": "修改说明（可选）"}},
                    "required": ["text"]},
        fn=goal_update, writes_local=True, risk_level="low")
    registry.add(
        name="tools_audit",
        description="**harness 工具审计**：列出当前 工具面/命令面 与各工具声明的能力"
                    "（只读/写本地/网络/执行、作用域、风险等级），供用户核对"
                    "「引入了什么、能做什么、风险多高」。只读；top/offset 分页。",
        parameters={"type": "object",
                    "properties": {
                        "top": {"type": "integer",
                                "description": "本页工具数（缺省 = [tools.goal].audit_page_size；0=不限）"},
                        "offset": {"type": "integer",
                                   "description": "起始序号（0-based；默认 0；满页时用页脚 offset 继续）"}},
                    "required": []},
        fn=tools_audit, read_only=True, risk_level="low")

    def _cmd_goal(ctx, arg: str) -> CommandResult:
        return cmd_goal(ctx, arg, tools_config=tools_config)

    # `/goal`：**能力命令**——与上面的工具**同源注册**（同一注册函数产出 ToolDef +
    # CommandDef；与 `/skills` `/mcp` 同族）。⇒ 总闸 `[tools] product_packs=false`
    # 关掉本包时，工具与命令**一起消失**（不会留下"命令在、能力不在"的悬空面）。
    from deeparche.core.command_grammar import A, CommandResult, F, G as Grammar
    registry.add_command(CommandDef(
        "/goal",
        "本会话目标：status|set \"<正文>\" [--rounds/--cost/--no-progress]|"
        "update \"<新正文>\"|resume [--rounds +N/--cost +M]|"
        "pause|complete|lock|unlock（lock 后模型不得修改/变更/关闭；暂停与推进不受限）",
        _cmd_goal,
        grammar=Grammar(subs={
            "status": Grammar(), "unlock": Grammar(),
            "set": Grammar(positionals=(A("none", name="text", free_text=True,
                                          required=True),),
                           flags=(F("--rounds", takes_value=True),
                                  F("--cost", takes_value=True),
                                  F("--no-progress", takes_value=True))),
            "update": Grammar(positionals=(A("none", name="text",
                                              free_text=True, required=True),)),
            "pause": Grammar(positionals=(A("none", name="note",
                                             free_text=True),)),
            "complete": Grammar(positionals=(A("none", name="note",
                                                free_text=True),)),
            "lock": Grammar(positionals=(A("none", name="note",
                                            free_text=True),)),
            "resume": Grammar(flags=(F("--rounds", takes_value=True),
                                     F("--cost", takes_value=True))),
        }, label_source="goal_args")))
    # 续跑来源注册（**能力自持**——2026-10-11 用户裁定）：goal 的"回合间续跑"判断与渲染
    # 全在本包内；CLI/REPL 只经通用入口 `continuation.request_continuation` 询问（不认识 goal）。
    # 与 `/goal` 命令同族 ⇒ 总闸关时一起消失。
    from deeparche.product.orch import continuation as _cont
    _cont.register_provider(
        _gcont.NAME, _gcont.GoalContinuationProvider(tools_config=tools_config))
