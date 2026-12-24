"""
subagent 工具注册——模型可见的子代理调用接口（builtin 薄封装）。

语义（不得曲解）：**子代理 = 另一个完整的主代理实例**——与主代理**同一套装配与
实现**，**能力与主代理相同**；它与主代理的**唯一区别是驱动通道**：由另一个主代理
**经本工具**启动并操控 ⇒ 在本主代理侧**呈现为一次普通工具调用**。
本工具只是那个通道，**不表示"子代理是简化实现/能力被裁剪"**。

分层豁免（P1 2026-10-22 审计）：本模块**留在 `builtin`**，不迁
`product/tools/packs/`——① import 面只有 core 与同层 `builtin.limits`，
零 orch/product 符号；② 只接收 duck-typed `manager` 句柄，执行/审批/
prompts/工作区语义全部在 orch/product，本层不自行装配；③ 产品配置
（providers/toml/cost/limits/文案）由
`product/orch/app.py::register_subagent_tool` 注入；④ 标准 pack 契约
`register(registry, *, work_dir)` 无法接收 manager 句柄，迁 pack 会绑定
`[tools] product_packs` 总闸并改变能力可用性。子代理属 orch 平台能力，
本模块是它的模型面薄适配器。

职责：工具 schema 定义 + 委托 SubAgentManager 执行（参数注入，duck-typing——
本层不 import orch 类型，保持 builtin 层只依赖 core 的分层约束）。

结果回传（对齐 kilocode <task> / MiMo <actor_result> 结构化包共识）：
    <subagent_result status="ok" depth="1">
    子代理输出...
    </subagent_result>
    父代理以普通工具结果读到此文本——无需新事件类型（设计 2.9）。
"""

from __future__ import annotations

from typing import Any, Callable, Mapping

from deeparche.core.command_grammar import CommandResult
from deeparche.core.tools import CommandDef, ToolRegistry

# 依赖环拒绝（T7 2026-10-06——core 提交期 fail-visible）——本层只把它转成
# 模型可见的结果信封（builtin 层依赖 core，不依赖 orch）
from deeparche.core.background import DependencyCycleError

# 结构化结果格式化（0.8.0 审计 B5——单源在 core：orch/builtin 共同引用，
# 本层不再持有副本；manager.format_result 与回退路径共用同一实现，
# session/label 注入零分叉）
from deeparche.core.errors import (
    PERMISSION_DENIED,
    TOOL_CANCELLED,
    TOOL_CRASH,
    TOOL_TIMEOUT,
    ToolError,
)
# D2（2026-10-16）：用户通道**注入文案**单源解析器（builtin 只依赖 core——
# 覆盖表由装配层解析后作参数传入，本层不读配置）。
from deeparche.core.inject_texts import inject_text
from deeparche.core.subagent_result import format_subagent_result
# 工具默认值单源（F12 2026-09-16——session_info/list 默认条数收归）
from deeparche.builtin.limits import ToolLimits


_STATUS_TO_CODE = {
    "denied": PERMISSION_DENIED,
    "cancelled": TOOL_CANCELLED,
    "timeout": TOOL_TIMEOUT,
}


def _ensure_failure_code(text: str, status: str) -> str:
    """D06（2026-10-09）：`status != "ok"` 的信封**同时置结构化工具错误码**。

    背景：子代理结果信封此前**只是文本**（`<subagent_result status="denied">…`），
    工具状态行仍显示 `└ ok` ⇒ 模型/脚本要读两层才能判成败，脚本按状态行判定会**误判**
    （D19 已实证「人与模型都会因此误判」——把失败回执当成成功）。框架本有集中单源的错误码
    （`core/errors.py`：「route on code, never by parsing message」），且该文件已声明
    「**C2 后第一方全迁哨兵**」——本族（后加）未跟上，此处补齐。

    映射**只用既有五码**（不扩枚举）：denied→PERMISSION_DENIED ·
    cancelled→TOOL_CANCELLED · timeout→TOOL_TIMEOUT · 其余非 ok→TOOL_CRASH。
    **文案零变化**（`ToolError.__str__` 即 message），只多一个旁路 code。
    """
    if status == "ok":
        return text
    raise ToolError(text, code=_STATUS_TO_CODE.get(status, TOOL_CRASH))


