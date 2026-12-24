"""会话恢复单源（2026-09-14——"产品级单入口"）。

背景（九项标准审计遗留项 #1）：/sessions resume、`--task` 续接、服务面/
门面（SessionRuntime.open）三个入口各自实现"恢复"——规范化、检查点语义、
身份别名（build/code）、子代理类型视图、软回退视图、LLM 设置。
的差异静默漂移。本模块把恢复拆成可组合的三块：

- `build_restore_plan(...)`：**只产数据**（规范化消息/检查点/system/身份
  名与类型/倾向文本/注入模式/视图截断/成本数据）——无副作用、可单测；
- `apply_llm_settings(plan, ...)`：会话级 LLM 设置恢复（原
  `actions.base.restore_llm_settings` 迁入——旧导入路径经 base 再导出
  保持可用）；
- `apply_agent_identity(plan, ...)`：身份应用（统一主代理预设激活）。

调用方（CLI /sessions resume、--task、服务面可选开关）共用本入口；展示差异
（emit/重放/审批）留在各自前端。平台（core/llm/orch）不感知本模块。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from deeparche.product.orch.agents import FRAMEWORK_PROMPT

# R-1（2026-10-06 用户裁定方案 A）：默认预设名 = "code"；**移除 "build" 旧别名**
# （别名机制是旧设计产物）。集中声明——三入口共用同一别名表。
_DEFAULT_PRESET_ALIASES = ("", "code")
# 旧落盘值（会话记录里可能存过）——R1 下不做兼容，但**回落默认 + 可见告警**（不静默）
_LEGACY_PRESET_NAMES = ("build",)


@dataclass
class RestorePlan:
    """恢复计划（纯数据——应用由调用方与 apply_* 完成）。

    字段与三入口的差异一一对应（审计 §P3）：别名/子代理类型/
    软回退视图/LLM 设置均在此定型，调用方只做前端差异。
    """

    session_id: str
    messages: list[dict]              # 规范化消息（normalize_messages）
    checkpoint: dict                  # 检查点（替换语义——调用方赋给 session）
    saved_system: str                 # 落盘 system 提示词（重建纪元）
    agent_name: str | None            # checkpoint["agent"]（含 "build"/"code" 别名）
    agent_kind: str                   # "primary" | "subagent"
    prompt_text: str                  # 恢复后的倾向文本（链解析结果）
    view_count: int                   # 展示消息数（仅供渲染；**不是**回退坐标）
    cost_data: dict                   # 成本快照（原地恢复源）
    transcript: list = field(default_factory=list)  # 中性转录（事件派生）


def normalize_messages(messages: list[dict]) -> list[dict]:
    """修复损坏的消息（参考 Reasonix NormalizeSession）。

    2026-09-14 自 `actions/helpers` 迁入（单源——三入口共用；helpers 保留
    旧名再导出）。修复场景：
    1. tool_calls 中 arguments 是字符串而非 dict → 解析为 dict
    2. tool_calls 中 name 为空 → 从工具结果推断
    3. 半流式 JSON（不完整）→ 尝试修复或清空
    4. 悬空的 tool_calls（无对应工具结果）→ 移除
    """
    if not messages:
        return messages

    tool_name_map: dict[str, str] = {}
    tool_result_ids: set[str] = set()
    for msg in messages:
        if msg.get("role") == "tool":
            tc_id = msg.get("tool_call_id", "")
            name = msg.get("name", "")
            if tc_id:
                tool_result_ids.add(tc_id)
                if name:
                    tool_name_map[tc_id] = name

    for msg in messages:
        if msg.get("role") == "assistant" and msg.get("tool_calls"):
            valid_tool_calls = []
            for tc in msg["tool_calls"]:
                fn = tc.get("function", {})
                args = fn.get("arguments", "{}")
                if isinstance(args, str):
                    try:
                        fn["arguments"] = json.loads(args)
                    except json.JSONDecodeError:
                        if args.strip():
                            for suffix in ["}", '"}', '"]}', '"]}', '}}}']:
                                try:
                                    fn["arguments"] = json.loads(args + suffix)
                                    break
                                except json.JSONDecodeError:
                                    continue
                            else:
                                fn["arguments"] = {}
                        else:
                            fn["arguments"] = {}
                if not fn.get("name"):
                    fn["name"] = tool_name_map.get(tc.get("id", ""), "")
                if fn.get("name") and tc.get("id") in tool_result_ids:
                    valid_tool_calls.append(tc)
            msg["tool_calls"] = valid_tool_calls
    return messages


def _saved_model_available(saved_model: str, spec: Any,
                           toml_config: dict | None) -> bool:
    """保存模型是否可在目标供应商解析（PLAN-000418 R2——恢复前校验）。

    与 `/model` 选择共用同一组解析源：供应商 `models` 精确匹配 →
    `model_map` 的 wire ID → `[models]` 别名/名称（`resolve_model_ref`）。
    供应商未限定 `models` 列表时，显式模型名按 `select_model` 直传语义接受。
    """
    from deeparche.orch.model_config import resolve_model_ref

    models = tuple(getattr(spec, "models", ()) or ())
    if not models:
        return True
    if saved_model in models:
        return True
    if saved_model in dict(getattr(spec, "model_map", None) or {}):
        return True
    try:
        return resolve_model_ref(
            saved_model, (toml_config or {}).get("models") or {},
            models) is not None
    except ValueError:
        return False


def restore_llm_settings(*, components: Any, providers: dict, toml_config: dict,
                         cost_presets: Any, checkpoint: dict,
                         provider: str = "", model: str = "",
                         media_exts: Any = None,
                         subagent_mgr: Any = None) -> Any:
    """会话级 LLM 设置恢复（/sessions resume 与 --task 有状态续接**单源**——2026-09-14）。

    **不接受任何"模型参数覆盖"**（2026-10-20 装配链审计 F1）：恢复的目标模型由
    checkpoint 决定，模型参数一律按**目标模型**重解析。此前接受
    `thinking / thinking_effort / max_output_tokens / context_window` 四个形参，
    而调用方传的全是**为启动模型解析出来的值**（`resolve_model_config` 的 `cli`
    契约为"None = 未显式指定"）⇒ 把旧模型的上限/窗口/思考开关带给被恢复模型；
    `thinking: bool = True` 这个默认值更会把 `[models.<m>].thinking = false`
    强行打开（d26ac9f 只删了调用点字面量、未改默认值 ⇒ 当时修不彻底）。

    语义唯一：**恢复 = 按保存的模型重解析**；用户显式选过的思考档位只来自
    `checkpoint["thinking_effort"]`（只有 `/thinking` 会写它）。
    未保存 provider/model 时按当前启动模型兜底解析——同一解析路径、返回同样完整。

    `subagent_mgr`（OUT-000826 H8）：显式传入时，恢复后同步其
    `active_spec`（子代理白黑名单/模型列表校验/继承父模型定价的基准）。
    该管理器不在 `components` 统一字段中，故由 CLI/API 各自传自己的 manager；
    `components.model_ref`（H7）由 `apply_to_components` 单点同步。

    Returns:
        `ModelState`（`product/orch/model_state`）——六项派生状态 + `restored`
        标记 + `fallback_reason`（快照存在但 provider/key/model 不可用时的
        可见原因；旧会话无快照为空串）。调用方用 `write_command_state` 回写
        命令面真源（审计 F3/F4），不要自己逐字段抄。
    """
    from deeparche.llm.adapter import ThinkingConfig
    from deeparche.orch.providers import resolve_api_key
    from deeparche.product.orch.model_state import (
        apply_to_components, resolve_model_state, sync_model_anchors)

    saved_provider = checkpoint.get("provider")
    saved_model = checkpoint.get("model")
    spec = (providers or {}).get(saved_provider) if saved_provider else None
    key_ok = bool(spec is not None and resolve_api_key(spec))
    # R2（PLAN-000418）：saved model 必须在目标供应商可解析——否则
    # resolve_model_config 会静默走默认/通配，restored=true 后把未知模型
    # 当成功恢复。不可用 => 可见 fallback，active 保持启动模型。
    model_ok = bool(
        saved_model and spec is not None
        and _saved_model_available(str(saved_model), spec, toml_config))
    # 失败可见性（PLAN-000418 T3/T4）：快照存在但不可用时给出原因；
    # 旧会话无快照 = 空串（source="none"，不是 fallback）。
    fallback_reason = ""
    if saved_provider and not saved_model:
        fallback_reason = (
            f"配置快照缺少模型（provider={saved_provider!r}）")
    elif saved_model and not saved_provider:
        fallback_reason = (
            f"配置快照缺少供应商（model={saved_model!r}）")
    elif saved_provider and saved_model and spec is None:
        fallback_reason = f"配置快照的供应商 {saved_provider!r} 不可用"
    elif saved_provider and saved_model and not key_ok:
        fallback_reason = f"配置快照的供应商 {saved_provider!r} 凭证不可用"
    elif saved_provider and saved_model and not model_ok:
        fallback_reason = "保存模型不可用"
    restored = bool(saved_provider and saved_model and key_ok and model_ok)
    explicit_effort = checkpoint.get("thinking_effort")

    if restored:
        # 目标 = 保存的模型；H1–H3 由 apply_to_components 单点负责（含媒体能力）
        st = resolve_model_state(saved_model, toml_config, spec=spec,
                                 explicit_effort=explicit_effort, restored=True,
                                 fallback_reason="")
        apply_to_components(components, st, presets=cost_presets,
                            media_exts=media_exts)
    else:
        # 未保存 provider/model ⇒ 按启动模型解析（同一入口，返回同样完整）；
        # 启动 adapter 已在位，只把「档位」同步进去（避免 ctx 与 adapter 各说一套）
        st = resolve_model_state(model, toml_config, explicit_effort=explicit_effort,
                                 fallback_reason=fallback_reason)
        adapter = getattr(components, "adapter", None)
        if adapter is not None:
            adapter.thinking = ThinkingConfig(enabled=st.thinking, effort=st.effort)
    # H7/H8（OUT-000826）：系统调用继承源锚 + 子代理供应商基准跟随目标模型。
    # restored 分支已由 apply_to_components 同步 model_ref；本调用幂等复用同一
    # 单点并把显式 manager 的 active_spec 一并同步（API/WebUI resume 此前漏了
    # 这两项 ⇒ summarize/title/reviewer 实际请求继承启动模型）。
    # 未恢复分支 `st.spec is None` ⇒ 单点内跳过，不污染锚。
    sync_model_anchors(components, st, subagent_mgr=subagent_mgr)
    return st


def build_restore_plan(loaded: dict, *, session_id: str = "",
                       presets: dict | None = None,
                       default_preset: Any = None,
                       prompts_cfg: dict | None = None,
                       current_prompt_text: str = "",
                       session_mgr: Any = None) -> RestorePlan:
    """构建恢复计划（纯数据——无副作用）。

    身份解析（与 CLI /sessions resume 对齐）：
    - `agent` 为空/"code" → 默认预设（default_preset，可能为 None）；
    - 旧值 "build"（已移除）→ **回落默认 + 可见告警**（R-1）；
    - 其余名字 → `presets[name]`（不在集合 → 保持调用方当前倾向文本）。

    倾向文本链：目标预设 system_prompt > [prompts].framework_prompt >
    内置 FRAMEWORK_PROMPT；无目标预设时保持 current_prompt_text。

    Args:
        loaded: SessionStore.load 结果
        session_id: 会话 id（调用方已知——写入 plan 便于消费）
        presets: 预设集（{name: AgentPreset}）
        default_preset: 默认预设（装配层已解析）
        prompts_cfg: toml [prompts] 节
        current_prompt_text: 调用方当前倾向文本（无目标预设时的保持值）
        session_mgr: 保留给调用方签名；恢复不再从 WAL/messages_log 合并
            （事件是唯一真源；崩溃补丁走显式 `recover_window()`）
    """
    transcript = list(loaded.get("transcript") or [])
    from deeparche.core.tool_timing import project_tool_timings
    from deeparche.product.orch.transcript_view import messages_from_transcript
    tool_timings = {
        t.call_id: t.duration_ms
        for t in project_tool_timings(list(loaded.get("events") or []))
    }
    base_messages = messages_from_transcript(
        transcript, tool_timings=tool_timings)
    checkpoint = dict(loaded.get("checkpoint") or {})
    messages = normalize_messages(base_messages)
    agent_name = checkpoint.get("agent")
    agent_kind = ("subagent" if checkpoint.get("agent_type") == "subagent"
                  else "primary")
    # 身份目标解析（别名表集中——三入口同语义）
    target = None
    if agent_name in _LEGACY_PRESET_NAMES:
        # R-1：旧落盘值不静默——显式告警后按默认预设恢复
        import warnings
        warnings.warn(
            f"[恢复] 会话记录里的智能体名 {agent_name!r} 是已移除的旧值——"
            f"按默认预设恢复（如需指定请用 /agent code）",
            RuntimeWarning, stacklevel=2)
        target = default_preset or (presets or {}).get("code")
    elif agent_name in _DEFAULT_PRESET_ALIASES:
        target = default_preset or (presets or {}).get("code")
    elif agent_name and presets:
        target = presets.get(agent_name)
    fallback = (prompts_cfg or {}).get("framework_prompt") or FRAMEWORK_PROMPT
    if target is not None:
        prompt_text = (getattr(target, "system_prompt", "") or "") or fallback
    else:
        prompt_text = current_prompt_text or fallback
    # T4：回退可见性只由 RevertEvent 决定（transcript 已按事件投影）；
    # 这里只报展示消息数，供调用方渲染，不再做任何"栈点截断"。
    view_count = len(messages)
    return RestorePlan(
        session_id=session_id,
        messages=messages,
        checkpoint=checkpoint,
        saved_system=loaded.get("system_prompt") or "",
        agent_name=agent_name,
        agent_kind=agent_kind,
        prompt_text=prompt_text,
        view_count=view_count,
        cost_data=loaded.get("cost_data") or {},
        transcript=transcript,
    )


def apply_llm_settings(plan: RestorePlan, *, components: Any, providers: dict,
                       toml_config: dict, cost_presets: Any,
                       provider: str = "", model: str = "",
                       media_exts: Any = None,
                       subagent_mgr: Any = None) -> Any:
    """应用会话级 LLM 设置（build 纯数据 / apply 有副作用的拆分点）。

    与 `restore_llm_settings` **同签名**——恢复不接受模型参数覆盖（语义唯一，
    见该函数 docstring）；返回 `ModelState`。`subagent_mgr` 为显式 H8 同步源
    （CLI/API 各传自己的 manager）。
    """
    return restore_llm_settings(
        components=components, providers=providers, toml_config=toml_config,
        cost_presets=cost_presets, checkpoint=plan.checkpoint,
        provider=provider, model=model, media_exts=media_exts,
        subagent_mgr=subagent_mgr)


def apply_agent_identity(plan: RestorePlan, *, loop: Any, components: Any,
                         master_tools: Any, presets: dict | None = None,
                         default_preset: Any = None,
                         work_dir: str,
                         tools_config: dict | None = None,
                         ) -> tuple[Any, str, Any]:
    """应用身份（工具视图 + 倾向文本）——三入口单源。

    分支（0.50.0 Phase 4 / D17：无 subagent 专项分支）：
    - 主代理且目标预设与当前 scope 不同：完整激活
      （activate_agent_capabilities——卸载旧 scope + 加载新预设能力 + 重建视图）；
    - 其余：视图不变。

    Returns:
        (tools_view, prompt_text, activated_preset)——activated_preset 非 None
        表示发生了预设激活（调用方据此更新 start_preset 并 emit）。
    """
    tools_view = getattr(loop, "tools", None)
    target = None
    if plan.agent_name in _DEFAULT_PRESET_ALIASES:
        target = default_preset or (presets or {}).get("code")
    elif plan.agent_name and presets:
        target = presets.get(plan.agent_name)
    scope = None
    if components is not None:
        # P1 2026-09-16：作用域账本在 components（get_agent_state 唯一入口）
        from deeparche.product.orch.agents import get_agent_state
        scope = get_agent_state(components).scope
    if target is not None and components is not None and plan.agent_name != scope:
        from deeparche.product.orch.agents import activate_agent_capabilities
        tools_view = activate_agent_capabilities(
            loop, components, target, master_tools, work_dir=work_dir,
            tools_config=tools_config)
        return tools_view, plan.prompt_text, target
    return tools_view, plan.prompt_text, None


def resume_agent_error(plan: RestorePlan, presets: Any) -> str:
    """`/sessions resume` 预设校验（D17）：只校验存在且可作主代理（primary/all）。

    返回错误文本（空串 = 通过）。旧别名/默认别名走既有归一（不报错）；
    子代理会话恢复为主代理时，其预设必为 mode=all（D16/D18）——不再有
    subagent-only 专项判断。
    """
    name = str(getattr(plan, "agent_name", "") or "")
    if not name or presets is None:
        return ""
    if name in _LEGACY_PRESET_NAMES or name in _DEFAULT_PRESET_ALIASES:
        return ""
    target = presets.get(name)
    if target is None:
        return (f"会话智能体预设 {name!r} 不存在——无法恢复身份"
                "（请重建预设或 /new 新会话）")
    mode = str(getattr(target, "mode", "all") or "all")
    if mode not in ("primary", "all"):
        return (f"会话智能体预设 {name!r} 的 mode={mode!r} 不可作主代理"
                "（只允许 primary|all）")
    return ""


def apply_goal_guard(plan: RestorePlan, *, work_dir: str,
                     tools_config: dict | None = None,
                     cost_total: float | None = None,
                     enabled: bool = True) -> str:
    """恢复会话后的**目标重启保护**（会话级 goal——2026-10-13 校准）。

    为什么在**恢复路径**而不是启动期：goal 自 R4 起是**会话级**
    （落点 `<sessions_dir>/<sid>/.state/goal.json`）。启动期 CLI 建的是**新会话**
    ⇒ 不存在"上次未收口的目标"；旧实现（`main.py` 启动期 `GoalStore(work_dir)`
    未注入会话 state）读的是**内存 store** ⇒ **恒空转**（可证明：新进程内存为空）。
    真正需要保护的时刻 = **恢复一个既有会话**——它的 goal 可能被上个进程留在 `active`。

    后果（为什么必须修）：`[tools.goal].auto_continue` 默认 **true** ⇒ 恢复一个带 active
    目标的会话后，回合边界会**立即自动续跑**（烧预算），而本该由本保护按
    `[tools.goal].on_restart` 先暂停、把决定权交回用户。

    语义（`[tools.goal].on_restart`）：
    - `pause`（默认）：上个进程留下的 active 目标 ⇒ **自动暂停**（reason=restart）；
    - `keep`：只更新运行标记（不暂停）。

    **无 `emit` 参数**（F1 2026-10-13）：本函数只**返回**提示文本，由调用方决定
    怎么展示。此前它同时接收一个 `emit` 回调并以 `emit(text, "warn")` **两参**调用，
    而 `cli/tasks.py` 的调用点传的是**单参** lambda ⇒ `--task` 续接一个带 active
    目标的会话时抛 `TypeError` 冲出 CLI（实测探针复现）。去掉回调耦合后，
    "元数不匹配"这一整类缺陷在结构上不可能再出现（三入口各自按自己的通道打印）。

    Returns:
        可见提示（空串 = 无需展示）。
    """
    from deeparche.product.orch.goal_lifecycle import restart_guard

    sid = str(getattr(plan, "session_id", "") or "")
    return restart_guard(
        work_dir=work_dir, session_id=sid, tools_config=tools_config,
        cost_total=cost_total, enabled=enabled)