def register_subagent_tool(registry: ToolRegistry, manager: Any, *,
                           limits: ToolLimits | None = None,
                           snippet_fn: Callable[[str, Mapping[str, Any]], str] |
                           None = None,
                           inject_messages: dict | None = None) -> None:
    """注册 subagent 工具（模型可见接口——schema 在 core，实现委托 manager）。

    Args:
        registry: 目标工具注册表（父代理 registry（展示层注册）或嵌套
            manager 经 tool_register 注册进子代理工具集——统一回调；
            工具名 "subagent"）
        manager: SubAgentManager 兼容对象（duck-typing：需有 run_subagent(task, subagent_type)
            方法，返回含 status/output/depth 字段的对象）
        snippet_fn: 统一片段生成器（可选——**注入**，T8 2026-10-06 F9：
            `(section, values) -> str`，返回以**统一前缀**开头的合法 TOML 片段）。
            为什么注入而不在本层实现：builtin 只依赖 core（分层约束），而
            生成器单源在 orch/subagent_models.py；None ⇒ 描述保持旧文案
            （逐字节不变——本层不做第二份实现）
        inject_messages: D2（2026-10-16）`[prompts].inject_messages` 生效表
            （可选——**注入**，同 snippet_fn 理由：builtin 不读配置）。
            只覆盖本层生成的**模型可见文案**（键 `subagent_background_started`）；
            None/空 ⇒ 内置默认（输出与旧实现逐字节相同）。

    工具参数：
        task: 子任务描述（必填——自包含，子代理无父上下文可见性）
        subagent_type: 子代理类型名（可选——缺省 = 第一个配置）

    返回：
        <subagent_result> 结构化文本（父代理以普通工具结果消费）
    """
    # F12 2026-09-16：默认值单源（None = ToolLimits 出厂默认——[tools]
    # 配置经 build_tool_limits 映射；此前硬编码 50/30 散落在处理函数内）
    _lim = limits or ToolLimits()
    if registry.has("subagent"):
        return  # 幂等：重复注册跳过（MCP 重连等场景保护）

    def _run(**kw: Any) -> str:
        task = str(kw.get("task", "") or "").strip()
        subagent_type = kw.get("subagent_type")
        # 有状态子代理（2026-08-16 理论 v4）：
        # subagent_id = 续接既有持久子代理会话；persistent = 保留本次对话
        subagent_id = str(kw.get("subagent_id", "") or "").strip() or None
        persistent = (kw.get("persistent") if kw.get("persistent") is not None
                      else None)
        # hooks 开关（2026-08-19 P3'——**只有关闭和开启**）：False = 不开；
        # True/缺省 = 按配置链加载（子代理自身 hooks → 全局默认 → 无）
        hooks = kw.get("hooks", True) is not False
        # 模型选择（2026-08-19 P3'——受 [subagent] allow_model_change 全局
        # 开关约束——关闭时被拒绝（可感知提示——申请模式））
        provider = str(kw.get("provider", "") or "").strip() or None
        model = str(kw.get("model", "") or "").strip() or None
        thinking_effort = str(kw.get("thinking_effort", "") or "").strip() or None
        # 白名单补齐（2026-09-10）：max_turns / label / only_tools /
        # exclude_tools 透传——校验在编排层（非法值返回可感知拒绝结果；
        # invocation 只做本次视图收窄，不参与审批）
        max_turns = kw.get("max_turns")
        label = str(kw.get("label", "") or "").strip() or None
        only_tools = kw.get("only_tools")
        exclude_tools = kw.get("exclude_tools")
        # T7（2026-10-06）依赖编排（**单依赖**）：依赖任务 id（缺省/空白 =
        # 无依赖——缺省路径逐字节不变）。仅后台执行有意义（见下）。
        depends_on = str(kw.get("depends_on", "") or "").strip() or None
        if not task:
            raise ToolError(format_subagent_result("error", 0, "错误: task 参数为空"))
        # 创建闸（enabled/max_depth）：先于同步/后台路径——工具面存在、
        # schema 不变，但创建调用返回 denied（不建 child、不耗配额）。
        _creation_denial = getattr(manager, "creation_denial", None)
        if callable(_creation_denial):
            _reason = _creation_denial()
            if _reason:
                _depth = getattr(
                    getattr(manager, "_policy", None), "depth", 0)
                raise ToolError(_ensure_failure_code(
                    format_subagent_result("denied", _depth, _reason),
                    "denied"))
        try:
            # 执行模式约束（2026-08-03——三层优先级）：
            # 类型 execution_mode（sync/async 强制）> 模型 background 参数 > 默认同步
            # （对齐 kilo "Foreground is the default"；async 类型保证审批弹窗可用——
            # 不依赖模型记得传 background=true）
            cfg = manager.resolve(subagent_type) if hasattr(manager, "resolve") else None
            requested_bg = kw.get("background") is True
            background = cfg.effective_background(requested_bg) if cfg is not None else requested_bg
            # T7（2026-10-06）：depends_on 只对**后台**执行有意义——同步调用
            # 本身就阻塞父循环（"等依赖"退化为无意义），**可见拒绝**（不静默
            # 忽略该参数）
            if depends_on is not None and not background:
                raise ToolError(format_subagent_result(
                    "error", 0,
                    "错误: depends_on 仅对**后台执行**有效（本调用为同步）——"
                    "同步调用会阻塞父循环直至子代理结束，等待依赖无意义；"
                    "请加 background=true（或把该 subagent_type 的 "
                    "execution_mode 设为 async）后重试"))
            if background:
                # 后台执行（对齐 kilo task background）：立即返回占位 task_id；
                # 完成自动注入结果——主 agent 完成前等待活跃后台任务（不空悬子代理）
                task_id = manager.run_subagent_background(
                    task, subagent_type,
                    subagent_id=subagent_id, persistent=persistent,
                    hooks=hooks,
                    provider=provider, model=model,
                    thinking_effort=thinking_effort,
                    max_turns=max_turns, label=label,
                    only_tools=only_tools, exclude_tools=exclude_tools,
                    depends_on=depends_on)
                # D2（2026-10-16）：**协议标签不可配**——`<background_task id=…>`
                # 是父代理识别后台占位的协议面（工具描述/依赖编排都引用它），
                # 故标签由本层硬编码，只把**内部文案**做成可覆盖（键
                # `subagent_background_started`；模板可用占位符 `{task_id}`）。
                # 未配置 ⇒ 内部文字与旧实现逐字节相同。
                return (
                    f'<background_task id="{task_id}">'
                    + inject_text(
                        inject_messages, "subagent_background_started",
                        "子代理后台执行中——完成后将自动注入结果，"
                        "不要轮询或重复此任务",
                    ).format(task_id=task_id)
                    + "</background_task>"
                )
            result = manager.run_subagent(
                task, subagent_type,
                subagent_id=subagent_id, persistent=persistent,
                hooks=hooks,
                provider=provider, model=model,
                thinking_effort=thinking_effort,
                max_turns=max_turns, label=label,
                only_tools=only_tools, exclude_tools=exclude_tools)
            # 格式单源（2026-09-10）：成功路径委托 manager.format_result——
            # 与后台完成注入同一格式化实现（含 session 属性注入）；最小
            # 执行器无 format_result 时回退本地模板
            _format_result = getattr(manager, "format_result", None)
            if _format_result is not None:
                return _ensure_failure_code(_format_result(result),
                                            getattr(result, "status", "ok"))
            _txt = format_subagent_result(
                result.status, result.depth, result.output,
                session_id=getattr(result, "session_id", None),
                label=getattr(result, "label", None),
                # T1（2026-10-04）：结构化块透传（缺省 None ⇒ 字节不变）
                summary=getattr(result, "summary", None),
                artifacts=getattr(result, "artifacts", None),
                next_suggestions=getattr(result, "next_suggestions", None))
            return _ensure_failure_code(_txt, getattr(result, "status", "ok"))
        except ToolError:
            raise        # 哨兵原样传播（D06）
        except DependencyCycleError as exc:
            # T7（2026-10-06）：依赖环 ⇒ **提交期拒绝**（fail-visible——未建
            # 后台任务、未启动子代理）；core 的说明已含完整链路
            raise ToolError(format_subagent_result("error", 0, f"错误: {exc}"))
        except ToolError:
            raise        # 哨兵原样传播（D06——**不重复包装**：信封失败不得被伪装成"调度异常"）
        except Exception as exc:
            # 子代理调度器内部异常——以结构化错误返回（父代理可感知，不中断父循环）
            raise ToolError(format_subagent_result("error", 0, f"子代理调度异常: {exc}"))

    # 动态类型清单（2026-08-03——模型可见：调用 subagent 时 description 直接
    # 列出可选 subagent_type——无需阅读 toml；manager.list_types duck-typing）
    type_list = manager.list_types() if hasattr(manager, "list_types") else []
    base_description = (
        "将独立子任务委托给子代理执行（子代理有独立上下文与工具集，"
        "任务描述需自包含；子代理结果以 <subagent_result> 返回；"
        "background=true 时后台执行并自动注入完成结果；"
        "可选参数：max_turns 轮次 / label 标签 / only_tools、exclude_tools "
        "本次工具视图收窄（只收紧、不存储、不跨调用）/ "
        "depends_on 依赖编排（后台：依赖完成才启动；依赖失败/取消/超时 ⇒ "
        "不启动并以可见失败说明））"
    )
    if type_list:
        base_description += f"；可用 subagent_type: {'/'.join(type_list)}"
    # 模型选择开关状态（2026-08-19 描述联动——真实测试暴露）：描述按开关
    # 生成——开启时说明"可用"（此前静态文案"需配置开启"误导模型以为未开
    # ——放弃调用——装配期生成一次——缓存安全）
    _allow_change = bool(getattr(manager, "allow_model_change", False))
    # T8 2026-10-06（F9）：关闭时**直接给出可粘贴片段**（模型不只知道"要申请"，
    # 还知道"配置长什么样"）。注：值取自**注入的统一生成器**（单源）——
    # 未注入（本层直接调用/旧路径）⇒ 空串 ⇒ 描述与旧实现**逐字节相同**。
    _switch_hint = ("" if snippet_fn is None
                    else "\n" + snippet_fn("subagent",
                                           {"allow_model_change": True}))
    if _allow_change:
        model_desc = (
            "子代理模型名（可选——当前供应商内换模型；跨供应商用 provider "
            "参数+本参数组合；兼容 \"provider/model\" 双段格式；不传 = 继承"
            "父当前模型；可用目录先查 model_info）")
        provider_desc = (
            "子代理供应商 id（可选——跨供应商切换——模型名用 model 参数；"
            "缺省 = 当前供应商；可用供应商见 model_info 查询）")
    else:
        model_desc = (
            "子代理模型名（可选——模型更换未开启——传此参数会被拒绝并提示"
            "需要配置 [subagent] allow_model_change=true——请向用户申请开启"
            f"{_switch_hint}）")
        provider_desc = (
            "子代理供应商 id（可选——模型更换未开启——传此参数会被拒绝并提示"
            "需要配置 [subagent] allow_model_change=true——请向用户申请开启"
            f"{_switch_hint}）")

    registry.add(
        name="subagent",
        description=base_description,
        parameters={
            "type": "object",
            "properties": {
                "task": {
                    "type": "string",
                    "description": "子任务描述（自包含——子代理看不到父上下文）",
                },
                "subagent_type": {
                    "type": "string",
                    "description": "子代理类型名（toml [agents.*] 节名或 agents/ 预设；缺省 = 第一个配置）",
                },
                "background": {
                    "type": "boolean",
                    "description": "后台执行（默认 false；true = 立即返回 task_id，完成自动注入结果）",
                },
                "subagent_id": {
                    "type": "string",
                    "description": "续接既有持久子代理会话（persistent 创建时返回的 session 属性值）；"
                                   "不填 = 新建子代理（干完即弃或按 persistent 保留）",
                },
                "persistent": {
                    "type": "boolean",
                    "description": "是否保留本次子代理对话（默认 false——干完即弃；"
                                   "true = 落盘保存并返回 session 供后续 subagent_id 续接"
                                   "（子代理类型声明 persistent 时同样返回 session）；"
                                   "子代理类型未开启时会被拒绝）",
                },
                "hooks": {
                    "type": "boolean",
                    "description": "是否加载 hooks 提醒机制（默认 true——按配置链"
                                   "加载：子代理自身 hooks → 全局默认 → 无；"
                                   "false = 明确关闭本子代理的 hooks）",
                },
                "model": {
                    "type": "string",
                    "description": model_desc,
                },
                "provider": {
                    "type": "string",
                    "description": provider_desc,
                },
                "thinking_effort": {
                    "type": "string",
                    "description": "子代理思考档位（可选——档位因模型而异——"
                                   # D13（2026-10-09）：原写"model_info 查询可见"是**无条件**
                                   # 承诺，与 `model_info` 本身受 [subagent] allow_model_change
                                   # 门控（内置 model_info_tool——关闭时拒绝查询，该拒绝文案
                                   # 有受测契约）相矛盾。加"开启后"限定，使同一条描述自洽。
                                   "**开启 [subagent] allow_model_change 后**可经 model_info "
                                   "查询可见；无效档位被拒绝并提示"
                                   "可用档位（请重新选择）；不传 = 目标模型默认）。"
                                   "需配置 [subagent] allow_model_change=true 开启"
                                   "——关闭时被拒绝（请向用户申请开启）",
                },
                "max_turns": {
                    "type": "integer",
                    "description": "本次子代理最大轮次（可选——>=0，0=不限制；优先级："
                                   "本参数 > 类型预设 [agent].max_turns > 全局 "
                                   "[agent] max_turns > 缺省不限；[subagent] "
                                   "max_turns_max > 0 时超限被拒绝）",
                },
                "label": {
                    "type": "string",
                    "description": "任务标签（可选——1-64 字符；展示用：结果/后台状态/"
                                   "持久会话名——便于多子代理识别）",
                },
                "only_tools": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "本次子代理工具视图白名单（可选——只允许工具级；"
                                   "只能收紧子代理自身 [tools.policy]，不能新增）。"
                                   "不传 = 不收窄（继承子代理自身视图）；"
                                   "[] = 空集（本次无工具）；不存储、不跨调用/resume。"
                                   "未知名称从视图剔除并告警；管理工具族不可用。",
                },
                "exclude_tools": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "本次子代理工具视图排除名单（可选——只允许工具级；"
                                   "与子代理自身 [tools.policy] 合并，exclude 胜出）。"
                                   "不传/[] = 不追加排除；不存储、不跨调用/resume。",
                },
                "depends_on": {
                    "type": "string",
                    "description": "依赖的后台任务 id（可选——**单个** id，来自先前 "
                                   "subagent 返回的 <background_task id=…>，不做列表）。"
                                   "仅后台执行有效（background=true 或类型 async）；"
                                   "语义 = 依赖**成功完成**后本任务才启动；依赖失败/"
                                   "被取消/等待超时 ⇒ 本任务**不启动**并以可见失败说明"
                                   "（不会静默照常启动）；等待上限 = 配置 "
                                   "[subagent] wait_timeout_ms；成环（自依赖/A→B→A）⇒ "
                                   "提交即被拒绝。不传 = 无依赖（现有行为）",
                },
            },
            "required": ["task"],
        },
        fn=_run,
        # 元数据：委托执行（风险由子代理内部工具的安全策略控制——
        # 本工具本身不读不写，标记 medium 供展示/审计参考）
        risk_level="medium",
        path_args=(),
    )

    # ---- 异步子代理生命周期工具（2026-08-04——对齐 MiMo actor wait/status/cancel）----
    # 主 agent 完成自己任务后：subagent_wait 显式取结果（像同步调用）；
    # subagent_status 查询；subagent_cancel 取消（软取消）

    def _wait(**kw: Any) -> str:
        task_id = str(kw.get("task_id", "") or "").strip()
        if not task_id:
            return "错误: task_id 参数为空（subagent 后台返回的 <background_task id>）"
        # 2026-08-18（超时三态定稿——用户确认）：不传/空 → None（管理器
        # 用配置默认 [subagent] wait_timeout_ms=1 小时）；0 → 无限等待
        # （穿透 wait_background——wait_one 内部 timeout=0 已是无限——
        # 零映射）；-1 → 管理器映射 0（无限——兼容）；正数 → 毫秒。
        # 此前 `or 1800000` 把 0 吞成 30 分钟（0=无限不可达）——修复
        raw_timeout = kw.get("timeout_ms")
        timeout_ms = None  # None = 配置默认
        if raw_timeout is not None and raw_timeout != "":
            try:
                timeout_ms = int(raw_timeout)
            except (TypeError, ValueError):
                timeout_ms = None
        try:
            return manager.wait_background(task_id, timeout_ms)
        except Exception as exc:
            return f"错误: 等待失败（{exc}）"

    def _status(**kw: Any) -> str:
        task_id = str(kw.get("task_id", "") or "").strip()
        if not task_id:
            return "错误: task_id 参数为空"
        # T2（2026-10-04）：structured 开关透传（**duck-typing**——本层不认识
        # orch 类型，只下传布尔开关）；缺省 False ⇒ 现有文本逐字节不变
        structured = kw.get("structured") is True
        try:
            return manager.status_background(task_id, structured=structured)
        except Exception as exc:
            return f"错误: 查询失败（{exc}）"

    def _cancel(**kw: Any) -> str:
        task_id = str(kw.get("task_id", "") or "").strip()
        subagent_id = str(kw.get("subagent_id", "") or "").strip()
        if not task_id and not subagent_id:
            return "错误: task_id 或 subagent_id 参数为空"
        # S3：定向取消活跃子代理（按 subagent_id）——经其直接父 manager；
        # root 对孙代操作沿树下传，不跨父直取。
        if subagent_id and not task_id:
            try:
                cancel = getattr(manager, "cancel_subagent", None)
                if cancel is None:
                    return "错误: 当前管理器不支持按 subagent_id 取消"
                ok = cancel(subagent_id)
                if not ok:
                    return f"任务不存在或未在运行: {subagent_id}"
                return f"已终止子代理（级联取消）: {subagent_id}"
            except Exception as exc:
                return f"错误: 取消失败（{exc}）"
        # T4（2026-10-05）：flush=true ⇒ 取消前**先取部分产出**（残值回收；
        # manager 内部先快照后置标记）；缺省 false ⇒ 现有文本逐字节不变
        flush = kw.get("flush") is True
        try:
            ok = manager.cancel_background(task_id, flush=flush)
            if not ok:
                return f"任务不存在或未在运行: {task_id}"
            if flush:
                _get = getattr(manager, "cancel_residual", None)
                _res = _get(task_id) if _get is not None else None
                body = _res or "(无部分产出)"
                _txt = format_subagent_result(
                    "cancelled", 0,
                    f"[已取消——以下为部分产出]\n{body}")
                # D06 例外（2026-10-10）：cancel 是**成功面**——
                # 调用方要「取消并取回残值」，工具做到了；信封的
                # status="cancelled" 描述**子代理终态**而非本次调用成败
                # （标成工具失败会把一次成功的取消判为 error）。
                # 契约锚点：tests/test_subagent_cancel_flush.py::test_flush_returns_residual
                return _txt
            return f"已取消后台子代理任务: {task_id} （软取消——结果丢弃）"
        except ToolError:
            raise        # 哨兵原样传播（D06——不重复包装；error_code 保留）
        except Exception as exc:
            return f"错误: 取消失败（{exc}）"

    # ---- T5 转向/插话（**唯一新增工具**——2026-10-05）------------------
    # 契约：subagent_steer(task_id, message)——**不含 interrupt_current_turn**
    # （那需中断在飞 LLM = 新机制，与本轮"零新机制"路线矛盾；工具面只声明
    # 真能做的）。实现委托 manager.steer_background（duck-typing）。
    def _steer(**kw: Any) -> str:
        task_id = str(kw.get("task_id", "") or "").strip()
        message = str(kw.get("message", "") or "").strip()
        if not task_id:
            return "错误: task_id 参数为空"
        if not message:
            return "错误: message 参数为空（转向指令不得为空）"
        try:
            return manager.steer_background(task_id, message)
        except Exception as exc:
            return f"错误: 转向失败（{exc}）"

    registry.add(
        name="subagent_steer",
        description=(
            "向**仍在运行且尚未结束**的后台子代理注入一条补充指令（不重建任务）——"
            "如\"别查了，改看 X\"；指令在子代理**下一次模型轮次**输入中生效；"
            "已结束或没有下一轮 ⇒ 可见失败（不静默）"),
        parameters={
            "type": "object",
            "properties": {
                "task_id": {"type": "string",
                            "description": "后台任务 id（subagent 返回的 <background_task id=\"...\">）"},
                "message": {"type": "string",
                            "description": "补充指令（自包含——子代理下一轮输入会包含它）"},
            },
            "required": ["task_id", "message"],
        },
        fn=_steer,
        read_only=True,
        risk_level="low",
        path_args=(),
    )

    # ---- 智能体管理工具集（2026-08-19 阶段4——用户语义 e/b/批量终止）----

    def _session_info(**kw: Any) -> str:
        subagent_id = str(kw.get("subagent_id", "") or "").strip()
        if not subagent_id:
            return "错误: subagent_id 参数为空（subagent 返回的 session 属性值）"
        query = str(kw.get("query", "") or "").strip()
        try:
            _raw = kw.get("limit")
            # F12 2026-09-16：默认值经 ToolLimits 单源（此前硬编码 50）
            limit = int(_lim.subagent_session_limit) if _raw is None else int(_raw)
        except (TypeError, ValueError):
            limit = int(_lim.subagent_session_limit)
        try:
            offset = max(0, int(kw.get("offset") or 0))
        except (TypeError, ValueError):
            offset = 0
        try:
            return manager.session_info(subagent_id, query, limit, offset)
        except Exception as exc:
            return f"错误: 会话查询失败（{exc}）"

    def _list_agents(**kw: Any) -> str:
        filter_ = str(kw.get("filter", "") or "active").strip()
        subagent_type = str(kw.get("subagent_type", "") or "").strip()
        view = str(kw.get("view", "") or "flat").strip()
        try:
            _raw = kw.get("limit")
            # F12 2026-09-16：默认值经 ToolLimits 单源（此前硬编码 30）
            limit = int(_lim.subagent_list_limit) if _raw is None else int(_raw)
        except (TypeError, ValueError):
            limit = int(_lim.subagent_list_limit)
        try:
            offset = max(0, int(kw.get("offset") or 0))
        except (TypeError, ValueError):
            offset = 0
        try:
            return manager.list_subagents(filter_, subagent_type, limit, offset,
                                          view=view)
        except Exception as exc:
            return f"错误: 列表查询失败（{exc}）"

    def _cancel_all(**kw: Any) -> str:
        scope = str(kw.get("scope", "") or "background").strip()
        try:
            return manager.cancel_all_agents(scope)
        except Exception as exc:
            return f"错误: 批量终止失败（{exc}）"

    for _tname, _tdesc, _tfn in (
        ("subagent_wait",
         "同步等待指定后台子代理完成并取回结果（task_id 来自 subagent 返回的 <background_task id>）。"
         "子代理含 LLM 推理+工具执行，通常需数十秒——用默认/较长 timeout_ms，不要设过短（如 10s）；"
         "超时 ≠ 失败：先 subagent_status 确认仍在运行，可再用更长超时继续等待；仅确认卡死才 subagent_cancel。"
         "注意：wait 阻塞期间审批弹窗暂停（同同步模式限制）——确保目标子代理无待审批操作",
         _wait),
        ("subagent_status",
         "查询后台子代理任务状态（task_id 同上；running/done/error——超时后先查再决定继续等或取消；"
         "structured=true 返回进度 JSON：progress_available/turns_used/max_turns/"
         "current_action/tool_calls_count/tokens/cost/elapsed_ms——"
         "运行中 cost 为 null（终态才出数字）；无进度对象时 progress_available=false）",
         _status),
        ("subagent_cancel",
         # D07（2026-10-09）：补一句"协作式终止"——取消经级联中断结束子代理当前
         # 回合（线程收敛有短暂窗口）。两条取消语义是**书面**的"并存、不合并"
         # （`docs/extending.md` §1「后台工具与取消」）——此处只做交叉引用，**行为零变化**。
         # S3：task_id（后台任务）或 subagent_id（活跃子代理）二选一；孙代操作
         # 经直接父 manager 下传。
         "取消后台子代理任务或活跃子代理（task_id 来自 <background_task id>；"
         "subagent_id 来自 subagent_list；**协作式**终止——经级联中断结束其"
         "当前回合/子树，线程收敛有短暂窗口，结果丢弃；两条取消语义并存见 "
         "docs/extending.md §1；仅确认卡死/不需要结果时才用）",
         _cancel),
    ):
        # T2（2026-10-04）：`structured` **仅 subagent_status** 新增——工具面
        # 纪元只此一项（其余 21 项逐项不变）。
        _props: dict = {
            "task_id": {"type": "string",
                        "description": "后台任务 id（subagent 返回的 <background_task id=\"...\">）"},
            "timeout_ms": {"type": "integer",
                           "description": "等待超时毫秒（仅 subagent_wait；缺省=配置默认 1 小时——"
                                          "[subagent] wait_timeout_ms；0=无限等待；"
                                          "正数=显式毫秒。超时是软结果可继续等待）"},
        }
        if _tname == "subagent_status":
            _props["structured"] = {
                "type": "boolean",
                "description": "true = 返回进度 JSON（turns_used/current_action/"
                               "tool_calls_count/tokens/cost/elapsed_ms）；"
                               "缺省 false = 现有文本",
            }
        if _tname == "subagent_cancel":
            # T4（2026-10-05）：flush 仅 subagent_cancel 新增
            _props["flush"] = {
                "type": "boolean",
                "description": "true = 取消前**先取回部分产出**（残值回收）——"
                               "返回 <subagent_result status=\"cancelled\">，"
                               "正文含 [已取消——以下为部分产出]；"
                               "缺省 false = 现有文本（软取消——结果丢弃）",
            }
            # S3：定向取消活跃子代理（subagent_list 返回的 id）——root 对
            # 孙代操作经直接父 manager 下传；与 task_id 二选一。
            _props["subagent_id"] = {
                "type": "string",
                "description": "活跃子代理 id（subagent_list 返回；可选——与 "
                               "task_id 二选一；取消该子代理及其子树，经直接父 "
                               "manager 级联）",
            }
        registry.add(
            name=_tname,
            description=_tdesc,
            parameters={
                "type": "object",
                "properties": _props,
                "required": ([] if _tname == "subagent_cancel"
                             else ["task_id"]),
            },
            fn=_tfn,
            read_only=True,
            risk_level="low",
            path_args=(),
        )

    # ---- 智能体管理工具集（2026-08-19 阶段4——用户语义 e/b/批量终止——
    # 参数各异单独注册；session/list 只读——cancel_all 显式风险标注）----
    registry.add(
        name="subagent_session",
        description=("查询指定子代理的当前可见会话记录（subagent_id 来自 subagent 返回的 "
                     "session 属性——持久化会话；query 可选检索关键词——仅命中当前尾页片段；"
                     "limit 截断条数）。返回会话元数据（类型/名称/消息数/状态/用量）"
                     "+ 当前尾页或检索结果；head 明示 scope=tail/full 与 compaction_index，"
                     "不把尾页冒充完整历史。完整历史读取走 history_page/分页迭代。"
                     "只读——用于审查子代理任务执行详情/找回续接上下文"),
        parameters={
            "type": "object",
            "properties": {
                "subagent_id": {"type": "string",
                                "description": "子代理会话 id（subagent 返回的 session 属性值）"},
                "query": {"type": "string",
                          "description": "可选检索关键词（命中消息内容/工具名的片段）"},
                "limit": {"type": "integer",
                          "description": "返回消息条数上限（默认 50——防上下文膨胀）"},
                "offset": {"type": "integer",
                           "description": "消息起始序号（0-based；默认 0；满页时用页脚 offset 继续）"},
            },
            "required": ["subagent_id"],
        },
        fn=_session_info,
        read_only=True,
        risk_level="low",
        path_args=(),
    )
    registry.add(
        name="subagent_list",
        description=("列出本智能体**整棵子树**的子智能体（管理入口——status/cancel/"
                     "wait/session 都需要精确 id，忘记 id/跨批次时用本工具恢复）。"
                     "filter=active（运行中+后台任务）/persistent（可续接持久会话——"
                     "含名称与消息数）/all；subagent_type 过滤；view=tree 按 parent/"
                     "root/depth 缩进，flat（默认）逐行；兄弟分支不可见；输出头附"
                     "配额占用（X/N 并发 Y/M 总数）"),
        parameters={
            "type": "object",
            "properties": {
                "filter": {"type": "string",
                           "description": "active（默认——运行中）/persistent（可续接）/all"},
                "subagent_type": {"type": "string",
                                  "description": "类型过滤（空 = 全部）"},
                "limit": {"type": "integer",
                          "description": "条数上限（缺省 = ToolLimits.subagent_list_limit）"},
                "offset": {"type": "integer",
                           "description": "列表起始序号（0-based；默认 0；满页时用页脚 offset 继续）"},
                "view": {"type": "string",
                         "description": "flat（默认——逐行）/ tree（按 parent/root/"
                                        "depth 缩进）"},
            },
            "required": [],
        },
        fn=_list_agents,
        read_only=True,
        risk_level="low",
        path_args=(),
    )
    registry.add(
        name="subagent_cancel_all",
        description=("批量终止子智能体（紧急场景）。scope=background（默认）软取消全部"
                     "后台任务；scope=active 升级级联终止全部活跃子代理（不空悬）。"
                     "谨慎使用——会丢弃结果"),
        parameters={
            "type": "object",
            "properties": {
                "scope": {"type": "string",
                          "description": "background（默认——软取消后台）/active（级联终止全部）"},
            },
            "required": [],
        },
        fn=_cancel_all,
        read_only=False,  # 终止操作——非只读（风险可见）
        risk_level="medium",
        path_args=(),
    )

    # /subagent-cancel 命令（2026-08-25 分离注册重建——handler 从 api 迁入）：
    # 用户入口——取消后台子代理任务（经 ctx.subagent_mgr——展示层注入）。
    # 模型侧经 subagent_cancel 工具（管理族——审批链）——两条通道共享
    # 底层（manager.cancel_background）。
    def _cmd_subagent_cancel(ctx: Any, arg: str) -> CommandResult:
        """/subagent-cancel <task_id> [--flush] —— 取消后台子代理任务。

        T4（2026-10-05）：`--flush` ⇒ 取消前**先取回部分产出**（残值回收）；
        缺省（无 `--flush`）⇒ 现有行为逐字节不变。
        """
        parts = [p for p in arg.split() if p]
        flush = "--flush" in parts
        parts = [p for p in parts if p != "--flush"]
        mgr = getattr(ctx, "subagent_mgr", None)
        if len(parts) == 1:
            if mgr is None:
                ctx.emit("  子代理未启用（无 [agents] 配置）", "err")
                return CommandResult.user_error("unavailable", "")
            if mgr.cancel_background(parts[0], flush=flush):
                if flush:
                    _get = getattr(mgr, "cancel_residual", None)
                    _res = _get(parts[0]) if _get is not None else None
                    ctx.emit(f"  已取消（残值回收）: {parts[0]}", "ok")
                    ctx.emit(
                        f"  [已取消——以下为部分产出]\n{_res}"
                        if _res else "  (无部分产出)", "dim")
                else:
                    ctx.emit(f"  已取消后台子代理任务: {parts[0]}", "ok")
                return CommandResult.ok_result()
            ctx.emit(f"  任务不存在或未在运行: {parts[0]}", "warn")
            active = mgr.list_active()
            if active:
                ctx.emit(f"  活跃任务: {active}", "dim")
            return CommandResult.user_error("not_found", "")
        else:
            ctx.emit("  用法: /subagent-cancel <task_id> [--flush]（如 bg-1）",
                     "dim")
            if mgr is not None and mgr.list_active():
                ctx.emit(f"  当前活跃: {mgr.list_active()}", "dim")
            return CommandResult.user_error("missing_value", "")

    from deeparche.core.command_grammar import A, F, G
    registry.add_command(CommandDef(
        "/subagent-cancel",
        "取消后台子代理任务：/subagent-cancel <task_id> [--flush]",
        _cmd_subagent_cancel,
        grammar=G(positionals=(A("subagent_tasks", name="task",
                                  required=True),),
                  flags=(F("--flush"),)),
    ))
